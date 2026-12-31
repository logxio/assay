"""Hermes Agent shell adapter for runner/run_hb.py.

The shell-agnostic runner calls, in order:
  add_args(parser)      contribute the Hermes-only flag (--hermes)
  prepare(run_dir, spec, args) -> Prepared   generate the config and the Harness-Bench model_cfg
  <runner calls the Harness-Bench adapter named in Prepared.model_cfg["adapter"]>
  cleanup(sandbox) -> [removed]   drop what Hermes left in its HOME, which is the sandbox root

Hermes is a pinned release installed by harnesses/hermes/install.sh. The chain is Hermes -> Harness-Bench usage proxy
-> tap -> model server. model.base_url in the generated config points at the tap; the Harness-Bench hermes adapter
copies the config into <sandbox>/.hermes, rewrites base_url to its own proxy route that forwards to the tap, and runs
`hermes chat -q <prompt>` with HOME=<sandbox>, HERMES_HOME=<sandbox>/.hermes and the task workspace as cwd, which Hermes
uses for terminal commands and relative file paths. Later rounds resume with --resume <id> from the "Session:" line.

security.allow_lazy_installs is off in both modes: otherwise Hermes pip-installs optional backends into the shared venv
during a run, and later runs start from a different install.

Two knobs decide the rest, both from spec:
  endpoint     "local" keeps Hermes's local deadlines (stream stale 900 s, read 1800 s). "cloud" pins the ones it uses
               against a real cloud endpoint. The tap and the Harness-Bench proxy are loopback addresses, and on loopback
               Hermes turns a stream stale base of exactly 180 s into 900 s and a 120 s read timeout into 1800 s. A stale
               base of 181 s keeps it on its cloud branch, with context scaling and reasoning-model floors, and a request
               timeout at or above the largest stale deadline lets the stale detector decide first, as it does on a cloud
               endpoint where the read timeout equals the stale deadline.
  config_mode  "normalized" is the matrix config: Hermes runs as a user who finished setup and answers its prompts.
               "default" leaves Hermes's defaults on, to measure these effects as a control. Session titles and the
               post-turn memory and skill review stay on in both: they are side calls a user's Hermes makes to the same
               model, and run_hb passes a hang-up through the Harness-Bench proxy and the tap, so a side call Hermes
               gives up on no longer holds a single-slot local server.

Prepared.timers gives the seconds of Hermes's timers for the run, or for one model call from the request body the tap
logged, under the names analysis/shell_timers.json uses.

For the timeout sweep, spec scale_timer scales the deadlines this config sets on model requests. On cloud those are
the stale base and the request timeout above. On a local endpoint the stale deadline comes from
agent.local_stream_stale_timeout (the stale base stays 180 s, so Hermes keeps its local branch) and the stream read,
write and non-streaming request timeouts from providers.custom.request_timeout_seconds, which also moves the connect
and pool timeout from 30 s to 60 s; at multiplier 1 neither key is set, as before. Hermes's own floors, the context
estimate and a reasoning model's minimum, do not scale, and the per-call timers report them as Hermes applies them.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

NAME = "hermes"
HB_ADAPTER = "hermes_agent"
HB_MODEL_ID = "hermes-local"
PROVIDER = "custom"
HERE = Path(__file__).resolve().parent
TEMPLATE = HERE / "hermes.template.json"
DEFAULT_HERMES = HERE.parents[1] / "external" / "hermes-runtime" / "venv" / "bin" / "hermes"

# Cloud deadlines on a loopback base URL, see the module docstring.
CLOUD_STALE_BASE_SEC = 181
CLOUD_READ_FLOOR_SEC = 300

# Timer seconds Hermes applies, with where it sets them.
LOCAL_STALE_SEC = 900.0  # agent/chat_completion_helpers.py:3242-3252, a stale base of exactly 180 s on a local base URL
LOCAL_READ_SEC = 1800.0  # agent/chat_completion_helpers.py:2654-2661, HERMES_API_TIMEOUT when the base URL is local
TERMINAL_SEC = 180.0  # hermes_cli/config_defaults.py:276
TOOL_BATCH_SEC = 420.0  # agent/tool_executor.py:110
TITLE_SEC = 30.0  # hermes_cli/config_defaults.py:722, auxiliary.title_generation.timeout for a non-streaming call
NON_STREAM_REQUEST_SEC = 1800.0  # run_agent.py:531-535, a non-streaming call on a local base URL
PROXY_UPSTREAM_SEC = 1200.0  # harness-bench src/harnessbench/usage_proxy.py:213, every Hermes call passes the proxy

NORMALIZED = {
    # A -q run has nobody to answer approval prompts, so by default every execute_code call and every command Hermes
    # flags as dangerous is refused; a user at the keyboard would approve them.
    "approvals": {"single_query_mode": "approve"},
    "security": {
        # Writes to AGENTS.md, CLAUDE.md, SOUL.md or .cursorrules wait 300 s for a human, then fail.
        "protected_instruction_files": False,
        # Each fresh state dir downloads the latest command scanner from GitHub in the background, so scanning switches
        # on mid-run at an unpinned version.
        "tirith_enabled": False,
    },
    # Each fresh state dir asks the GitHub API for updates.
    "updates": {"check": False},
    # Language servers install from npm, go or pip on the first write inside a git repository; the tasks are offline.
    "lsp": {"enabled": False},
    # Offline tasks cannot search or speak, clarify has no user in a -q run and answers itself, and a scheduled job never
    # fires in a one-shot run.
    "agent": {"disabled_toolsets": ["web", "tts", "clarify", "cronjob"]},
}

# The sandbox root is Hermes's HOME. These entries belong to Harness-Bench; everything else there is Hermes state.
BENCH_ENTRIES = ("workspace", "usage-proxy")
BENCH_PREFIXES = ("prompt",)


def add_args(parser):
    parser.add_argument("--hermes", default=str(DEFAULT_HERMES),
                        help="hermes executable of the venv harnesses/hermes/install.sh creates")


def _merge(base: dict, extra: dict) -> dict:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = copy.deepcopy(value)
    return base


def _install(hermes: Path):
    """Source checkout, package version, commit and Python version of the venv that owns this hermes executable."""
    venv = hermes.parent.parent
    dist = next(venv.glob("lib/python3.*/site-packages/hermes_agent-*.dist-info"), None)
    direct_url = dist / "direct_url.json" if dist else None
    if direct_url is None or not direct_url.is_file():
        raise SystemExit("no editable hermes-agent install behind %s, run harnesses/hermes/install.sh" % hermes)
    source = Path(unquote(urlsplit(json.loads(direct_url.read_text())["url"]).path))
    version = dist.name[len("hermes_agent-"):-len(".dist-info")]
    python = next(line.split("=", 1)[1].strip() for line in (venv / "pyvenv.cfg").read_text().splitlines()
                  if line.startswith("version_info"))
    out = subprocess.run(["git", "-C", str(source), "rev-parse", "--short=12", "HEAD"], capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit("cannot read the Hermes commit in %s: %s" % (source, out.stderr.strip()))
    return source, version, out.stdout.strip(), python


def _reasoning_floor(source: Path, model: str) -> float:
    """Hermes's own stale-deadline floor for a known reasoning model, 0 when the model has none."""
    spec = importlib.util.spec_from_file_location("hermes_reasoning_timeouts", source / "agent" / "reasoning_timeouts.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return float(module.get_reasoning_stale_timeout_floor(model) or 0)


def _chars(value) -> int:
    """Hermes's _payload_chars (agent/chat_completion_helpers.py:338-351) on a JSON body. An image part counts by its
    length here; Hermes counts it at a per-image price it learns while running."""
    if value is None:
        return 0
    if isinstance(value, dict):
        return sum(len(str(k)) + 6 + _chars(v) for k, v in value.items())
    if isinstance(value, list):
        return sum(_chars(v) for v in value) + 2 * len(value)
    return len(str(value))


def _context_tokens(body: dict) -> int:
    """Hermes's char/4 context estimate for its stale detectors (agent/chat_completion_helpers.py:354-379)."""
    messages = body.get("messages")
    if isinstance(messages, list):
        return (sum(_chars(m) for m in messages) + (_chars(body.get("tools")) if "tools" in body else 0)) // 4
    if "input" in body:
        return sum(_chars(body.get(k)) for k in ("input", "instructions", "tools")) // 4
    return sum(_chars(v) for v in body.values()) // 4


def _timers(endpoint: str, floor: float, scale):
    """Prepared.timers for this endpoint, reasoning floor and timer scale: timers() for the run, timers(request) for the
    model call that sent the request body."""
    cloud = endpoint == "cloud"
    stale_base = scale(CLOUD_STALE_BASE_SEC) if cloud else scale(LOCAL_STALE_SEC)
    read = scale(max(CLOUD_READ_FLOOR_SEC, floor)) if cloud else scale(LOCAL_READ_SEC)
    non_stream_request = read if cloud else scale(NON_STREAM_REQUEST_SEC)

    def timers(request=None):
        if request is None:
            return {"stream stale detection": max(stale_base, floor) if cloud else stale_base,
                    "stream read": read, "terminal command": TERMINAL_SEC, "tool batch": TOOL_BATCH_SEC,
                    "Harness-Bench usage proxy upstream": PROXY_UPSTREAM_SEC}
        body = request if isinstance(request, dict) else {}
        call = {"Harness-Bench usage proxy upstream": PROXY_UPSTREAM_SEC}
        if body.get("stream"):
            # agent/chat_completion_helpers.py:592-612, 3236-3256: on its cloud branch the stale deadline rises with the
            # context estimate, to 240 s above 50k tokens and 300 s above 100k, and a reasoning model's floor holds it up
            stale = stale_base
            if cloud:
                tokens = _context_tokens(body)
                stale = max(stale_base, 300.0 if tokens > 100_000 else 240.0 if tokens > 50_000 else 0.0, floor)
            call.update({"stream stale detection": stale, "stream read": read})
        elif ((body.get("response_format") or {}).get("json_schema") or {}).get("name") == "session_title":
            call["title generation"] = TITLE_SEC  # agent/title_generator.py:67-71, 264-270
        else:
            # run_agent.py:531-576: a configured stale base (the cloud 181 s) rises to 150 s above 50k tokens and 240 s
            # above 100k; left unconfigured it is off on a local base URL, or a reasoning model's floor, which Hermes
            # also caps at half of a run budget when one is set
            tokens = _context_tokens(body)
            stale = stale_base if cloud else (floor or None)
            if stale is not None:
                stale = max(stale, 240.0 if tokens > 100_000 else 150.0 if tokens > 50_000 else 0.0)
            call.update({"non-streaming request timeout": non_stream_request,
                         "non-streaming stale detection": stale})
        return call

    return timers


def prepare(run_dir: Path, spec: dict, args):
    hermes = Path(args.hermes)
    if not hermes.is_file():
        raise SystemExit("hermes not found at %s, run harnesses/hermes/install.sh" % hermes)
    source, version, commit, python = _install(hermes)
    versions = {"shell": "hermes-agent %s %s" % (version, commit), "runtime": "python " + python}

    config = json.loads(TEMPLATE.read_text())
    # Hermes leaves the output limit to the provider and has no reasoning switch for a custom endpoint, so max_tokens
    # and reasoning from spec have no counterpart here.
    config["model"].update(base_url=spec["tap_base"], default=spec["model"], context_length=spec["context_window"])

    floor = _reasoning_floor(source, spec["model"])
    scale = spec["scale_timer"]
    if spec["endpoint"] == "cloud":
        config["providers"] = {PROVIDER: {"stale_timeout_seconds": scale(CLOUD_STALE_BASE_SEC),
                                          "request_timeout_seconds": scale(max(CLOUD_READ_FLOOR_SEC, floor))}}
    elif scale(LOCAL_STALE_SEC) != LOCAL_STALE_SEC:
        config.setdefault("agent", {})["local_stream_stale_timeout"] = scale(LOCAL_STALE_SEC)
        config["providers"] = {PROVIDER: {"request_timeout_seconds": scale(LOCAL_READ_SEC)}}

    if spec["config_mode"] == "normalized":
        _merge(config, NORMALIZED)

    config_path = run_dir / "hermes.config.json"
    config_path.write_text(json.dumps(config, indent=2) + "\n")

    model_cfg = {"adapter": HB_ADAPTER, "command": str(hermes), "args": ["chat"], "user_config": str(config_path),
                 "use_usage_proxy": True, "session_prefix": "harnessbench-hermes", "timeout_sec": spec["timeout_sec"],
                 "model": spec["model"]}
    return SimpleNamespace(hb_adapter=HB_ADAPTER, hb_model_id=HB_MODEL_ID, model_cfg=model_cfg,
                           config_path=config_path, versions=versions, timers=_timers(spec["endpoint"], floor, scale))


def cleanup(sandbox: Path) -> list:
    removed = []
    for entry in sorted(sandbox.iterdir()):
        if entry.name in BENCH_ENTRIES or entry.name.startswith(BENCH_PREFIXES):
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
        removed.append(entry.name)
    return removed
