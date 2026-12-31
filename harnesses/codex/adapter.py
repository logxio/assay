"""Codex CLI shell adapter for runner/run_hb.py.

The shell-agnostic runner calls, in order:
  add_args(parser)      contribute the Codex-only flag (--codex)
  prepare(run_dir, spec, args) -> Prepared   generate config.toml and the Harness-Bench model_cfg
  <runner calls the Harness-Bench codex adapter named in Prepared.model_cfg["adapter"]>
  cleanup(sandbox) -> [removed]   drop Codex's state and caches from the sandbox

The chain is Codex -> tap -> model server, with no Harness-Bench proxy in between. Harness-Bench's codex adapter
copies config.toml, and any auth.json, credentials.json, organization.json and mcp/ lying next to it, into
<sandbox>/.codex, then runs `codex exec --json` with HOME=<sandbox> and CODEX_HOME=<sandbox>/.codex. Its default
source is ~/.codex/config.toml, which would carry a ChatGPT login into the run, so the generated config sits alone
in <run_dir>/codex/.

Codex 0.154 speaks only the Responses API (wire_api "chat" was removed), so every model call is
POST <base_url>/responses. The provider runs in API-key mode: Codex reads the key from the variable named by
env_key, which prepare sets to a placeholder. Codex has no output-token cap or reasoning switch for a custom
provider, so spec max_tokens and reasoning do not reach it.

Two knobs decide the config, both from spec, rendered as TOML keys in place of $overrides in the template:
  endpoint     "local" adapts the request to what Ollama's /v1/responses accepts, in both config modes. The
               multi-agent tools and web_search go: Codex sends the first as a Responses namespace tool and the second
               as a hosted tool, and Ollama answers HTTP 500 Unsupported tool type to either before any inference.
               The developer message goes too, by dropping its two sections, the permissions instructions and the
               skills list: Ollama renders both it and `instructions` as system messages, and the Qwen chat template
               raises "System message must be at the beginning" on the second, an HTTP 400 Codex does not retry. The
               sandbox mode still reaches the model in the environment context. Timeouts and retry counts
               are the same for every base_url, loopback or not, so "cloud" pins nothing.
  config_mode  "normalized" applies the harness configuration rule: web_search disabled (a hosted tool no local
               server runs, and the tasks are offline), request_user_input removed (codex exec rejects it outside
               Plan mode), and plugins off (a fresh CODEX_HOME clones the curated plugin marketplace from GitHub at
               startup, outside the tap). "default" leaves all three on as the control.

For the timeout sweep, spec scale_timer scales Codex's timer on a model request, the 300 s stream idle timeout
between two SSE events, written as model_providers.tap.stream_idle_timeout_ms; at multiplier 1 the key stays unset,
as before. Prepared.timers reports its seconds.

Inside the runner's shell sandbox (spec shell_sandbox, runner/hb_shell_sandbox.py) Codex starts with --sandbox
danger-full-access instead of Harness-Bench's workspace-write. Codex puts every command in a seatbelt sandbox of its own,
and macOS applies no profile inside another, so each command would fail with sandbox_apply: Operation not permitted;
the runner's profile stands in for Codex's own. What Codex tells the model changes only in its sandbox paragraph:
sandbox_mode danger-full-access with network enabled, no writable roots, and an unrestricted permission profile in the
environment context. A Codex permissions profile denying the same reads, tried under the --sandbox workspace-write
Harness-Bench passes, left the files readable.
"""
from __future__ import annotations

import json
import os
import shutil
import string
import subprocess
import tomllib
from pathlib import Path

NAME = "codex"
HB_ADAPTER = "codex"
HB_MODEL_ID = "codex-local"
# Codex speaks only the Responses API; on --endpoint cloud run_hb takes the provider's responses_base_url for it.
WIRE_API = "responses"
HERE = Path(__file__).resolve().parent
TEMPLATE = HERE / "config.template.toml"
# harnesses/codex/fetch_codex.sh unpacks the pinned platform package here.
PACKAGE_VENDOR = HERE.parent.parent / "external" / "codex-cli" / "vendor"
LOCAL_UPSTREAM = {"features.multi_agent": False, "web_search": "disabled",
                  "include_permissions_instructions": False, "skills.include_instructions": False}
NORMALIZED = {"web_search": "disabled", "tools.experimental_request_user_input.enabled": False,
              "features.plugins": False}
# The shell only ever holds this placeholder; the local server ignores it.
KEY_PLACEHOLDER = "local-upstream"
# Codex's state and caches inside the sandbox; not evidence, the tap trace carries every model exchange.
STATE_DIRS = (".codex",)
# Codex's default stream idle timeout (model-provider-info/src/lib.rs:27, 373-377), seconds.
STREAM_IDLE_SEC = 300


class Prepared:
    def __init__(self, *, hb_adapter, hb_model_id, model_cfg, config_path, versions, timers):
        self.hb_adapter = hb_adapter
        self.hb_model_id = hb_model_id
        self.model_cfg = model_cfg
        self.config_path = config_path
        self.versions = versions
        self.timers = timers


def add_args(parser):
    parser.add_argument("--codex", default=None,
                        help="codex binary, default the one harnesses/codex/fetch_codex.sh unpacks under external/codex-cli")


def _binary(args) -> Path:
    if args.codex:
        return Path(args.codex).resolve()
    hits = sorted(PACKAGE_VENDOR.glob("*/bin/codex"))
    if not hits:
        raise SystemExit("no Codex CLI under %s, run harnesses/codex/fetch_codex.sh" % PACKAGE_VENDOR)
    return hits[0]


def _version(codex: Path, run_dir: Path) -> str:
    # Every Codex start creates $CODEX_HOME/tmp/arg0, and without CODEX_HOME that is ~/.codex, so even --version
    # runs against a throwaway home inside the run.
    home = run_dir / "codex-version-home"
    home.mkdir()
    try:
        out = subprocess.run([str(codex), "--version"], capture_output=True, text=True,
                             env=dict(os.environ, CODEX_HOME=str(home)))
    finally:
        shutil.rmtree(home)
    if out.returncode != 0:
        raise SystemExit("%s --version failed: %s" % (codex, (out.stderr or out.stdout).strip()))
    return out.stdout.strip()


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return json.dumps(value)


def stream_idle_sec(spec: dict):
    return spec["scale_timer"](STREAM_IDLE_SEC)


def render_config(spec: dict) -> str:
    """config.toml text for a spec carrying model, tap_base, context_window, endpoint, config_mode and scale_timer."""
    overrides = dict(LOCAL_UPSTREAM) if spec["endpoint"] == "local" else {}
    if spec["config_mode"] == "normalized":
        overrides.update(NORMALIZED)
    idle = stream_idle_sec(spec)
    return string.Template(TEMPLATE.read_text()).substitute(
        model=json.dumps(spec["model"]), base_url=json.dumps(spec["tap_base"]),
        context_window=int(spec["context_window"]),
        overrides="".join("%s = %s\n" % (key, _toml_value(value)) for key, value in overrides.items()),
        provider_timers="" if idle == STREAM_IDLE_SEC else "stream_idle_timeout_ms = %d\n" % round(idle * 1000))


def prepare(run_dir: Path, spec: dict, args) -> Prepared:
    codex = _binary(args)
    versions = {"shell": _version(codex, run_dir), "runtime": "native"}

    source = run_dir / "codex"
    source.mkdir()
    config_path = source / "config.toml"
    text = render_config(spec)
    config_path.write_text(text)
    # Harness-Bench starts Codex with this process's environment.
    os.environ[tomllib.loads(text)["model_providers"]["tap"]["env_key"]] = KEY_PLACEHOLDER

    model_cfg = {"adapter": HB_ADAPTER, "command": str(codex), "user_config": str(config_path),
                 "session_prefix": "harnessbench-codex", "timeout_sec": spec["timeout_sec"], "model": spec["model"],
                 "sandbox": "danger-full-access" if spec.get("shell_sandbox") else "workspace-write"}
    timers = {"stream idle": stream_idle_sec(spec)}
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
