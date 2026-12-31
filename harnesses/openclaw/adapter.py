"""OpenClaw shell adapter for runner/run_hb.py.

The shell-agnostic runner calls, in order:
  add_args(parser)      contribute OpenClaw-only flags (--node, --entry)
  prepare(run_dir, spec, args) -> Prepared   generate the config and the Harness-Bench model_cfg
  <runner calls the Harness-Bench adapter named in Prepared.model_cfg["adapter"]>
  cleanup(sandbox) -> [removed]   drop OpenClaw's HOME state and caches from the sandbox

The chain is OpenClaw -> Harness-Bench usage proxy -> tap -> model server. The provider baseUrl in the
generated config points at the tap; the Harness-Bench OpenClaw adapter rewrites it to its own proxy and routes
back to the tap, so both traces cover the run.

Two knobs decide the config, both from spec:
  endpoint     "local" leaves the model idle watchdog at the whole-round budget, which is right for a genuinely
               local slow model. "cloud" pins models.providers.<id>.timeoutSeconds to 120 s so OpenClaw applies
               the same stream-idle and first-event deadline it would use against a real cloud endpoint; the tap
               is a loopback address, which OpenClaw would otherwise treat as local and relax the watchdog for.
  config_mode  "normalized" is the matrix config: skip the first-run bootstrap (every task starts from a fresh
               state dir, so the bootstrap prompt is a harness artifact a real user hits once, not per task) and
               set tools.profile to coding (drops the gateway, node and paired-device tools that cannot work in
               this isolated local mode). "default" leaves both off, to measure those two effects as a control.

For the timeout sweep, spec scale_timer scales OpenClaw's deadline on a model request: the 120 s cloud pin, or on
a local endpoint the 300 s first-event deadline, which OpenClaw takes from models.providers.<id>.timeoutSeconds
when it is set (builtin-openclaw resolveLlmFirstEventTimeoutMs). That key also caps the stream-idle watchdog, which
on a loopback model is otherwise the round budget; behind the Harness-Bench usage proxy a stream arrives whole, so
the cap changes nothing a local run sees. At multiplier 1 the local config keeps the key unset, as before. OpenClaw
floors the seconds and caps both deadlines at the round budget; Prepared.timers reports that value.
"""
from __future__ import annotations

import json
import math
import shutil
import subprocess
from pathlib import Path

NAME = "openclaw"
HB_ADAPTER = "openclaw"
HB_MODEL_ID = "openclaw-local"
PROVIDER = "tap"
TEMPLATE = Path(__file__).resolve().parent / "openclaw.template.json"

# Removed from workspace bootstrap in normalized mode: the identity/onboarding files a fresh state dir triggers.
BOOTSTRAP_FILES = ("AGENTS.md", "BOOTSTRAP.md", "IDENTITY.md", "SOUL.md", "USER.md")
# Cloud stream-idle and first-event deadline OpenClaw uses against a real cloud endpoint (seconds).
CLOUD_IDLE_TIMEOUT_SEC = 120
# First-event deadline OpenClaw gives a loopback model, and its exec tool timeout (seconds).
LOCAL_FIRST_EVENT_SEC = 300  # builtin-openclaw-B-H-7lKk.mjs:14877-14878, LOCAL_LLM_FIRST_EVENT_TIMEOUT_MS
EXEC_TOOL_SEC = 1800  # bash-tools-Cb_Bzn6B.mjs:3916
# Denied in normalized mode on top of the coding profile. The profile already drops the node file-transfer tools
# (file_fetch/file_write/dir_fetch/dir_list/node_inference/nodes/gateway); these channel and device-UI tools
# survive it and cannot work in an isolated local benchmark run, so the model wastes a turn discovering that.
DENY_TOOLS = ["automations", "dashboard", "intent", "portal", "secrets", "terminal", "message", "browser",
              "canvas", "mobile_ui", "tts", "transcripts"]
# OpenClaw's HOME state and caches inside the sandbox; not evidence, both traces carry every model exchange.
STATE_DIRS = (".openclaw", "Library")


class Prepared:
    def __init__(self, *, hb_adapter, hb_model_id, model_cfg, config_path, versions, timers):
        self.hb_adapter = hb_adapter
        self.hb_model_id = hb_model_id
        self.model_cfg = model_cfg
        self.config_path = config_path
        self.versions = versions
        self.timers = timers


def add_args(parser):
    parser.add_argument("--node", default="node",
                        help="Node binary for OpenClaw; 2026.9 needs >=24.16 <25 or >=26.1 (node:sqlite NUL guard)")
    parser.add_argument("--entry", default=None, help="openclaw.mjs, default the pnpm global install")


def _run_text(cmd):
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit("%s failed: %s" % (" ".join(str(c) for c in cmd), (out.stderr or out.stdout).strip()))
    return out.stdout.strip()


def _entry(args):
    if args.entry:
        return Path(args.entry)
    return Path(_run_text(["pnpm", "root", "-g"])) / "openclaw" / "openclaw.mjs"


def prepare(run_dir: Path, spec: dict, args) -> Prepared:
    entry = _entry(args)
    versions = {
        "shell": _run_text([args.node, str(entry), "--version"]).splitlines()[0],
        "runtime": "node " + _run_text([args.node, "--version"]),
    }

    config = json.loads(TEMPLATE.read_text())
    provider = config["models"]["providers"][PROVIDER]
    provider["baseUrl"] = spec["tap_base"]
    provider["models"][0].update(id=spec["model"], name=spec["model"], reasoning=spec["reasoning"],
                                 contextWindow=spec["context_window"], maxTokens=spec["max_tokens"])
    config["agents"]["defaults"]["model"]["primary"] = "%s/%s" % (PROVIDER, spec["model"])
    # The shell's working directory must equal the task workspace so a relative path the model writes lands where
    # the oracle reads. Harness-Bench runs OpenClaw with cwd = sandbox and overwrites agents.defaults.workspace
    # with its own dir, but leaves agents.defaults.cwd alone, and cwd wins for tool paths; a relative cwd resolves
    # against the process cwd, so "workspace" resolves to sandbox/workspace, the task workspace.
    config["agents"]["defaults"]["cwd"] = "workspace"

    scale = spec["scale_timer"]
    if spec["endpoint"] == "cloud":
        # Pin the cloud watchdog; the tap is loopback and OpenClaw would otherwise give it the whole-round budget.
        provider["timeoutSeconds"] = math.floor(scale(CLOUD_IDLE_TIMEOUT_SEC))
        request_timer = ("provider timeout", provider["timeoutSeconds"])
    else:
        first_event = math.floor(scale(LOCAL_FIRST_EVENT_SEC))
        if first_event != LOCAL_FIRST_EVENT_SEC:
            provider["timeoutSeconds"] = first_event
        request_timer = ("first event", first_event)
    timers = {request_timer[0]: min(request_timer[1], spec["timeout_sec"]), "exec tool": EXEC_TOOL_SEC}

    if spec["config_mode"] == "normalized":
        defaults = config["agents"]["defaults"]
        defaults["skipBootstrap"] = True
        tools = config.setdefault("tools", {})
        tools["profile"] = "coding"
        tools["deny"] = list(DENY_TOOLS)

    config_path = run_dir / "openclaw.json"
    config_path.write_text(json.dumps(config, indent=2) + "\n")

    model_cfg = {"adapter": HB_ADAPTER, "command": args.node, "args": [str(entry), "agent", "--local"],
                 "user_config": str(config_path), "session_prefix": "harnessbench-openclaw", "use_gateway": False,
                 "timeout_sec": spec["timeout_sec"], "model": spec["model"]}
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
