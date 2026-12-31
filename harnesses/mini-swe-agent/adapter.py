"""mini-SWE-agent shell adapter for runner/run_hb.py.

The shell-agnostic runner calls, in order:
  add_args(parser)      contribute the mini-SWE-agent flag (--venv)
  prepare(run_dir, spec, args) -> Prepared   write the mini-SWE-agent overrides and the Harness-Bench model_cfg
  <runner calls Harness-Bench's generic_cli adapter, which starts launch.py once per prompt round>
  cleanup(sandbox) -> [removed]   drop the HOME state mini-SWE-agent left in the sandbox

Harness-Bench has no mini-SWE-agent adapter. Its generic_cli adapter runs one command per prompt round with the
process cwd at the task workspace, which is where mini-SWE-agent's bash tool runs, so relative paths land where the
oracle reads. launch.py registers the usage-proxy route (mini-SWE-agent -> Harness-Bench usage proxy -> tap ->
model server), closes the environment and execs the CLI with the flags Harbor runs the Terminal-Bench leaderboard
entry with. harnesses/mini-swe-agent/install.sh builds the pinned environment --venv defaults to.

The overrides are mini-swe-agent.template.json layered on the builtin mini config: the model through LiteLLM's
openai/ provider, a placeholder key (the local server ignores it), Harbor's 3600 s LiteLLM request timeout, and
max_tokens from the spec. mini-SWE-agent finds a -c file by its .yaml suffix; the file holds JSON, which is YAML.

For the timeout sweep, spec scale_timer scales the LiteLLM request timeout, the shell's only timer on a model request;
Prepared.timers reports it beside the Harness-Bench proxy's upstream timeout and the shell command timeout, which do
not scale.

Neither spec knob changes the config:
  endpoint     mini-SWE-agent and LiteLLM do not pick timeouts by whether the endpoint looks local, so the pinned
               request timeout already is what a cloud endpoint gets.
  config_mode  the harness configuration rule finds nothing to normalize. A finished first-run setup is
               MSWEA_CONFIGURED, which launch.py sets because without it the CLI stops at an interactive prompt,
               and the only tool is bash, which works in this mode. normalized and default are the same run.
context_window and reasoning are not used: LiteLLM needs neither to call an OpenAI-compatible endpoint.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

NAME = "mini-swe-agent"
HB_ADAPTER = "generic_cli"
HB_MODEL_ID = "mini-swe-agent-local"
HERE = Path(__file__).resolve().parent
TEMPLATE = HERE / "mini-swe-agent.template.json"
LAUNCH = HERE / "launch.py"
VENV = HERE.parent.parent / "external" / "mini-swe-agent" / "venv"
# launch.py makes the sandbox HOME, so mini-SWE-agent's global config dir lands in it. Not evidence: trajectories
# go to the run dir, and both traces carry every model exchange.
STATE_DIRS = ("Library",)
PROXY_UPSTREAM_SEC = 1200  # harnessbench/usage_proxy.py:213
SHELL_COMMAND_SEC = 30  # minisweagent/environments/local.py:16


class Prepared:
    def __init__(self, *, hb_adapter, hb_model_id, model_cfg, config_path, versions, timers):
        self.hb_adapter = hb_adapter
        self.hb_model_id = hb_model_id
        self.model_cfg = model_cfg
        self.config_path = config_path
        self.versions = versions
        self.timers = timers


def add_args(parser):
    parser.add_argument("--venv", default=str(VENV),
                        help="mini-SWE-agent environment, built by harnesses/mini-swe-agent/install.sh")


def _run_text(cmd):
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit("%s failed: %s" % (" ".join(str(c) for c in cmd), (out.stderr or out.stdout).strip()))
    return out.stdout.strip()


def prepare(run_dir: Path, spec: dict, args) -> Prepared:
    venv = Path(args.venv)
    python = venv / "bin" / "python"
    shell, litellm, runtime = _run_text([str(python), "-c", "import importlib.metadata as m, platform; print("
                                         "m.version('mini-swe-agent'), m.version('litellm'), platform.python_version())"]).split()
    versions = {"shell": "mini-swe-agent " + shell, "runtime": "python %s, litellm %s" % (runtime, litellm)}

    config = json.loads(TEMPLATE.read_text())
    config["model"]["model_name"] = "openai/" + spec["model"]
    kwargs = config["model"]["model_kwargs"]
    kwargs["max_tokens"] = spec["max_tokens"]
    kwargs["timeout"] = spec["scale_timer"](kwargs["timeout"])
    timers = {"LiteLLM request": kwargs["timeout"], "Harness-Bench usage proxy upstream": PROXY_UPSTREAM_SEC,
              "shell command": SHELL_COMMAND_SEC}
    config_path = run_dir / "mini-swe-agent.yaml"
    config_path.write_text(json.dumps(config, indent=1) + "\n")

    model_cfg = {"adapter": HB_ADAPTER, "command": str(python),
                 "args": [str(LAUNCH), "--mini", str(venv / "bin" / "mini-swe-agent"), "--config", str(config_path),
                          "--tap-base", spec["tap_base"], "--prompt-file", "{prompt_file}", "--sandbox", "{sandbox}",
                          "--trajectory-dir", str(run_dir / "mini-swe-agent")],
                 "session_prefix": "harnessbench-mini-swe-agent", "timeout_sec": spec["timeout_sec"],
                 "model": spec["model"]}
    return Prepared(hb_adapter=HB_ADAPTER, hb_model_id=HB_MODEL_ID, model_cfg=model_cfg,
                    config_path=config_path, versions=versions, timers=lambda request=None: dict(timers))


def cleanup(sandbox: Path) -> list:
    removed = []
    for name in STATE_DIRS:
        target = sandbox / name
        if target.exists():
            shutil.rmtree(target)
            removed.append(name)
    return removed
