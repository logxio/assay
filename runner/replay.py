#!/usr/bin/env python3
"""replay: what a fault schedule and a tap recovery strategy do to a nominal run at the request level, without a model.

    python3.13 runner/replay.py --trace runs/<nominal run>/tap.jsonl --shell codex --recovery jittered \
        --fault-schedule clustered --fault-seed 7 --fault-windows 48 --fault-window-s 1.5 --fault-horizon-s 300 \
        --fault-cluster-size 16 --fault-cluster-gap-s 15 --fault-types rate_limit,reset,partial --fault-kinds segment \
        --out runs/<nominal run>/replay-codex-jittered-k16.json

Every POST of a nominal run's tap trace keeps its send time (seconds after the first POST) and its duration, and goes
through the tap's own schedule (tap_proxy.FaultSchedule) and recovery code (tap_proxy.recovery_wait) the way the tap
serves it: a rate-limit or reset window answers at once, a partial window fails the try after the upstream's duration,
a latency window adds its delay, and outside every window the nominal answer comes back. The shell's own request
timer runs from the send: when the tap's tries and recovery waits, an injected latency and the nominal first-byte wait
would keep the first byte from the shell past that timer (Codex CLI's 300 s stream idle, OpenClaw's 120 s provider
timeout on cloud; --request-timer-s overrides, 0 for none), the shell cuts the request at the timer and gets a timeout,
which its retry rules take like a cut stream; the tap's remaining tries are abandoned. An error the tap hands over
goes to the shell's documented retry rules (Codex, OpenClaw below), which either send the request through the tap again
after the shell's wait or end the turn, and an ended turn ends the run. The run counts as failed only when the nominal
run still had requests to send after the one the shell gave up on (survives, predicted_pass), since the work written
before a turn that ends on the run's last request stays in place; the pessimistic reading fails every run with an ended
turn (survives_pessimistic, predicted_pass_pessimistic). A request that finishes later than in the nominal run moves
every later request back by the same time, so later requests meet the schedule at their new times.
Under --fault-anchor-request k the schedule's clock starts as the tap starts it, when the replay's k-th POST arrives:
every POST it sends counts, a shell's resend included, and a retry of the tap's recovery layer does not. The first
window opens then, and the POSTs before it meet no fault, so they go out at their nominal times.
With the run's result.json beside the trace (or --result), a round whose added time pushes it past its deadline fails
the run too, and the prediction is combined with the nominal oracle. Shell waits take the middle of their jitter. Request
numbers count every request of the trace and every shell retry, as the tap numbers them, so the jittered strategy draws
the waits the tap would. Nothing here calls a model or opens a socket.

Output JSON: replay (inputs, the request timer and the schedule, anchor_request included under an anchor), requests
(one row per nominal POST the run reached, timeouts counted among its errors), run (one row) and exposure (the schedule's per-window record of the replayed tries, with
anchor_reached, anchor_n and anchor_ts under an anchor, as the tap writes it). A request's elapsed_s runs from its send
to the end of its last try; extra_s is how much later than in the nominal run it finished, null when the shell gave up
on it. rounds_over_deadline is null when result.json cannot place the requests in rounds.
"""
import argparse
import datetime
import json
import math
import os
import sys
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import tap_proxy  # noqa: E402

# What the tap's _try makes of an injected kind: the outcome the strategy judges, the error the shell gets, and whether
# the try costs the upstream's duration (partial forwards and reads the whole answer) or none (the tap answers itself).
INJECTED = {"rate_limit": ("status", "rate_limit", False), "reset": ("dropped", "reset", False),
            "partial": ("truncated", "partial", True)}


class Codex:
    """Codex CLI 0.154.0, A sampling request that fails with a transport error or a 5xx is
    retried at the HTTP layer 4 times, 0.2 s doubling (:105), and then re-sent by the turn layer 5 times, 0.2 s doubling
    (:106), 30 tries against a steady drop (:62, :89). A stream cut before response.completed is retried by the turn layer
    only (:110). An HTTP 429 fails the turn at once (:88, :108). The request timer is the 300 s stream idle deadline
    (model-provider-info/src/lib.rs:27, 373-377; codex-api/src/sse/responses.rs:584,
    603-607), which also runs before the first event; a request it cuts is retried like a cut stream."""

    REQUEST_TIMER_S = 300.0

    def __init__(self):
        self.http = self.turn = 0

    def new_round(self):
        pass

    def new_request(self):
        self.http = self.turn = 0

    def retry(self, kind, now, retry_after):
        if kind == "rate_limit":
            return None, "HTTP 429 fails the turn"
        if kind in ("reset", "server_error") and self.http < 4:
            self.http += 1
            return 0.2 * 2 ** (self.http - 1), None
        if self.turn < 5:
            self.turn += 1
            self.http = 0
            return 0.2 * 2 ** (self.turn - 1), None
        return None, "turn retries spent"


class OpenClaw:
    """OpenClaw 2026.9.4, dist embedded-agent-CE9KzQvy.mjs:3776-3779
    and 3878-3910 with helpers-C__iuzW9.mjs:299-311. Rate limits, overload, server errors and timeouts are retried from
    one counter per agent run, which Harness-Bench starts once per round; a cut stream counts as a timeout (:62). The
    budget is 9 retries for a rate limit and 8 for the rest; the wait is 1 s doubling up to 30 s times 0.5 to 1.5, at
    most 30 s, never under Retry-After; a failure other than a rate limit is not retried when that wait would end more
    than 90 s after the run's first retry. The request timer is the 120 s provider timeout the cloud configuration pins
    (builtin-openclaw-B-H-7lKk.mjs:14875-14878, 14980, 14991, 15008), which caps
    the first-event and stream-idle deadlines; a request it cuts is a timeout, retried like the other transient errors."""

    REQUEST_TIMER_S = 120.0

    def __init__(self):
        self.new_round()

    def new_round(self):
        self.count, self.rate_limit_seen, self.window_start = 0, False, None

    def new_request(self):
        pass

    def retry(self, kind, now, retry_after):
        rate_limit = kind == "rate_limit"
        self.rate_limit_seen = self.rate_limit_seen or rate_limit
        if self.count >= min(9 if rate_limit else 8, 9 if self.rate_limit_seen else math.inf):
            return None, "transient retries spent"
        if self.window_start is None:
            self.window_start = now
        delay = max(min(30.0, 2.0 ** self.count), math.ceil((retry_after or 0) * 1000) / 1000.0)
        if not rate_limit and delay > 90.0 - (now - self.window_start):
            return None, "90 s retry window elapsed"
        self.count += 1
        return delay, None


SHELLS = {"codex": Codex, "openclaw": OpenClaw}


class Rounds:
    """The nominal run's rounds from its result.json: the round of a request and the rounds a delay pushes past their
    deadline. A request's round is its step row's, else the last round started by its send time, counted from the run's
    start: the trace time of a step row less its t_s, or started_at (whole seconds) when result.json has no step rows."""

    def __init__(self, result, posts):
        self.rounds = result.get("rounds") or []
        self.steps = {s["n"]: s for s in result.get("steps") or [] if s.get("n") is not None}
        ts = {e["n"]: e["ts"] for e in posts}
        anchor = next((n for n, s in self.steps.items() if n in ts and s.get("t_s") is not None), None)
        self.anchor, self.t_start = ("steps", ts[anchor] - self.steps[anchor]["t_s"]) if anchor is not None else (None, None)
        if anchor is None and result.get("started_at"):
            try:
                self.t_start = datetime.datetime.strptime(result["started_at"], "%Y-%m-%dT%H:%M:%S%z").timestamp()
                self.anchor = "started_at"
            except ValueError:
                pass

    def round_of(self, e):
        step = self.steps.get(e["n"])
        if step and step.get("round") is not None:
            return step["round"]
        if self.t_start is None:
            return None
        started = [r["round"] for r in self.rounds if r["start"] <= e["ts"] - self.t_start]
        return started[-1] if started else None

    def over_deadline(self, extra_by_round):
        """Rounds whose nominal length plus the time replay added passes their deadline, None when the requests could
        not be placed in rounds."""
        if self.anchor is None:
            return None
        return [r["round"] for r in self.rounds
                if r.get("timeout_sec") and r["end"] - r["start"] + extra_by_round.get(r["round"], 0.0) > r["timeout_sec"]]


def through_tap(schedule, strategy, seed, n, t, duration, first_byte=None, timer=None):
    """One request through the tap at time t, as Tap._serve serves it: (error the shell gets or None, end time, tries,
    absorbed), absorbed the tries the tap retried instead of handing over. first_byte is the nominal wait from the send
    to the first byte (the whole duration when unknown); timer the shell's request timer in seconds from the send, None
    for none: when the shell's timer runs out during a recovery wait, or before the first byte of a try would reach it,
    the shell cuts the request there and gets a timeout, and the tap's try in flight or still to come is abandoned."""
    send, tries = t, 0
    first_byte = duration if first_byte is None else min(first_byte, duration)
    cut = send + timer if timer else None
    while True:
        if cut is not None and t >= cut:
            return "timeout", cut, tries, tries
        fault = schedule.decide(n, t)
        kind = fault["kind"] if fault else None
        if kind in INJECTED:
            outcome, error, forwards = INJECTED[kind]
            end = t + (duration if forwards else 0.0)
            first = t + first_byte if forwards else None
        else:
            outcome, error = "complete", None
            delay = fault["latency_ms"] / 1000.0 if kind == "latency" else 0.0
            end, first = t + delay + duration, t + delay + first_byte
        tries += 1
        if cut is not None and first is not None and first > cut:
            return "timeout", cut, tries, tries - 1
        if outcome not in tap_proxy.RETRYABLE:
            return None, end, tries, tries - 1
        if outcome not in tap_proxy.RETRIED_BEFORE_ANSWER:
            # the tap hands a cut answer over as it is, since the harness already has its first chunks
            return error, end, tries, tries - 1
        retry_after = tap_proxy.INJECTED_RETRY_AFTER_S if kind == "rate_limit" else None
        wait = tap_proxy.recovery_wait(strategy, seed, n, tries - 1, retry_after)
        if wait is None:
            return error, end, tries, tries - 1
        t = end + wait


def replay(entries, schedule, strategy, seed, shell_name, rounds, timer=None):
    """entries: the nominal trace's request lines in time order. A POST is replayed; any other request only takes its
    request number. timer is the shell's request timer in seconds, None for none."""
    shell = SHELLS[shell_name]()
    first = next(e["ts"] for e in entries if e.get("method") == "POST")
    shift, counter, current_round, fatal, now = 0.0, 0, None, None, first
    rows, extra_by_round = [], {}
    for e in entries:
        if e.get("method") != "POST":
            counter += 1
            continue
        rnd = rounds.round_of(e) if rounds else None
        if rnd != current_round:
            shell.new_round()
            current_round = rnd
        shell.new_request()
        nominal_send = e["ts"] - first
        send = nominal_send + shift
        duration = e["ms"] / 1000.0
        first_byte = e["first_byte_ms"] / 1000.0 if e.get("first_byte_ms") is not None else None
        t, errors, tries, absorbed, retries, reason = first + send, [], 0, 0, 0, None
        while True:
            counter += 1
            schedule.arrive(counter, t)
            error, now, used, held = through_tap(schedule, strategy, seed, counter, t, duration, first_byte, timer)
            tries += used
            absorbed += held
            if error is None:
                break
            errors.append(error)
            retry_after = tap_proxy.INJECTED_RETRY_AFTER_S if error == "rate_limit" else None
            wait, reason = shell.retry(error, now - first, retry_after)
            if wait is None:
                fatal = {"n": e["n"], "kind": error, "reason": reason, "at_s": round(now - first, 3)}
                break
            retries += 1
            t = now + wait
        elapsed = (now - first) - send
        rows.append({"n": e["n"], "round": rnd, "path": e.get("path"), "nominal_status": e.get("status"),
                     "nominal_send_s": round(nominal_send, 3), "send_s": round(send, 3), "nominal_ms": e["ms"],
                     "passed": fatal is None, "tap_tries": tries, "absorbed": absorbed,
                     "errors_to_shell": len(errors), "error_kinds": errors, "timeouts": errors.count("timeout"),
                     "shell_retries": retries,
                     "elapsed_s": max(0.0, round(elapsed, 3)),
                     "extra_s": None if fatal else max(0.0, round(elapsed - duration, 3)),
                     "fatal": reason if fatal else None})
        if fatal:
            break
        shift += elapsed - duration
        if rnd is not None:
            extra_by_round[rnd] = extra_by_round.get(rnd, 0.0) + elapsed - duration
    return rows, fatal, extra_by_round, now


def main(argv=None):
    ap = argparse.ArgumentParser(prog="replay")
    ap.add_argument("--trace", required=True, help="tap.jsonl of a nominal run")
    ap.add_argument("--result", default=None, help="that run's result.json; default the one beside the trace, if any")
    ap.add_argument("--shell", required=True, choices=sorted(SHELLS), help="whose retry rules take a delivered error")
    ap.add_argument("--out", required=True, help="JSON file to write")
    ap.add_argument("--request-timer-s", type=float, default=None,
                    help="the shell's request timer in seconds from the send, after which it cuts a request whose first "
                         "byte has not arrived; default the shell's own (Codex 300, OpenClaw 120), 0 for none")
    tap_proxy.add_fault_arguments(ap)
    args = ap.parse_args(argv)
    timer = SHELLS[args.shell].REQUEST_TIMER_S if args.request_timer_s is None else args.request_timer_s
    timer = timer if timer and timer > 0 else None
    schedule = tap_proxy.faults_from_args(ap, args)
    if not isinstance(schedule, tap_proxy.FaultSchedule):
        ap.error("replay needs a --fault-schedule")
    if not args.recovery:
        ap.error("replay needs a --recovery strategy, passthrough for none")
    lines = [json.loads(line) for line in open(args.trace, encoding="utf-8") if line.strip()]
    entries = sorted((e for e in lines if not e.get("event") and "ts" in e and (e.get("method") != "POST" or "ms" in e)),
                     key=lambda e: e["ts"])
    posts = [e for e in entries if e.get("method") == "POST"]
    if not posts:
        ap.error("no POST in %s" % args.trace)
    if any(e.get("event") == "fault_schedule" for e in lines) or any(e.get("fault") for e in posts):
        ap.error("%s carries injected faults; replay starts from a nominal run" % args.trace)
    result_path = args.result or os.path.join(os.path.dirname(os.path.abspath(args.trace)), "result.json")
    if args.result and not os.path.isfile(args.result):
        ap.error("no result.json at %s" % args.result)
    result = json.load(open(result_path, encoding="utf-8")) if os.path.isfile(result_path) else None
    rounds = Rounds(result, posts) if result else None

    rows, fatal, extra_by_round, end = replay(entries, schedule, args.recovery, args.fault_seed, args.shell, rounds, timer)
    over = rounds.over_deadline(extra_by_round) if rounds else None
    unsent = len(posts) - len(rows)
    survives = (fatal is None or unsent == 0) and not over
    survives_pessimistic = fatal is None and not over
    nominal_passed = (result.get("oracle") or {}).get("passed") if result else None
    run = {"shell": args.shell, "strategy": args.recovery, "requests_nominal": len(posts), "requests_reached": len(rows),
           "requests_unsent": unsent, "errors_to_shell": sum(r["errors_to_shell"] for r in rows),
           "error_kinds": dict(Counter(kind for r in rows for kind in r["error_kinds"])),
           "timeouts": sum(r["timeouts"] for r in rows),
           "absorbed": sum(r["absorbed"] for r in rows), "shell_retries": sum(r["shell_retries"] for r in rows),
           "extra_s": round(sum((r["extra_s"] for r in rows if r["extra_s"] is not None), 0.0), 3), "fatal": fatal,
           "rounds_over_deadline": over, "survives": survives, "survives_pessimistic": survives_pessimistic,
           "nominal_passed": nominal_passed,
           "predicted_pass": None if nominal_passed is None else bool(nominal_passed and survives),
           "predicted_pass_pessimistic": None if nominal_passed is None else bool(nominal_passed and survives_pessimistic)}
    out = {"replay": {"trace": args.trace, "result": result_path if result else None, "shell": args.shell,
                      "strategy": args.recovery, "seed": args.fault_seed, "request_timer_s": timer,
                      "round_anchor": rounds.anchor if rounds else None, "schedule": schedule.record},
           "requests": rows, "run": run, "exposure": schedule.exposure(end)}
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(json.dumps(out, indent=1, ensure_ascii=False) + "\n")
    print(json.dumps(run, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
