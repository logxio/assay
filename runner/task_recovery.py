"""Optional development control: resume a failed Codex turn within its original round budget.

The controller sees only the CLI's terminal events and exit status. It never receives a task oracle,
model trace or fault schedule. The existing adapter owns launch configuration, workspace and logs.
"""
import contextlib
import dataclasses
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
import uuid

MODE = "codex-resume"
KEYS = ("task_recovery", "task_recovery_max_restarts", "task_recovery_wait_s")
RATE_LIMIT_KEY = "provider_rate_limit_policy"
RATE_LIMIT_POLICIES = ("retain", "replace")
CONTINUE_PROMPT = ("Continue the original task from the existing workspace and conversation. "
                   "The previous attempt ended after a model request error. "
                   "Inspect existing files before continuing and preserve completed work.")


def settings(values):
    """Effective parameters; absent/off is None and retains legacy run identities."""
    mode = values.get("task_recovery") or "off"
    if mode == "off":
        return None
    if mode != MODE:
        raise ValueError("unknown task recovery mode: %s" % mode)
    count = values.get("task_recovery_max_restarts")
    wait = values.get("task_recovery_wait_s")
    count = 1 if count is None else count
    wait = 2.0 if wait is None else float(wait)
    if isinstance(count, bool) or not math.isfinite(float(count)) or int(count) != float(count) or int(count) < 1:
        raise ValueError("task_recovery_max_restarts must be a positive integer")
    if not math.isfinite(wait) or wait < 0:
        raise ValueError("task_recovery_wait_s must be finite and nonnegative")
    return {"mode": mode, "max_restarts": int(count), "wait_s": wait}


def rate_limit_policy(state, recovery=False, requested=None):
    """Effective whole-task disposition; absent preserves the legacy state/recovery defaults."""
    default = "retain" if recovery or state == "natural" else "replace"
    policy = requested if requested is not None else default
    if policy not in RATE_LIMIT_POLICIES:
        raise ValueError("provider_rate_limit_policy must be retain or replace")
    if recovery and policy == "replace":
        raise ValueError("task recovery requires provider_rate_limit_policy=retain; whole-task replacement resets its budget")
    return policy


def terminal(result):
    """Fail closed on unknown CLI errors; tool errors and a successful exit never trigger a resume."""
    events = []
    for line in result.stdout.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(event, dict):
            events.append(event)
    session = next((e.get("thread_id") for e in events if e.get("type") == "thread.started"), None)
    try:
        session = str(uuid.UUID(session))
    except (ValueError, TypeError, AttributeError):
        session = None
    ended = [e for e in events if e.get("type") in ("turn.failed", "turn.completed")]
    last = ended[-1] if ended else {}
    error = last.get("error") or {}
    message = error.get("message", "") if isinstance(error, dict) else str(error)
    code = result.metadata.get("returncode")
    kind = None
    if result.metadata.get("timed_out") or result.metadata.get("killed_after_sec") is not None:
        reason = "deadline"
    elif code == 0 or result.ok:
        reason = "normal_exit"
    elif code is None or code != 1:
        reason = "other_exit"
    elif last.get("type") != "turn.failed":
        reason = "no_failed_turn"
    else:
        # These are the pinned CLI's request failures, not arbitrary stderr or tool output.
        text = message.lower()
        if re.search(r"(?:status(?: code)?[: ]+|http\s+)429\b", text):
            kind = "http_429"
        elif re.search(r"(?:status(?: code)?[: ]+|http\s+)5\d\d\b", text) or "we're currently experiencing high demand" in text:
            kind = "http_5xx"
        elif "stream disconnected before completion" in text or "stream closed before" in text:
            kind = "stream_disconnected"
        elif "idle timeout" in text or "request timed out" in text or "timeout while waiting for" in text:
            kind = "request_timeout"
        reason = "visible_request_error" if kind else "other_failed_turn"
    return {"eligible": kind is not None, "reason": reason, "kind": kind,
            "event": last.get("type"), "message": message or None, "session_id": session}


class _Process:
    def __init__(self, process, deadline, clock):
        self.process, self.deadline, self.clock = process, deadline, clock

    def __getattr__(self, name):
        return getattr(self.process, name)

    def wait(self, timeout=None):
        if timeout is not None:
            timeout = min(timeout, max(0.0, self.deadline - self.clock()))
        return self.process.wait(timeout=timeout)

    def kill(self):
        # Codex tool commands can start their own process groups. Stop the parent before discovering
        # descendants, then stop newly found descendants before one final scan, so they cannot keep
        # writing the workspace after grading. Only this Popen's descendant tree is eligible.
        try:
            os.kill(self.process.pid, signal.SIGSTOP)
        except ProcessLookupError:
            return
        descendants = set()
        try:
            for _ in range(3):
                snapshot = subprocess.run(["/bin/ps", "-axo", "pid=,ppid="], capture_output=True, text=True,
                                          check=True, timeout=1)
                pairs = [tuple(map(int, row.split())) for row in snapshot.stdout.splitlines() if row.strip()]
                found = {self.process.pid}
                while True:
                    children = {pid for pid, parent in pairs if parent in found}
                    if children <= found:
                        break
                    found.update(children)
                new = found - {self.process.pid} - descendants
                for pid in new:
                    try:
                        os.kill(pid, signal.SIGSTOP)
                    except ProcessLookupError:
                        pass
                descendants.update(new)
                if not new:
                    break
        finally:
            # Stopped children retain their identities until killed; kill them before their parent.
            for pid in descendants:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


class _Subprocess:
    def __init__(self, inner, deadline, clock):
        self.inner, self.deadline, self.clock = inner, deadline, clock

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def Popen(self, *args, **kwargs):
        kwargs["start_new_session"] = True
        return _Process(self.inner.Popen(*args, **kwargs), self.deadline, self.clock)


@contextlib.contextmanager
def _deadline_processes(adapter, deadline, clock):
    # Nest inside Guard.round: delegate to its already-sandboxed Popen, retaining the same profile.
    module = sys.modules[type(adapter).__module__]
    original = module.subprocess
    module.subprocess = _Subprocess(original, deadline, clock)
    try:
        yield
    finally:
        module.subprocess = original


class CodexRecovery:
    def __init__(self, policy, clock=time.monotonic, sleep=time.sleep):
        self.policy, self.clock, self.sleep = policy, clock, sleep

    def run(self, inner, ctx, started=None):
        started = self.clock() if started is None else started
        deadline = started + ctx.timeout_sec
        attempts = []
        session = None
        result = None
        stop = "restart_limit"
        for index in range(self.policy["max_restarts"] + 1):
            if deadline <= self.clock():
                stop = "deadline"
                break
            attempt_ctx = ctx
            if index:
                prompt_file = ctx.prompt_file.with_name("%s-recovery%d.txt" % (ctx.prompt_file.stem, index))
                prompt_file.write_text(CONTINUE_PROMPT, encoding="utf-8")
                config = dict(ctx.model_config)
                config["extra_args"] = [*(config.get("extra_args") or []), "resume", session]
                attempt_ctx = dataclasses.replace(ctx, prompt=CONTINUE_PROMPT, prompt_file=prompt_file, model_config=config)
            # Copying config, launch and all waits consume the same monotonic deadline.
            attempt_ctx = dataclasses.replace(attempt_ctx, timeout_sec=max(0.0, deadline - self.clock()))
            begin = self.clock()
            with _deadline_processes(inner, deadline, self.clock):
                result = inner.run(attempt_ctx)
            signal_info = terminal(result)
            attempts.append({"attempt": index, "start_s": begin - started, "end_s": self.clock() - started,
                             "timeout_sec": attempt_ctx.timeout_sec, "returncode": result.metadata.get("returncode"),
                             "timed_out": bool(result.metadata.get("timed_out")), "terminal": signal_info,
                             "resume_session_id": session if index else None, "command": result.command,
                             "stdout_log_file": result.metadata.get("stdout_log_file"),
                             "stderr_log_file": result.metadata.get("stderr_log_file")})
            if not signal_info["eligible"]:
                stop = signal_info["reason"]
                break
            if session is not None and signal_info["session_id"] != session:
                stop = "session_mismatch"
                break
            session = signal_info["session_id"]
            if session is None:
                stop = "session_id_missing"
                break
            if index == self.policy["max_restarts"]:
                break
            remaining = max(0.0, deadline - self.clock())
            wait = min(self.policy["wait_s"], remaining)
            attempts[-1]["wait_s"] = wait
            self.sleep(wait)
        if result is None:
            raise RuntimeError("task recovery started without a positive round budget")
        result.metadata["task_recovery"] = {"scope": "development", "session_state": "native_resume",
                                           "deadline_scope": "round", "budget_s": ctx.timeout_sec,
                                           "elapsed_s": self.clock() - started, "stop_reason": stop,
                                           "attempts": attempts}
        return result


def usage_summary(trace):
    """All upstream attempts, including tap-absorbed ones; missing usage is unknown, never zero cost.

    Input includes cached input (Responses convention). known_tokens are partial sums; totals are null
    unless every upstream attempt reports usage. Injected pre-upstream errors consume no model usage.
    """
    import tap_proxy
    known = dict.fromkeys(("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "total_tokens"), 0)
    reported = missing = requests = 0
    for entry in trace:
        if entry.get("method") != "POST" or not str(entry.get("path", "")).rstrip("/").endswith(("/responses", "/chat/completions")):
            continue
        requests += 1
        tries = (entry.get("recovery") or {}).get("tries")
        if not tries:
            body = entry.get("response")
            raw = body if isinstance(body, str) else json.dumps(body)
            tries = [{"fault": entry.get("fault"), "usage": tap_proxy.usage_of(raw.encode(), bool(entry.get("stream")))}]
        for attempt in tries:
            if (attempt.get("fault") or {}).get("kind") in ("rate_limit", "reset"):
                continue
            usage = attempt.get("usage") or {}
            inp = usage.get("input_tokens", usage.get("prompt_tokens"))
            out = usage.get("output_tokens", usage.get("completion_tokens"))
            if inp is None or out is None:
                missing += 1
                continue
            reported += 1
            known["input_tokens"] += inp
            known["output_tokens"] += out
            known["total_tokens"] += usage.get("total_tokens", inp + out)
            known["cache_read_tokens"] += (usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
            known["cache_write_tokens"] += usage.get("cache_creation_input_tokens", 0)
    complete = reported > 0 and missing == 0
    return {"available": complete, "source": "tap_all_attempts", "request_count": requests,
            **{k: v if complete else None for k, v in known.items()}, "known_tokens": known,
            "reported_attempts": reported, "unknown_attempts": missing, "cost_usd": None,
            "strict_cost_cap": False, "input_includes_cache_read": True}
