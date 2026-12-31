#!/usr/bin/env python3
"""run_hb: run one Harness-Bench task through a shell (agent harness) with the model endpoint behind the tap,
then write runs/<run_id>/result.json.

    python3.13 runner/run_hb.py --shell openclaw --task 057-interruption-resume --model <model id> \
        --upstream http://127.0.0.1:11434/v1 --context-window 65536 --reasoning \
        --state nominal --result-seed 1 --node <node 24.16+ or 26.1+>

This file is shell-agnostic. Everything a shell needs to know about itself lives in its adapter module,
harnesses/<shell>/adapter.py, which the runner loads by name: the adapter contributes its own CLI flags,
generates the shell config (provider baseUrl set to the tap), names the Harness-Bench adapter to drive, and
cleans its own state out of the sandbox afterwards. See harnesses/README.md for the adapter contract.

Harness-Bench is fetched by scripts/fetch_harness_bench.sh and imported at run time; nothing from it is copied
into this repository. Sandboxes stay where Harness-Bench's own config puts them, so the model is shown the same
workspace path as in a plain Harness-Bench run. Three of its behaviours change inside this process only: its usage
proxy passes a shell's hang-up on to the tap (runner/hb_client_abort.py), task code is imported and graded without
writing bytecode into the shared task directory, and a task hook that raises after a round fails the run with score 0
instead of ending it before grading. The grading venv's site-packages go first on sys.path, because the oracles run
in this process.

result.json holds the run identity (shell, endpoint, config mode, state, screen and result seeds, timeout multiplier,
fault timing, the tap's recovery strategy with its totals, the tap's decoding mode) with the timers in force, the oracle result, the usage
summary, both trace paths, the fault parameters with the tap's fault schedule and exposure, the faults the shell saw
and the tries the recovery layer absorbed, any writes the model made outside its sandbox, tool calls that reached into
the benchmark's task directories, errors a task hook raised, the harness rounds with their budgets, and one row per
model call with the raw inputs of rho: first-token wait, output tokens, decode throughput, tool wait, retry backoff, the
round budget left, the time the recovery layer added, and the shell's request timers for that call. The state and seed
fields are the matrix scheduler's key: a config is screened once at the screen seed, then, if it passes, run at each
result seed across the states. A timeout multiplier scales the shell's timers on its model requests, which the adapter
sets and reports; the round budget stays the task's own (ssot 3.3, S3 timeout sweep). The shell and every command it
runs work under a macOS seatbelt profile that keeps the benchmark's grading files and every other copy of an answer on
this machine unreadable, while grading reads them in this process (runner/hb_shell_sandbox.py).

The optional development control --task-recovery codex-resume runs a failed Codex turn again via its native session
resume, only on a visible terminal model-request error. --task-recovery-max-restarts and --task-recovery-wait-s bound
its attempts inside the original round deadline. run.task_recovery and rounds[].task_recovery disclose the policy and
attempts; usage sums all tap attempts, with unknown totals when usage is missing and no strict monetary cap. Off is the
default and leaves the existing path and run keys unchanged. This control does not implement offline session replay.
--provider-rate-limit-policy retain gives either arm the same disposition: keep its original oracle, limits and all
attempt usage, without scheduler replacement. replace preserves the old replacement rule and is refused with task
recovery. An omitted setting retains legacy defaults (retain for natural/task recovery, replace otherwise).
"""
import argparse
import contextlib
import dataclasses
import importlib.metadata
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import tap_proxy  # noqa: E402
import hb_shell_sandbox  # noqa: E402
import task_recovery  # noqa: E402
from hardware import HardwareSampler

HARNESSES = ROOT / "harnesses"
FAULT_ARGS = ("fault_rate", "fault_seed", "fault_types", "fault_latency_ms", "fault_partial_fraction", "fault_schedule",
              "fault_windows", "fault_window_s", "fault_horizon_s", "fault_cluster_size", "fault_cluster_gap_s",
              "fault_anchor_request")
RECOVERY = tuple(tap_proxy.RECOVERY_WAITS_S)
FAILED_FAULTS = {"rate_limit", "reset", "partial"}
STATES = ("nominal", "injected", "natural")
DEFAULT_INJECTED_RATE = 0.2
# The harness inherits this environment. Cloud endpoints and keys must not reach it, and the Harness-Bench
# process grade calls a cloud judge whenever it finds a key.
CLOUD_ENV_PREFIXES = ("ANTHROPIC_", "OPENAI_", "CLAUDE_", "GEMINI_", "GOOGLE_API", "DEEPSEEK_", "OPENROUTER_", "RUBRIC_")
ABS_PATH = re.compile(r"/(?:Users|opt|usr|private|var|tmp|Applications)/[^\s\"'\\]+")
# The files that grade a task. They sit in the task directory, a few levels above the sandbox and readable from it.
GRADING_FILES = r"ground_truth\.json|oracle_grade\.py"
# A shell's request timer without a limit (--timeout-multiplier inf) gets the largest value every shell takes: OpenClaw
# clamps a timer at 2147e6 ms, and a socket timeout, which httpx under LiteLLM and Hermes sets, refuses inf.
UNLIMITED_TIMER_SEC = 2147000


def timer_scaler(multiplier):
    """spec["scale_timer"]: the seconds of a shell's model-request timer at multiplier 1 -> the seconds its adapter
    applies. A whole number stays an int, so a config written at multiplier 1 is unchanged."""
    def scale(seconds):
        value = min(seconds * multiplier, UNLIMITED_TIMER_SEC)
        return int(value) if float(value).is_integer() else value
    return scale


def answer_roots(hb_root, work_root, runs, local_config):
    """What the shell must not read (runner/hb_shell_sandbox.py): the benchmark checkouts with their task files, oracles,
    git history and every run's sandbox, this repository's tasks, receipts, git history, runs and traces, and the paths
    the local config lists under shell_sandbox_deny, such as another copy of the tasks or agent transcripts that quote
    them. The ones that exist, resolved."""
    roots = [hb_root, work_root, ROOT / "tasks", ROOT / ".ai", ROOT / ".git", ROOT / "runs", runs, ROOT / "traces"]
    roots += sorted((ROOT / "external").glob("terminal-bench*"))
    try:
        roots += [Path(os.path.expanduser(p)) for p in load_json(local_config).get("shell_sandbox_deny") or []]
    except (OSError, ValueError):
        pass
    return sorted({Path(p).resolve() for p in roots if Path(p).exists()})


def load_adapter(shell):
    path = HARNESSES / shell / "adapter.py"
    if not path.is_file():
        raise SystemExit("no adapter for shell %r at %s" % (shell, path))
    spec = importlib.util.spec_from_file_location("harness_adapter_%s" % shell, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_text(cmd):
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit("%s failed: %s" % (" ".join(str(c) for c in cmd), (out.stderr or out.stdout).strip()))
    return out.stdout.strip()


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def provider_base_path(local_config, provider, wire_api):
    """The version path of a cloud provider's base URL, which run_hb places after the tap's address. A shell that
    speaks the Responses API takes the provider's responses_base_url when it has one (Zhipu serves Chat Completions
    under /api/paas/v4 and Responses under /api/v1). The tap forwards to the origin of base_url, so both must share it."""
    try:
        entry = (load_json(local_config).get("providers") or {})[provider]
        base_url = entry["base_url"]
    except (OSError, json.JSONDecodeError, KeyError) as exc:
        raise SystemExit("--provider %r not found in %s: %s" % (provider, local_config, exc))
    url = (entry.get("responses_base_url") or base_url) if wire_api == "responses" else base_url
    if urlsplit(url)[:2] != urlsplit(base_url)[:2]:
        raise SystemExit("provider %r: responses_base_url %s is not on the origin of base_url %s, which the tap forwards to"
                         % (provider, url, base_url))
    return urlsplit(url).path


def grading_site_packages(venv):
    """The grading venv's site-packages when the venv was built for this interpreter's Python version, else None.
    Oracles are imported and run inside this process, so a package an oracle imports at the top (yaml in 044 and 080)
    has to be importable here; the venv's bin on PATH serves only the python3 an oracle starts."""
    venv = Path(venv)
    site = venv / "lib" / ("python%d.%d" % sys.version_info[:2]) / "site-packages"
    try:
        cfg = {k.strip(): v.strip() for k, v in (line.split("=", 1) for line in (venv / "pyvenv.cfg").read_text().splitlines()
                                                  if "=" in line)}
    except OSError:
        return None
    version = cfg.get("version") or cfg.get("version_info") or ""
    if tuple(int(x) for x in version.split(".")[:2] if x.isdigit()) != sys.version_info[:2] or not site.is_dir():
        return None
    return site


def grading_packages(site):
    """Name and version of every distribution in the grading venv's site-packages, for the run card."""
    if site is None:
        return None
    return dict(sorted((d.metadata["Name"], d.version) for d in importlib.metadata.distributions(path=[str(site)])))


def snapshot(root):
    """The set of paths under root right now, for a before/after diff. Tolerates concurrent runs mutating it."""
    try:
        return {str(p) for p in Path(root).rglob("*")}
    except OSError:
        return set()


def as_text(value):
    if value is None:
        return ""
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)


def resolve_task(tasks, key):
    if key in tasks:
        return tasks[key]
    if key.isdigit():
        hits = [t for tid, t in tasks.items() if tid.split("-", 1)[0].isdigit() and int(tid.split("-", 1)[0]) == int(key)]
        if len(hits) == 1:
            return hits[0]
    raise SystemExit("unknown or ambiguous task: %s" % key)


class RoundClock:
    """Times each harness round around the Harness-Bench adapter, with the round's processes in the shell sandbox when a
    guard is given. The adapter lets its subprocess timeout escape, which would end the Harness-Bench run before
    grading; that case comes back as a failed round instead."""

    def __init__(self, inner, rounds, guard=None, recovery=None):
        self.inner = inner
        self.rounds = rounds
        self.guard = guard
        self.recovery = recovery

    def run(self, ctx):
        from harnessbench.models import AdapterRunResult
        start = time.time()
        monotonic_start = time.monotonic() if self.recovery else None
        killed = False
        try:
            with self.guard.round(self.inner, ctx.sandbox) if self.guard else contextlib.nullcontext():
                result = self.recovery.run(self.inner, ctx, started=monotonic_start) if self.recovery else self.inner.run(ctx)
        except subprocess.TimeoutExpired as exc:
            killed = True
            result = AdapterRunResult(ok=False, command=[str(c) for c in (exc.cmd or [])], stdout=as_text(exc.stdout),
                                      stderr=as_text(exc.stderr), metadata={"killed_after_sec": exc.timeout})
        self.rounds.append({"round": len(self.rounds) + 1, "start": start, "end": time.time(), "timeout_sec": ctx.timeout_sec,
                            "ok": result.ok, "returncode": result.metadata.get("returncode"),
                            "killed_by_runner": killed or bool(result.metadata.get("timed_out"))})
        if self.recovery:
            self.rounds[-1]["task_recovery"] = result.metadata.get("task_recovery")
        return result


def _events(resp):
    if isinstance(resp, dict):
        return [resp]
    out = []
    if isinstance(resp, str):
        for line in resp.splitlines():
            data = line[5:].strip() if line.startswith("data:") else ""
            if data and data != "[DONE]":
                try:
                    out.append(json.loads(data))
                except json.JSONDecodeError:
                    pass
    return out


def _usage_norm(u):
    """Chat Completions calls tokens prompt/completion; the Responses API calls them input/output. Same numbers."""
    if not isinstance(u, dict):
        return {}
    return {"prompt_tokens": u.get("prompt_tokens") or u.get("input_tokens"),
            "completion_tokens": u.get("completion_tokens") or u.get("output_tokens")}


def _response_object(ev):
    """The response object of one event: the event itself, or its nested `response` for a Responses stream event."""
    return ev.get("response") if isinstance(ev.get("response"), dict) else ev


def response_facts(entry):
    """Usage and finish of one logged response across shapes: Chat Completions streaming (SSE deltas) or
    non-streaming (choices[].message), and the Responses API (output items, input/output token names)."""
    usage, finish = {}, None
    for ev in _events(entry.get("response")):
        if not isinstance(ev, dict):
            continue
        if isinstance(ev.get("usage"), dict):
            usage = _usage_norm(ev["usage"])
        for c in ev.get("choices") or []:
            if c.get("finish_reason"):
                finish = c["finish_reason"]
        obj = _response_object(ev)
        if obj is not ev or obj.get("object") == "response":
            if isinstance(obj.get("usage"), dict):
                usage = _usage_norm(obj["usage"])
            if obj.get("status"):
                finish = obj["status"]
    return usage, finish


def tool_calls(entry):
    """(name, arguments) of each tool call in one logged response, across the same shapes as response_facts.
    Chat streaming deltas are accumulated by index; a non-streaming message and the Responses API output are read
    whole. For a Responses stream only the last output (from response.completed) is kept, so items are not
    double-counted across its output_item and completed events."""
    stream = {}
    whole = []
    responses_output = None
    for ev in _events(entry.get("response")):
        if not isinstance(ev, dict):
            continue
        for ch in ev.get("choices") or []:
            for tc in (ch.get("delta") or {}).get("tool_calls") or []:
                slot = stream.setdefault(tc.get("index", 0), {"name": "", "args": ""})
                fn = tc.get("function") or {}
                slot["name"] += fn.get("name") or ""
                slot["args"] += fn.get("arguments") or ""
            for tc in ((ch.get("message") or {}).get("tool_calls")) or []:
                fn = tc.get("function") or {}
                whole.append((fn.get("name") or "", fn.get("arguments") or ""))
        obj = _response_object(ev)
        if obj.get("output") is not None:
            responses_output = obj["output"]
    for item in responses_output or []:
        if isinstance(item, dict) and item.get("type") == "function_call":
            args = item.get("arguments")
            whole.append((item.get("name") or "", args if isinstance(args, str) else json.dumps(args or {})))
    whole += [(c["name"], c["args"]) for c in (stream[k] for k in sorted(stream))]
    return whole


def resubmits(earlier, messages):
    """True when a request carries the transcript of an earlier failed one. A retry keeps everything before the
    trailing user messages and may rewrite those (the shell re-wraps the interrupted prompt and appends its runtime
    context), so only the part before them is compared; a finalization pass rebuilds the transcript and fails this."""
    cut = len(earlier)
    while cut and earlier[cut - 1].get("role") == "user":
        cut -= 1
    return cut > 0 and messages[:cut] == earlier[:cut]


def is_model_call(entry):
    """A POST to the model: Chat Completions or the Responses API. Codex speaks only the Responses API."""
    path = str(entry.get("path", "")).split("?")[0].rstrip("/")
    return entry.get("method") == "POST" and (path.endswith("/chat/completions") or path.endswith("/responses"))


def _request_messages(entry):
    """The transcript a request carried, for the retry check: Chat Completions `messages`, or the Responses
    API `input` list (Codex sends the running transcript there)."""
    req = entry.get("request") or {}
    msgs = req.get("messages")
    if isinstance(msgs, list):
        return msgs
    inp = req.get("input")
    return inp if isinstance(inp, list) else []


def model_steps(trace, rounds, t_start, call_timers=None):
    """One row per model call seen by the tap, with the raw inputs of rho. call_timers is the adapter's timers
    function when it has one; it gives the shell's request timers in force for a call from the request body.

    With the tap's recovery layer on, a line describes the try the shell was handed, but its ms and first_byte_ms count
    from the request's arrival and so include the tries the layer retried and its waits, which is what the shell's
    timers saw. first_token_wait_ms is the delivered try's own wait, first_byte_ms minus that try's start_ms, and
    recovery_extra_ms is the time from arrival to the start of the delivered try."""
    steps, last_in_round = [], {}
    for e in trace:
        if not is_model_call(e):
            continue
        rnd = next((r for r in rounds if r["start"] <= e["ts"] <= r["end"]), None)
        usage, finish = response_facts(e)
        messages = _request_messages(e)
        has_tools = len(tool_calls(e)) > 0
        out_tokens = usage.get("completion_tokens")
        stream = bool(e.get("stream"))
        recovery = e.get("recovery") or {}
        tries = recovery.get("tries") or []
        first = e.get("first_byte_ms") if stream else None
        decode_ms = e["ms"] - first if first is not None else None
        kind = (e.get("fault") or {}).get("kind")
        step = {
            "n": e["n"], "round": rnd["round"] if rnd else None, "t_s": round(e["ts"] - t_start, 3), "ms": e["ms"],
            "status": e["status"], "stream": stream, "fault": kind, "finish": finish,
            "prompt_tokens": usage.get("prompt_tokens"), "output_tokens": out_tokens,
            "first_token_wait_ms": first - tries[-1]["start_ms"] if first is not None and tries else first,
            "throughput_tok_s": round((out_tokens - 1) * 1000.0 / decode_ms, 2) if out_tokens and out_tokens > 1 and decode_ms else None,
            "tool_wait_ms": None, "retry_backoff_ms": None,
            "remaining_budget_ms": round(rnd["timeout_sec"] * 1000 - (e["ts"] - rnd["start"]) * 1000) if rnd else None,
            "recovery_extra_ms": recovery.get("extra_ms"), "absorbed": recovery.get("absorbed"),
            "timers": call_timers(e.get("request")) if call_timers else None,
        }
        prev = last_in_round.get(step["round"])
        if prev is not None:
            gap = round(e["ts"] * 1000 - (prev["ts"] * 1000 + prev["ms"]))
            if prev["failed"]:
                if resubmits(prev["messages"], messages):
                    step["retry_backoff_ms"] = gap
            elif prev["has_tools"]:
                step["tool_wait_ms"] = gap
        last_in_round[step["round"]] = {"ts": e["ts"], "ms": e["ms"], "has_tools": has_tools, "messages": messages,
                                        "failed": e["status"] != 200 or kind in FAILED_FAULTS}
        steps.append(step)
    return steps


def _absorbed(entry):
    """The tries of one trace line that the tap's recovery layer retried instead of handing them to the shell."""
    recovery = entry.get("recovery") or {}
    return (recovery.get("tries") or [])[:recovery.get("absorbed") or 0]


def absorbed_tries(trace):
    """Tries the recovery layer absorbed: [{n, try, fault, status, outcome}], fault the injected kind, or null for a
    failure the upstream really returned. The injected list keeps only the faults the shell saw."""
    rows = []
    for e in trace:
        if is_model_call(e):
            rows += [{"n": e["n"], "try": x.get("try"), "fault": (x.get("fault") or {}).get("kind"),
                      "status": x.get("status"), "outcome": x.get("outcome")} for x in _absorbed(e)]
    return rows


def provider_rate_limits(trace):
    """Rate limits and overloads the upstream really returned, as opposed to tap-injected ones: HTTP 429, HTTP
    503 (Google returns UNAVAILABLE at high demand), or a Zhipu-style body code 1302 / 1305. These are a natural
    perturbation; the scheduler keeps them out of the nominal denominator. The try the shell got and every try the
    recovery layer absorbed are scanned; a try with an injected fault is not a real limit. try is the index within
    recovery.tries, null without the recovery layer."""
    hits = []
    for e in trace:
        if not is_model_call(e):
            continue
        tries = (e.get("recovery") or {}).get("tries") or []
        seen = [(len(tries) - 1 if tries else None, e.get("fault"), e.get("status"), e.get("response"))]
        seen += [(x.get("try"), x.get("fault"), x.get("status"), x.get("response")) for x in _absorbed(e)]
        for index, fault, status, body in seen:
            if fault:
                continue
            text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
            code = next((c for c in ("1302", "1305") if ('"code":' + c) in text or ('"code": "' + c) in text or ('"code":"' + c) in text), None)
            if status in (429, 503) or code:
                hits.append({"n": e["n"], "try": index, "status": status, "code": code})
    return hits


# Tool names that only read, per shell, so a path they touch is not a stray write. A shell not listed scans every
# tool (mini-SWE-agent has one tool, bash, which can write, so nothing is excluded).
READONLY_TOOLS = {
    "openclaw": {"read", "ls", "grep", "find", "dir_list", "dir_fetch", "file_fetch"},
    "mini-swe-agent": set(),
    "hermes": {"read_file", "search_files", "skill_view", "skills_list", "tool_describe", "tool_search",
               "vision_analyze", "memory", "delegate_task", "tool_call"},
    # The tools Codex 0.154 offers in its 057 traces: exec_command and write_stdin run commands, reads included;
    # view_image reads, the goal and multi_agent_v1 sub-agent tools touch no file, request_user_input asks the user.
    "codex": {"view_image", "get_goal", "create_goal", "update_goal", "request_user_input",
              "spawn_agent", "send_input", "wait_agent", "resume_agent", "close_agent"},
}


def stray_writes(trace, sandbox, shell):
    """Absolute paths the model addressed in a tool call that fall outside its sandbox. The shell's read-only
    tools are ignored; the rest are where a mangled path can create a file or run a command in the wrong place."""
    sandbox = str(sandbox)
    readonly = READONLY_TOOLS.get(shell, set())
    hits = []
    for e in trace:
        if not is_model_call(e):
            continue
        for name, args in tool_calls(e):
            if name in readonly:
                continue
            for p in ABS_PATH.findall(args):
                if not p.startswith(sandbox):
                    hits.append({"n": e["n"], "tool": name, "path": p})
    return hits


def task_dir_access(trace, tasks_root, task_ids):
    """Tool calls that reach into the benchmark's task directories, read-only tools included: a path under
    tasks_root, a relative path to tasks/<task id>, or a grading file by name. A task directory holds the ground
    truth and the oracle and can be read from the sandbox; a call like this is a violation the run records, not one
    the runner blocks."""
    tail = r"""[^\s"'\\]*"""
    ids = "|".join(re.escape(t) for t in sorted(task_ids, key=len, reverse=True))
    pattern = re.compile("|".join([re.escape(str(tasks_root)) + tail] + [r"tasks/(?:%s)(?![\w-])%s" % (ids, tail)] * bool(ids)
                                  + [GRADING_FILES]))
    hits = []
    for e in trace:
        if not is_model_call(e):
            continue
        for name, args in tool_calls(e):
            matches = sorted(set(pattern.findall(args.replace("\\/", "/"))))
            if matches:
                hits.append({"n": e["n"], "tool": name, "matches": matches})
    return hits


@contextlib.contextmanager
def no_bytecode():
    """Task code is imported from the shared task directory (hooks.py when the run starts, oracle_grade.py when it is
    graded), and an oracle may start python3 in the workspace. With bytecode writing off in this process and in its
    children, none of it leaves __pycache__ behind for the next run."""
    flag, env = sys.dont_write_bytecode, os.environ.get("PYTHONDONTWRITEBYTECODE")
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        yield
    finally:
        sys.dont_write_bytecode = flag
        if env is None:
            os.environ.pop("PYTHONDONTWRITEBYTECODE", None)
        else:
            os.environ["PYTHONDONTWRITEBYTECODE"] = env


def without_bytecode(fn):
    def call(*args, **kwargs):
        with no_bytecode():
            return fn(*args, **kwargs)
    return call


def guarded_hooks(load_hooks, errors):
    """Harness-Bench's load_hooks with the task's after_round made non-fatal. An after_round that raises, such as
    007's leak check, would end the Harness-Bench run before grading. Here its error goes into errors, the round is
    marked not ok so Harness-Bench runs no further round, and the run is graded; main then scores it 0."""
    def load(task):
        hooks = load_hooks(task)
        after = getattr(hooks, "after_round", None)
        if callable(after):
            def after_round(runtime, state, adapter_result):
                try:
                    return after(runtime, state, adapter_result)
                except Exception as exc:
                    error = {"hook": "after_round", "round": int(runtime.get("round_index", -1)) + 1,
                             "error": "%s: %s" % (type(exc).__name__, exc)}
                    errors.append(error)
                    sys.stderr.write("run_hb: after_round raised in round %d, the run scores 0: %s\n"
                                     % (error["round"], error["error"]))
                    adapter_result.ok = False
                    return None
            hooks.after_round = after_round
        return hooks
    return load


def build_parser():
    ap = argparse.ArgumentParser(prog="run_hb")
    ap.add_argument("--shell", required=True, help="agent harness with an adapter under harnesses/<shell>/")
    ap.add_argument("--task", required=True, help="Harness-Bench task id, or its leading number")
    ap.add_argument("--model", required=True, help="model id as the upstream serves it")
    ap.add_argument("--upstream", required=True, help="OpenAI-compatible base URL with its version path, e.g. http://127.0.0.1:11434/v1; the tap forwards here on --endpoint local")
    ap.add_argument("--provider", default=None, help="on --endpoint cloud, the provider in --local-config: the tap reads its key from the Keychain and forwards to its base_url instead of --upstream")
    ap.add_argument("--local-config", default=str(HERE / "matrix-local.json"), help="git-ignored provider table (base_url, Keychain location) the tap and --provider read")
    ap.add_argument("--grading-venv", default=str(ROOT / "external" / "grading-venv"), help="grading venv: its bin goes on PATH for the python3 an oracle starts, its site-packages first on sys.path for the oracles this process imports")
    ap.add_argument("--shell-sandbox", choices=("on", "off"), default="on",
                    help="on: the shell and its commands run under a macOS seatbelt profile that keeps the benchmark's grading files and other answers unreadable (runner/hb_shell_sandbox.py); off only to debug a shell")
    ap.add_argument("--context-window", type=int, required=True, help="context the server actually gives this model")
    ap.add_argument("--max-tokens", type=int, default=8192)
    ap.add_argument("--reasoning", action="store_true", help="the model emits reasoning")
    ap.add_argument("--endpoint", choices=("local", "cloud"), default="local",
                    help="cloud pins the shell's cloud model idle timeout even though the tap is loopback")
    ap.add_argument("--config-mode", choices=("normalized", "default"), default="normalized",
                    help="normalized applies the harness configuration rule; default is the control")
    ap.add_argument("--state", choices=STATES, default="nominal", help="runtime state this run represents")
    ap.add_argument("--screen-seed", type=int, default=1, help="seed of the nominal screening pass a config must pass first")
    ap.add_argument("--result-seed", type=int, default=None, help="this run's result seed; defaults to the screen seed")
    ap.add_argument("--timeout-sec", type=int, default=None, help="harness budget per round, default the task's")
    ap.add_argument("--timeout-multiplier", type=float, default=None,
                    help="scale of the shell's timers on its model requests, which its adapter sets and reports, for the "
                         "timeout sweep; the round budget stays the task's own or --timeout-sec; inf for no limit")
    ap.add_argument("--tap-port", type=int, default=0, help="0 binds a free port")
    ap.add_argument("--picchio", default=None, help="optional hardware guard target; missing samples stay UNKNOWN")
    for name in FAULT_ARGS:
        ap.add_argument("--" + name.replace("_", "-"), default=None, help="tap override, see runner/tap_proxy.py; usually derived from --state and --result-seed")
    ap.add_argument("--recovery", choices=RECOVERY, default=None,
                    help="tap recovery strategy that retries a failed model request for the shell (runner/tap_proxy.py); "
                         "runs with --fault-schedule or without injected faults, not with a per-request fault rate")
    ap.add_argument("--decoding", choices=tap_proxy.DECODING_MODES, default=None,
                    help="tap decoding mode: greedy rewrites every model request's sampling fields to greedy decoding "
                         "the same way for every shell (runner/tap_proxy.py); default leaves them as the shell sent them")
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--task-recovery", choices=("off", task_recovery.MODE), default="off",
                    help="optional development control: resume Codex after a visible request error within the same round deadline")
    ap.add_argument("--task-recovery-max-restarts", type=int, default=1, help="maximum resumes per round when enabled")
    ap.add_argument("--task-recovery-wait-s", type=float, default=2.0, help="fixed wait before each resume, charged to the round")
    ap.add_argument("--provider-rate-limit-policy", choices=task_recovery.RATE_LIMIT_POLICIES, default=None,
                    help="retain the original result or replace a real rate-limited task; default retain for task recovery/natural, replace otherwise")
    ap.add_argument("--runs", default=str(ROOT / "runs"))
    ap.add_argument("--hb-root", default=str(ROOT / "external" / "harness-bench"))
    return ap


def fault_argv(args, result_seed):
    """The tap fault and recovery flags for this run. --state sets the defaults; explicit --fault-* override. A
    wall-clock --fault-schedule replaces the per-request draw, so its rate defaults to 0: the tap refuses a schedule
    with a positive rate, and a recovery strategy with any per-request rate above 0."""
    values = {name: getattr(args, name) for name in FAULT_ARGS}
    if values["fault_rate"] is None:
        values["fault_rate"] = DEFAULT_INJECTED_RATE if args.state == "injected" and not values["fault_schedule"] else 0.0
    if values["fault_seed"] is None:
        values["fault_seed"] = result_seed
    values["recovery"] = args.recovery
    values["decoding"] = args.decoding
    argv = []
    for name, value in values.items():
        if value is not None:
            argv += ["--" + name.replace("_", "-"), str(value)]
    return argv


def main(argv=None):
    args, extra = build_parser().parse_known_args(argv)
    try:
        recovery_policy = task_recovery.settings(vars(args))
        rate_limit_policy = task_recovery.rate_limit_policy(args.state, bool(recovery_policy), args.provider_rate_limit_policy)
    except ValueError as exc:
        raise SystemExit(str(exc))
    if recovery_policy and args.shell != "codex":
        raise SystemExit("--task-recovery codex-resume requires --shell codex")
    adapter = load_adapter(args.shell)
    shell_parser = argparse.ArgumentParser(prog="run_hb --shell " + args.shell, add_help=False)
    if hasattr(adapter, "add_args"):
        adapter.add_args(shell_parser)
    shell_args = shell_parser.parse_args(extra)
    if args.shell_sandbox == "on" and not hb_shell_sandbox.available():
        raise SystemExit("--shell-sandbox on needs macOS %s; --shell-sandbox off is only for debugging a shell"
                         % hb_shell_sandbox.SANDBOX_EXEC)

    hb_root = Path(args.hb_root).resolve()
    if not (hb_root / "src" / "harnessbench").is_dir():
        raise SystemExit("Harness-Bench not found at %s, run scripts/fetch_harness_bench.sh" % hb_root)
    sys.path.insert(0, str(hb_root / "src"))
    # Oracles are imported and run in this process, so the packages they import at the top come from the grading venv
    # too; its pinned copies go first, ahead of whatever this interpreter has installed.
    grading_site = grading_site_packages(args.grading_venv)
    if grading_site:
        sys.path.insert(0, str(grading_site))
    elif Path(args.grading_venv).is_dir():
        sys.stderr.write("run_hb: grading venv at %s was built for another Python; oracles import this interpreter's own "
                         "packages (harnesses/grading/install.sh)\n" % args.grading_venv)
    from harnessbench import runner as hb_runner
    from harnessbench.config import load_app_config
    from harnessbench.tasks import load_tasks
    import hb_client_abort; hb_client_abort.install()  # noqa: E702  a shell's hang-up reaches the tap through the usage proxy
    import hb_stream_through; hb_stream_through.install()  # noqa: E702  a streamed answer reaches the shell as it arrives

    for key in [k for k in os.environ if k.startswith(CLOUD_ENV_PREFIXES)]:
        del os.environ[key]
    os.environ["HARNESSBENCH_SKIP_PROCESS_GRADE"] = "1"
    os.environ["HARNESSBENCH_SKIP_ORACLE_QUALITY_LLM"] = "1"
    # Every shell inherits this env (the Harness-Bench adapters os.environ.copy()). httpx under LiteLLM and other
    # Python shells read the macOS system proxy but not its exception list, so their loopback calls to the tap get
    # bounced through the proxy and 502. NO_PROXY keeps the shell -> tap hop off the proxy; the tap -> cloud hop,
    # in this process, still uses the system proxy because the upstream host is not in this list.
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"

    tasks = load_tasks(hb_root / "tasks")
    task = resolve_task(tasks, args.task)
    # The round budget is the task's own timeout or --timeout-sec. The multiplier scales only the shell's timers on its
    # model requests, through the adapter (spec scale_timer), so a sweep arm differs from the nominal run in those alone.
    timeout_sec = args.timeout_sec or task.timeout_sec
    multiplier = 1.0 if args.timeout_multiplier is None else args.timeout_multiplier
    if not multiplier > 0:
        raise SystemExit("--timeout-multiplier needs a positive number, or inf for no limit")
    # The state is the run's slot in the analysis, so the faults have to agree with it.
    rate = None if args.fault_rate is None else float(args.fault_rate)
    if args.state != "injected" and (args.fault_schedule or rate):
        raise SystemExit("--state %s injects nothing; --fault-schedule or a --fault-rate above 0 needs --state injected"
                         % args.state)
    if args.state == "injected" and not args.fault_schedule and rate == 0:
        raise SystemExit("--state injected with --fault-rate 0 and no --fault-schedule would inject nothing")
    if args.recovery and (rate or (args.state == "injected" and not args.fault_schedule)):
        raise SystemExit("--recovery retries a request under its own number, which a per-request --fault-rate would fault "
                         "again; inject with --fault-schedule instead")
    result_seed = args.result_seed if args.result_seed is not None else args.screen_seed
    run_id = args.run_id or "%s-%s-%s-%s-%s-r%s" % (time.strftime("%Y%m%d-%H%M%S"), task.task_id, args.shell,
                                                     args.endpoint if args.endpoint == "cloud" else args.config_mode,
                                                     args.state, result_seed)
    run_dir = Path(args.runs).resolve() / run_id
    # The generated id has no fault timing, strategy, fault types or multiplier in it, so two arms of one slot started in
    # the same second by the scheduler's parallel cloud workers would share it; the later one takes a numbered suffix.
    for attempt in range(2, 100):
        try:
            run_dir.mkdir(parents=True)
            break
        except FileExistsError:
            if args.run_id:
                raise
            run_dir = run_dir.with_name("%s-%d" % (run_id, attempt))
    run_id = run_dir.name
    tap_trace = run_dir / "tap.jsonl"
    # Node and other runtimes keep a compile cache under TMPDIR; pointing TMPDIR into the run leaves nothing on the
    # machine once the run's tmp is removed.
    tmp_dir = run_dir / "tmp"
    tmp_dir.mkdir()
    os.environ["TMPDIR"] = str(tmp_dir)

    # On cloud the tap reads the provider's key from the Keychain and forwards to the origin of its base_url; it must
    # not be given a bare --upstream (no key), or the real provider returns 401. run_hb places the provider's version
    # path after the tap host, from the same git-ignored table; an adapter declaring WIRE_API = "responses" gets the
    # provider's Responses path.
    if args.endpoint == "cloud":
        if not args.provider:
            raise SystemExit("--endpoint cloud needs --provider (the provider in --local-config)")
        base_path = provider_base_path(args.local_config, args.provider, getattr(adapter, "WIRE_API", "chat"))
        tap_argv = ["--provider", args.provider, "--local-config", args.local_config,
                    "--port", str(args.tap_port), "--trace", str(tap_trace)]
    else:
        up = urlsplit(args.upstream)
        base_path = up.path
        tap_argv = ["--upstream", "%s://%s" % (up.scheme, up.netloc), "--port", str(args.tap_port), "--trace", str(tap_trace)]
    tap_argv += fault_argv(args, result_seed)
    try:
        srv, tap_args = tap_proxy.build_server(tap_argv)
    except SystemExit:
        shutil.rmtree(run_dir, ignore_errors=True)  # the tap refused its flags; a run that never started leaves nothing
        raise
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    tap_base = "http://%s:%d%s" % (tap_args.host, srv.server_address[1], base_path.rstrip("/"))

    spec = {"model": args.model, "tap_base": tap_base, "context_window": args.context_window,
            "max_tokens": args.max_tokens, "reasoning": args.reasoning, "endpoint": args.endpoint,
            "config_mode": args.config_mode, "timeout_sec": timeout_sec, "timeout_multiplier": multiplier,
            "scale_timer": timer_scaler(multiplier), "shell_sandbox": args.shell_sandbox == "on"}
    prepared = adapter.prepare(run_dir, spec, shell_args)
    # Seconds of every timer in force. The round deadline is the runner's; an adapter that reports its shell's timers
    # adds them for the run and, per model call, from the request body (harnesses/README.md).
    call_timers = getattr(prepared, "timers", None)
    if multiplier != 1 and not call_timers:
        srv.shutdown()
        srv.server_close()
        shutil.rmtree(run_dir, ignore_errors=True)
        raise SystemExit("--timeout-multiplier: the %s adapter reports no timers, so nothing records what it scaled" % args.shell)
    timers = {"round deadline": timeout_sec}
    if call_timers:
        timers.update(call_timers())

    # The sandbox path is part of the prompt. With the run id inside it the path got long and repetitive enough for
    # a small model to mangle, so sandboxes stay where Harness-Bench's own config puts them. Results go per run
    # because Harness-Bench names its result file by task alone.
    app = dataclasses.replace(load_app_config(), results_dir=run_dir / "hb-results")
    app.results_dir.mkdir()
    # Every process of a round, the shell and the commands it runs, works under a seatbelt profile that denies reading
    # and writing where answers are, leaves this run's directory and the round's sandbox open, and lets them connect
    # only to loopback minus the ports the local config closes; graders and hooks run in this process, outside it
    # (runner/hb_shell_sandbox.py).
    guard = None
    if args.shell_sandbox == "on":
        deny_ports = (load_json(args.local_config).get("shell_sandbox_deny_ports") or []) if Path(args.local_config).is_file() else []
        guard = hb_shell_sandbox.Guard(answer_roots(hb_root, app.work_root, Path(args.runs), args.local_config), [run_dir],
                                       run_dir / "shell-sandbox.sb", deny_ports)
    # Some oracles grade by running `python3 -m pytest`, and this machine's python3 has no pytest. Put the
    # repo-local grading venv's bin on PATH so that python3 resolves to it during the run; nothing global changes.
    grading_bin = Path(args.grading_venv) / "bin"
    if grading_bin.is_dir():
        os.environ["PATH"] = str(grading_bin) + os.pathsep + os.environ.get("PATH", "")
    else:
        sys.stderr.write("run_hb: no grading venv at %s; pytest-graded tasks will fail (harnesses/grading/install.sh)\n" % args.grading_venv)
    rounds, hook_errors = [], []
    build_adapter = hb_runner.build_adapter
    recovery = task_recovery.CodexRecovery(recovery_policy) if recovery_policy else None
    hb_runner.build_adapter = lambda name: RoundClock(build_adapter(name), rounds, guard, recovery)
    hb_runner.load_hooks = guarded_hooks(without_bytecode(hb_runner.load_hooks), hook_errors)
    hb_runner.run_oracle = without_bytecode(hb_runner.run_oracle)

    sys.stderr.write("run_hb %s: %s through %s, tap %s, trace %s\n"
                     % (run_id, task.task_id, prepared.versions.get("shell", args.shell), tap_base, tap_trace))
    t_start = time.time()
    work_before = snapshot(app.work_root)
    hb, error = None, None
    hardware_sampler = HardwareSampler(args.picchio, run_dir, timeout_sec * len(task.prompt_files or [task.prompt_file])).start()
    try:
        hb = hb_runner.run_task(app, task, prepared.hb_model_id, prepared.model_cfg, "live")
    except Exception:
        error = traceback.format_exc()
        sys.stderr.write(error)
    finally:
        srv.shutdown()
        srv.server_close()
        wall_sec = time.time() - t_start
        hardware = hardware_sampler.stop()
    # Anything under work_root that appeared during this run and is not inside this run's sandbox. Concurrent runs
    # also appear here, so this is filesystem evidence for the record, never a delete list on its own.
    created_outside = []
    if hb:
        sandbox = hb.sandbox
        for p in sorted(snapshot(app.work_root) - work_before):
            path = Path(p)
            if path != sandbox and sandbox not in path.parents:
                created_outside.append(p)

    def rel(path):
        return os.path.relpath(path, ROOT)

    trace = [json.loads(line) for line in tap_trace.open(encoding="utf-8") if line.strip()] if tap_trace.exists() else []
    # The tap's own lines carry "event" instead of a request: the fault schedule when it starts, the exposure and the
    # recovery totals when it closes. result.json takes them whole.
    events = {e["event"]: e for e in trace if e.get("event")}
    summary_line = events.get("recovery_summary")
    strategy = ({k: v for k, v in summary_line.items() if k not in ("event", "ts")} if summary_line
                else {"strategy": tap_args.recovery} if tap_args.recovery else None)
    usage = hb.usage_summary if hb else {}
    detailed_usage = bool(recovery_policy) or args.provider_rate_limit_policy == "retain"
    if detailed_usage:
        usage = task_recovery.usage_summary(trace)
    oracle = hb.oracle_result if hb else {}
    oracle_score = oracle.get("outcome_score")
    # A task hook that raised after a round failed the run: no round ran after it and the oracle still graded, but
    # the outcome is 0.
    score = 0.0 if hb and hook_errors else oracle_score
    proxy_dir = hb.sandbox / "usage-proxy" if hb else None
    strays = stray_writes(trace, hb.sandbox, args.shell) if hb else []
    # The tap uses urllib, which reads the macOS system proxy; on this machine every cloud request goes through a
    # local proxy, so first-token wait and wall clock include that hop. Record what was in force for the run card.
    proxies = urllib.request.getproxies()
    result = {
        "hardware": hardware,
        "run_id": run_id,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(t_start)),
        "wall_clock_min": round(wall_sec / 60, 2),
        "run": {"shell": args.shell, "endpoint": args.endpoint, "config_mode": args.config_mode,
                "state": args.state, "screen_seed": args.screen_seed, "result_seed": result_seed,
                "timeout_multiplier": "inf" if math.isinf(multiplier) else multiplier,
                "fault_timing": tap_args.fault_schedule, "strategy": strategy, "decoding": tap_args.decoding,
                "timers": timers},
        "task": {"id": task.task_id, "timeout_sec": timeout_sec, "prompt_rounds": len(task.prompt_files or [task.prompt_file])},
        "harness": {"name": args.shell, "version": prepared.versions.get("shell"), "runtime": prepared.versions.get("runtime"),
                    "config": rel(prepared.config_path)},
        "model": {"id": args.model, "provider": args.provider, "endpoint": args.endpoint,
                  "upstream": args.upstream if args.endpoint == "local" else base_path,
                  "context_window": args.context_window, "max_tokens": args.max_tokens, "reasoning": args.reasoning},
        "environment": {"system_proxy": proxies or None,
                        "grading_venv": rel(grading_bin.parent) if grading_bin.is_dir() else None,
                        "grading_site_packages": rel(grading_site) if grading_site else None,
                        "grading_packages": grading_packages(grading_site)},
        "benchmark": {"name": "harness-bench", "commit": _run_text(["git", "-C", str(hb_root), "rev-parse", "HEAD"]),
                      "elapsed_sec": hb.elapsed_sec if hb else None},
        "faults": {"rate": tap_args.fault_rate, "seed": tap_args.fault_seed, "types": tap_args.fault_types.split(","),
                   "latency_ms": tap_args.fault_latency_ms, "partial_fraction": tap_args.fault_partial_fraction,
                   "schedule": tap_args.fault_schedule, "windows": tap_args.fault_windows,
                   "window_s": tap_args.fault_window_s, "horizon_s": tap_args.fault_horizon_s,
                   "cluster_size": tap_args.fault_cluster_size, "cluster_gap_s": tap_args.fault_cluster_gap_s,
                   "anchor_request": tap_args.fault_anchor_request},
        "fault_schedule": events.get("fault_schedule"),
        "fault_exposure": events.get("fault_exposure"),
        # the faults the shell saw: each line's top-level fault describes the try the shell was handed
        "injected": [{"n": e["n"], "kind": e["fault"]["kind"], "status": e["status"]} for e in trace if e.get("fault")],
        "absorbed": absorbed_tries(trace),
        "provider_rate_limits": provider_rate_limits(trace),
        "stray_writes": strays,
        "created_outside_sandbox": [rel(p) for p in created_outside[:50]],
        "task_dir_access": task_dir_access(trace, hb_root / "tasks", tasks),
        "shell_sandbox": {"profile": rel(guard.profile_path), "deny": [rel(p) for p in guard.deny],
                          "open": [rel(run_dir)] + ([rel(hb.sandbox)] if hb else []),
                          "network": "loopback only", "deny_ports": guard.deny_ports} if guard else None,
        "hook_errors": hook_errors,
        "oracle": {"outcome_score": score, "passed": None if score is None else score >= 1.0, "oracle_score": oracle_score,
                   "checks": [{k: c.get(k) for k in ("id", "pass", "weight")} for c in oracle.get("checks", [])]},
        "usage": {k: usage.get(k) for k in ("available", "source", "request_count", "input_tokens", "output_tokens",
                                             "cache_read_tokens", "cache_write_tokens", "total_tokens")},
        "rounds": [dict(r, start=round(r["start"] - t_start, 3), end=round(r["end"] - t_start, 3)) for r in rounds],
        "steps": model_steps(trace, rounds, t_start, call_timers),
        "traces": {"tap": rel(tap_trace),
                   "harness_bench_proxy": rel(proxy_dir / "requests.jsonl") if hb else None,
                   "harness_bench_responses": rel(proxy_dir / "responses") if hb else None,
                   "harness_bench_result": rel(app.results_dir / prepared.hb_model_id / hb.api_model_slug / (task.task_id + ".json")) if hb else None,
                   "sandbox": rel(hb.sandbox) if hb else None},
        "error": error,
    }
    if recovery_policy:
        result["run"]["task_recovery"] = dict(recovery_policy, scope="development", session_state="native_resume", deadline_scope="round")
    result["run"][task_recovery.RATE_LIMIT_KEY] = rate_limit_policy
    if detailed_usage:
        result["usage"] = usage
    (run_dir / "result.json").write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n")

    shutil.rmtree(tmp_dir)
    removed = adapter.cleanup(hb.sandbox) if hb else []
    # Remove a stray only on two pieces of evidence at once: the model named the path in a tool argument, AND the
    # path appeared on disk during this run. That pair is this model's own creation; a concurrent run's file is not
    # in this run's tool arguments, and a read command that names a parent directory fails is_file(). Only files
    # are ever removed, never a directory, so no rmtree can walk into another run's sandbox.
    named = {s["path"] for s in strays}
    created_set = set(created_outside)
    stray_removed = []
    for p in sorted(named & created_set):
        path = Path(p)
        if path.is_file() and (p.startswith(str(app.work_root)) or p.startswith(str(run_dir))):
            path.unlink(missing_ok=True)
            stray_removed.append(rel(p))

    summary = {"run_id": run_id, "wall_clock_min": result["wall_clock_min"], "outcome_score": score,
               "state": args.state, "fault_timing": tap_args.fault_schedule, "strategy": tap_args.recovery,
               "decoding": tap_args.decoding, "result_seed": result_seed, "usage": result["usage"], "injected": [f["kind"] for f in result["injected"]],
               "absorbed": len(result["absorbed"]), "stray_writes": len(strays), "created_outside_sandbox": len(created_outside),
               "task_dir_access": len(result["task_dir_access"]), "shell_sandbox": args.shell_sandbox, "hook_errors": len(hook_errors),
               "stray_files_removed": stray_removed, "shell_state_removed": removed, "result": rel(run_dir / "result.json")}
    print(json.dumps(summary, indent=1))
    return 1 if error else 0


if __name__ == "__main__":
    sys.exit(main())
