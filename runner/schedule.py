#!/usr/bin/env python3
"""schedule: run a matrix of run_hb.py jobs, using a JSON plan.

    python3.13 runner/schedule.py plan.json --dry-run
    python3.13 runner/schedule.py plan.json

Each base config is (shell x endpoint x config_mode x model x task). A config is screened once by a nominal run
at the plan's screen_seed; only if that run passes the oracle are its result jobs scheduled, one per (state entry,
result_seed). A plan whose result_seeds include the screen_seed is refused, because the screen has to be a run of its
own. A plan whose screen_seed is null has no screen: every state entry runs at every result seed unconditionally, for
a batch whose runs are themselves the screen (the validation round's screening batch, one-page argument section 9),
and its runs carry screen seed 0, a seed no result run uses, so the analysis reads none of them as a screen.
The result jobs of every state run interleaved in one window in random order, because a comparison backfilled
at a different time is not accepted.

A state entry names the state and may carry the settings run_hb passes on: the tap's fault_rate, fault_seed,
fault_types, fault_latency_ms, fault_partial_fraction, the wall-clock schedule (fault_schedule, fault_windows,
fault_window_s, fault_horizon_s, fault_cluster_size, fault_cluster_gap_s, and fault_anchor_request, the model request
whose arrival starts its clock), recovery strategy (recovery) and decoding mode (decoding: greedy rewrites every model
request's sampling fields, default leaves them), and the timeout_multiplier of the shell's model-request timers, e.g.
    {"state": "injected", "fault_schedule": "clustered", "fault_windows": 6, "fault_window_s": 2, "fault_horizon_s": 900,
     "fault_cluster_size": 3, "fault_cluster_gap_s": 120, "recovery": "backoff"}
    {"state": "injected", "fault_rate": 0.2, "fault_types": "reset"}
    {"state": "injected", "fault_rate": 0.2, "timeout_multiplier": 0.5}
The plan's fault_seed applies to every state entry without its own, and so does the plan's decoding.

The runner (run_hb.py) is invoked as a subprocess so its result.json is the single source of a run's outcome and
this file never duplicates its logic. A run is identified by (shell, endpoint, config_mode, model, task, state, tap,
timeout_multiplier, result_seed): tap is the whole tap setting the run applies, every TAP_KEYS key with run_hb's and
the tap's defaults filled in and each setting the tap ignores for that run left null, serialized as sorted JSON
(tap_key); timeout_multiplier is 1 when absent and inf for no limit. A plan entry and a result.json go through the
same tap_key, so an old result reads back with the defaults a plan gets today. Two state entries may not share a slot,
(state, tap, timeout_multiplier) with the fault seed left null: another fault seed draws another realization of the
same arm, and a result.json cannot tell a plan's fixed seed from one that follows the result seed. A run whose
result.json exists with no error and no real rate limit is done and is not repeated, so an interrupted matrix resumes
by rerunning schedule. A shell on a cloud endpoint is started with the model's provider and this scheduler's local
config, which run_hb needs to find the provider's base URL and key.

Concurrency comes from the local config (default runner/matrix-local.json, git-ignored): a per-provider cap the
scheduler fills to 70 percent, and local models run one at a time because a second local run changes the machine
state the first is being measured under. --dry-run prints the plan, the run counts and, from the price table,
the dollar estimate, and runs nothing.

A run whose result.json lists real upstream rate limits (provider_rate_limits) is invalid in every state but natural,
neither passed nor failed: on one account our own concurrent calls cause them (Zhipu 1302 in S0, where Hermes's side
calls overlapped its main call), so they say nothing about the shell or the state. The scheduler moves such a run to
runs/_archive/rate-limited/, which neither it nor the analysis reads, waits RATE_LIMIT_RETRY_WAIT_S and runs the same
key once more. A key whose rerun meets a rate limit again stays to do, and so does a key whose run from an earlier
schedule run did; that run is moved to the archive before its key runs.

Optional development state entries can set task_recovery="codex-resume", task_recovery_max_restarts (default 1),
and task_recovery_wait_s (default 2). These require a Codex-only plan and add the effective policy to the serialized
tap key; absent/off keeps legacy keys unchanged. They keep real rate-limit outcomes, since run_hb owns all retries
inside one round budget. No outer rerun refreshes that budget. Cloud cost has no upper bound for this control.

provider_rate_limit_policy can be retain or replace at the plan level (including screens), overridden per state.
It is passed to run_hb and its effective value is saved in run.provider_rate_limit_policy. An absent setting retains
the legacy defaults above; an explicit setting equal to that default does not create a new key. A different effective
policy adds the same field to tap_key. Task recovery refuses replace. Dry runs show each state's effective policy and
identify plans with different dispositions; a comparison can use plan-level retain for both arms.
"""
import argparse
import concurrent.futures
import json
import math
import os
import random
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
RUN_HB = HERE / "run_hb.py"
PY = sys.executable
sys.path.insert(0, str(HERE))
import run_hb  # noqa: E402
import tap_proxy  # noqa: E402
import task_recovery  # noqa: E402

# The keys of a state entry that run_hb passes to the tap (its fault flags and --recovery), each as --<key with dashes>,
# and the ones run_hb keeps. tap_key normalizes every tap key and stops on one it has no rule for, so a flag run_hb
# gains cannot drop out of the run key.
TAP_KEYS = run_hb.FAULT_ARGS + ("recovery", "decoding")
RUNNER_KEYS = ("timeout_multiplier", task_recovery.RATE_LIMIT_KEY) + task_recovery.KEYS
SETTING_KEYS = TAP_KEYS + RUNNER_KEYS
# A rate-limited run (see the docstring) moves here, under the runs directory, and its key runs once more after the wait.
RATE_LIMITED_ARCHIVE = Path("_archive") / "rate-limited"
RATE_LIMIT_RETRY_WAIT_S = 10
# the screen seed the runs of an unscreened plan record: no result seed is 0, so none of them reads as a screen
UNSCREENED_SEED = 0


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def tap_key(state, applied):
    """Sorted JSON of the tap settings that shape a run, from the values applied: TAP_KEYS, fault_types as a list or a
    comma string and kept in its order, since the seed picks a fault's kind by its position in the list, recovery the
    strategy name, decoding the mode, default when absent. A setting the tap ignores for this run is null: every fault
    setting when the state injects nothing,
    fault_latency_ms without latency among the kinds, fault_partial_fraction without partial, the schedule settings,
    the anchor request among them, without a schedule, cluster size and gap unless the schedule is clustered.
    fault_seed None leaves the seed out, as a slot does. Plans (plan_tap_settings) and result.json
    (result_tap_settings) both come through here, so the same settings give the same key."""
    injected = state == "injected"
    kinds = None
    if injected:
        types = applied.get("fault_types") or tap_proxy.FAULT_TYPES
        kinds = [t.strip() for t in (types.split(",") if isinstance(types, str) else types) if t and t.strip()]
    schedule = applied.get("fault_schedule") if injected else None

    def value(name, kind, applies):
        raw = applied.get(name)
        return kind(raw) if applies and raw is not None else None

    settings = {
        "fault_rate": value("fault_rate", float, injected), "fault_seed": value("fault_seed", int, injected),
        "fault_types": kinds,
        "fault_latency_ms": value("fault_latency_ms", int, injected and "latency" in kinds),
        "fault_partial_fraction": value("fault_partial_fraction", float, injected and "partial" in kinds),
        "fault_schedule": schedule,
        "fault_windows": value("fault_windows", int, bool(schedule)),
        "fault_window_s": value("fault_window_s", float, bool(schedule)),
        "fault_horizon_s": value("fault_horizon_s", float, bool(schedule)),
        "fault_cluster_size": value("fault_cluster_size", int, schedule == "clustered"),
        "fault_cluster_gap_s": value("fault_cluster_gap_s", float, schedule == "clustered"),
        "fault_anchor_request": value("fault_anchor_request", int, bool(schedule)),
        "recovery": applied.get("recovery"),
        "decoding": applied.get("decoding") or "default",
    }
    if set(settings) != set(TAP_KEYS):
        raise SystemExit("schedule.tap_key has no default and ignore rule for %s"
                         % ", ".join(sorted(set(TAP_KEYS) - set(settings))))
    # Keep the serialized key byte-identical for every legacy/off run. The enabled control is
    # embedded here so consumers of this shared slot function cannot merge it into a tap-only arm.
    try:
        policy = task_recovery.settings(applied)
        limits = task_recovery.rate_limit_policy(state, bool(policy), applied.get(task_recovery.RATE_LIMIT_KEY))
    except ValueError as exc:
        raise SystemExit(str(exc))
    if policy:
        settings["task_recovery"] = policy
    # A default is implicit in legacy keys. Only a different effective disposition adds a dimension.
    if limits != task_recovery.rate_limit_policy(state, bool(policy)):
        settings[task_recovery.RATE_LIMIT_KEY] = limits
    return json.dumps(settings, sort_keys=True, separators=(",", ":"))


def plan_tap_settings(settings, plan, state, result_seed):
    """The tap settings run_hb gives a planned run: the entry's own, the plan's fault_seed, then run_hb's and the tap's
    defaults (rate 0.2 for an injected run without a schedule and 0 otherwise, the result seed as fault seed, and the
    tap's latency and partial fraction; the kinds default inside tap_key). result_seed None keeps a seed that follows
    the result seed null, for comparing state entries."""
    applied = {k: settings.get(k) for k in TAP_KEYS + task_recovery.KEYS + (task_recovery.RATE_LIMIT_KEY,)}
    if applied[task_recovery.RATE_LIMIT_KEY] is None:
        applied[task_recovery.RATE_LIMIT_KEY] = plan.get(task_recovery.RATE_LIMIT_KEY)
    if applied["fault_seed"] is None:
        applied["fault_seed"] = plan.get("fault_seed") if plan.get("fault_seed") is not None else result_seed
    if applied["decoding"] is None:
        applied["decoding"] = plan.get("decoding")
    if applied["fault_rate"] is None:
        applied["fault_rate"] = run_hb.DEFAULT_INJECTED_RATE if state == "injected" and not applied["fault_schedule"] else 0.0
    defaults = tap_proxy.Faults()
    if applied["fault_latency_ms"] is None:
        applied["fault_latency_ms"] = defaults.latency_ms
    if applied["fault_partial_fraction"] is None:
        applied["fault_partial_fraction"] = defaults.partial_fraction
    return applied


def result_tap_settings(result):
    """The tap settings a finished run applied: result.json faults (<key without fault_>), run.strategy.strategy and
    run.decoding (a result from before the flag has none, which reads as default)."""
    faults = result.get("faults") or {}
    run = result.get("run") or {}
    strategy = run.get("strategy")
    applied = {k: faults.get(k[len("fault_"):]) for k in TAP_KEYS if k.startswith("fault_")}
    applied["recovery"] = strategy.get("strategy") if isinstance(strategy, dict) else strategy
    applied["decoding"] = run.get("decoding")
    applied[task_recovery.RATE_LIMIT_KEY] = run.get(task_recovery.RATE_LIMIT_KEY)
    policy = run.get("task_recovery") or {}
    if policy:
        applied.update(task_recovery=policy["mode"], task_recovery_max_restarts=policy["max_restarts"],
                       task_recovery_wait_s=policy["wait_s"])
    return applied


def slot_multiplier(value):
    """The timeout multiplier of a run's slot, as analysis/load.py reads run.timeout_multiplier: inf for inf,
    infinity or unlimited, 1 when absent."""
    if value is None:
        return 1.0
    text = str(value).lower()
    return math.inf if text in ("inf", "infinity", "unlimited") else float(value)


def last_json_object(text):
    """The last JSON object in text that begins a line, or None. run_hb prints its summary last, but a Harness-Bench
    adapter can print to the same stdout before it (the codex adapter prints its log paths)."""
    decoder = json.JSONDecoder()
    found = None
    for start in re.finditer(r"(?m)^\{", text or ""):
        try:
            obj, _ = decoder.raw_decode(text, start.start())
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            found = obj
    return found


def run_key(shell, endpoint, config_mode, model, task, state, tap, timeout_multiplier, result_seed):
    return (shell, endpoint, config_mode, model, task, state, tap, timeout_multiplier, int(result_seed))


def rate_limited(result):
    """Whether the effective policy replaces this result after a real upstream rate limit."""
    run = result.get("run") or {}
    policy = task_recovery.rate_limit_policy(run.get("state"), bool(run.get("task_recovery")), run.get(task_recovery.RATE_LIMIT_KEY))
    return bool(result.get("provider_rate_limits")) and policy == "replace"


def result_run_key(result):
    run = result["run"]
    return run_key(run.get("shell"), run.get("endpoint"), run.get("config_mode"), (result.get("model") or {}).get("id"),
                   (result.get("task") or {}).get("id"), run.get("state"),
                   tap_key(run.get("state"), result_tap_settings(result)), slot_multiplier(run.get("timeout_multiplier")),
                   run.get("result_seed"))


def completed_runs(runs_dir, invalid=None):
    """Map run_key -> oracle passed (bool or None) for every finished run under runs_dir. An errored run is not done,
    nor is a rate-limited one, whose directory goes into invalid[key] when a dict is given."""
    done = {}
    for result in Path(runs_dir).glob("*/result.json"):
        try:
            r = load_json(result)
        except (json.JSONDecodeError, OSError):
            continue
        if r.get("error") or not r.get("run"):
            continue
        key = result_run_key(r)
        if rate_limited(r):
            if invalid is not None:
                invalid.setdefault(key, []).append(result.parent)
            continue
        done[key] = (r.get("oracle") or {}).get("passed")
    return done


def archive_rate_limited(run_dir):
    """Move a rate-limited run to <runs>/_archive/rate-limited/, out of what the scheduler and the analysis read."""
    target = run_dir.parent / RATE_LIMITED_ARCHIVE / run_dir.name
    target.parent.mkdir(parents=True, exist_ok=True)
    run_dir.rename(target)
    return target


def base_configs(plan):
    for shell in plan["shells"]:
        for model in plan["models"]:
            for task in plan["tasks"]:
                yield shell, model, task


def entry_slot(entry, plan):
    """(state, tap, timeout_multiplier) of a state entry with the fault seed left null, as analysis slots group runs."""
    state = entry["state"]
    applied = dict(plan_tap_settings(entry, plan, state, None), fault_seed=None)
    return state, tap_key(state, applied), slot_multiplier(entry.get("timeout_multiplier"))


def result_states(plan):
    """(state entry, its settings) of each state entry, checked: only known keys, and no two entries in one slot."""
    slots = set()
    for entry in plan["states"]:
        unknown = sorted(set(entry) - {"state"} - set(SETTING_KEYS))
        if unknown:
            raise SystemExit("plan %s: state entry %s has unknown keys %s; settings are %s"
                             % (plan.get("name", "?"), entry, unknown, ", ".join(SETTING_KEYS)))
        slot = entry_slot(entry, plan)
        if slot in slots:
            raise SystemExit("plan %s: two state entries share the slot state=%s tap=%s timeout_multiplier=%s, so their "
                             "runs would have one key" % ((plan.get("name", "?"),) + slot))
        slots.add(slot)
        settings = {k: entry[k] for k in SETTING_KEYS if k in entry}
        if settings.get(task_recovery.RATE_LIMIT_KEY) is None and plan.get(task_recovery.RATE_LIMIT_KEY) is not None:
            settings[task_recovery.RATE_LIMIT_KEY] = plan[task_recovery.RATE_LIMIT_KEY]
        yield entry, settings


def build_jobs(plan, done):
    """Return (screens, results). screens run first; results are gated on their screen passing. Both are lists of
    job dicts already filtered against done. A result job carries its screen key so the executor can gate it."""
    screen_seed = plan["screen_seed"]
    unscreened = screen_seed is None
    # A result run at the screen seed repeats the screen's draw, so a pass could be the screen passing again; the
    # analysis marks such a config as a design violation and drops it (analysis/load.py).
    if not unscreened and int(screen_seed) in {int(seed) for seed in plan["result_seeds"]}:
        raise SystemExit("plan %s: screen_seed %s is also in result_seeds; the screen has to be a run of its own, "
                         "so pick result seeds that differ from it" % (plan.get("name", "?"), screen_seed))
    if unscreened and not plan["result_seeds"]:
        raise SystemExit("plan %s: screen_seed null runs the state entries at the result seeds, and there are none"
                         % plan.get("name", "?"))
    if any(s["endpoint"] == "cloud" for s in plan["shells"]):
        missing = [m["id"] for m in plan["models"] if not m.get("provider")]
        if missing:
            raise SystemExit("plan %s: a cloud shell starts run_hb with --provider, and models %s have no provider"
                             % (plan.get("name", "?"), missing))
    states = list(result_states(plan))
    for shell in plan["shells"]:
        if any(str(arg).split("=", 1)[0] in {"--" + k.replace("_", "-") for k in task_recovery.KEYS + (task_recovery.RATE_LIMIT_KEY,)}
               for arg in shell.get("args") or []):
            raise SystemExit("recovery and rate-limit parameters belong in plan/state entries, not shell args")
        if shell["shell"] != "codex" and any(task_recovery.settings(s) for _, s in states):
            raise SystemExit("task recovery state entries require a Codex-only plan")
    screens, results = [], []
    # the screen is a nominal run with the plan's decoding and nothing else set
    screen_settings = {"decoding": plan["decoding"]} if plan.get("decoding") else {}
    if plan.get(task_recovery.RATE_LIMIT_KEY) is not None:
        screen_settings[task_recovery.RATE_LIMIT_KEY] = plan[task_recovery.RATE_LIMIT_KEY]
    for shell, model, task in base_configs(plan):
        s = shell["shell"]
        ep, cm = shell["endpoint"], shell["config_mode"]
        skey = None
        if not unscreened:
            skey = run_key(s, ep, cm, model["id"], task, "nominal", tap_key("nominal", screen_settings), 1.0, screen_seed)
            screen = {"shell": shell, "model": model, "task": task, "state": "nominal", "settings": screen_settings,
                      "result_seed": screen_seed, "screen_seed": screen_seed, "key": skey}
            if skey not in done:
                screens.append(screen)
        for entry, settings in states:
            state, multiplier = entry["state"], slot_multiplier(entry.get("timeout_multiplier"))
            for seed in plan["result_seeds"]:
                tap = tap_key(state, plan_tap_settings(settings, plan, state, seed))
                rkey = run_key(s, ep, cm, model["id"], task, state, tap, multiplier, seed)
                if rkey in done:
                    continue
                results.append({"shell": shell, "model": model, "task": task, "state": state, "settings": settings,
                                "result_seed": seed, "screen_seed": UNSCREENED_SEED if unscreened else screen_seed,
                                "key": rkey, "screen_key": skey})
    return screens, results


def command(job, plan, local_config=None):
    shell, model = job["shell"], job["model"]
    cmd = [PY, str(RUN_HB), "--shell", shell["shell"], "--task", job["task"], "--model", model["id"],
           "--upstream", model["upstream"], "--context-window", str(model["context_window"]),
           "--endpoint", shell["endpoint"], "--config-mode", shell["config_mode"],
           "--state", job["state"], "--screen-seed", str(job["screen_seed"]), "--result-seed", str(job["result_seed"])]
    if shell["endpoint"] == "cloud":
        # run_hb starts a cloud run's tap from the provider's entry (base URL, Keychain item) and exits without one
        cmd += ["--provider", model["provider"]]
        if local_config is not None:
            cmd += ["--local-config", str(local_config)]
    if model.get("reasoning"):
        cmd.append("--reasoning")
    if model.get("max_tokens"):
        cmd += ["--max-tokens", str(model["max_tokens"])]
    settings = dict(job["settings"])
    if "fault_seed" not in settings and plan.get("fault_seed") is not None:
        settings["fault_seed"] = plan["fault_seed"]
    if settings.get("decoding") is None and plan.get("decoding"):
        settings["decoding"] = plan["decoding"]
    if settings.get(task_recovery.RATE_LIMIT_KEY) is None and plan.get(task_recovery.RATE_LIMIT_KEY) is not None:
        settings[task_recovery.RATE_LIMIT_KEY] = plan[task_recovery.RATE_LIMIT_KEY]
    for key in SETTING_KEYS:
        if settings.get(key) is not None:
            cmd += ["--" + key.replace("_", "-"), str(settings[key])]
    cmd += list(shell.get("args") or [])
    return cmd


def provider_of(model):
    return model.get("provider", "unknown")


def cost_estimate(job, local):
    """Dollars one run is estimated to cost: the model's tokens per run (est_input_tokens uncached,
    est_cache_read_tokens, est_output_tokens) at its provider's prices per million tokens, a cache read at the input
    price when the provider lists none, converted with usd_per_<currency>_approx when the prices are in another currency;
    None without prices, an estimate or that rate. A local model costs nothing."""
    model = job["model"]
    if model.get("local"):
        return 0.0
    if task_recovery.settings(job.get("settings") or {}):
        return None  # a nominal token estimate cannot bound the resumed conversation's cost
    prices = (local.get("prices_per_mtok") or {}).get(provider_of(model)) or {}
    est = (local.get("models") or {}).get(model["id"], {})
    currency = prices.get("currency", "USD")
    rate = 1.0 if currency == "USD" else prices.get("usd_per_%s_approx" % currency.lower())
    if not prices or not est or rate is None:
        return None
    native = (prices.get("input", 0) * est.get("est_input_tokens", 0)
              + prices.get("cache_read", prices.get("input", 0)) * est.get("est_cache_read_tokens", 0)
              + prices.get("output", 0) * est.get("est_output_tokens", 0))
    return round(native / 1e6 * rate, 4)


def state_label(entry, plan):
    state, tap, multiplier = entry_slot(entry, plan)
    tap = json.loads(tap)
    extra = [v for v in (tap["fault_schedule"], tap["recovery"]) if v]
    if tap["fault_types"] and tap["fault_types"] != list(tap_proxy.FAULT_TYPES):
        extra.append("kinds " + "+".join(tap["fault_types"]))
    if tap["fault_cluster_size"] is not None:
        extra.append("K=%d" % tap["fault_cluster_size"])
    if tap["fault_anchor_request"] is not None:
        extra.append("anchor=%d" % tap["fault_anchor_request"])
    if tap["decoding"] != "default":
        extra.append(tap["decoding"])
    if tap.get("task_recovery"):
        policy = tap["task_recovery"]
        extra.append("dev %s restarts=%d wait=%gs" % (policy["mode"], policy["max_restarts"], policy["wait_s"]))
    applied = plan_tap_settings(entry, plan, state, None)
    extra.append("real-limit=" + task_recovery.rate_limit_policy(state, bool(tap.get("task_recovery")), applied.get(task_recovery.RATE_LIMIT_KEY)))
    if multiplier != 1.0:
        extra.append("timeout x%g" % multiplier)
    return state + ("(%s)" % "/".join(extra) if extra else "")


def print_plan(plan, screens, results, local):
    print("plan %s" % plan.get("name", "?"))
    print("  shells:", ", ".join("%s/%s/%s" % (s["shell"], s["endpoint"], s["config_mode"]) for s in plan["shells"]))
    print("  models:", ", ".join(m["id"] for m in plan["models"]))
    print("  tasks: %d  states: %s  screen_seed: %s  result_seeds: %s"
          % (len(plan["tasks"]), ",".join(state_label(s, plan) for s in plan["states"]), plan["screen_seed"], plan["result_seeds"]))
    print("  screen runs to do: %d" % len(screens))
    print("  result runs to do if every screen passes: %d (gated on the screen; fewer will actually run)" % len(results))
    dispositions = {task_recovery.rate_limit_policy(entry["state"], bool(task_recovery.settings(entry)),
                    plan_tap_settings(entry, plan, entry["state"], None).get(task_recovery.RATE_LIMIT_KEY)) for entry in plan["states"]}
    if len(dispositions) > 1:
        print("  real rate-limit policies differ across result states; this is not a common replacement/budget policy")
    costs = [c for c in (cost_estimate(j, local) for j in screens + results) if c is not None]
    unknown = sum(1 for j in screens + results if not j["model"].get("local") and cost_estimate(j, local) is None)
    has_task_recovery = any(task_recovery.settings(j.get("settings") or {}) for j in screens + results)
    unknown_label = "without a cost bound" if has_task_recovery else "missing a price"
    print("  est upper-bound cost: $%.2f%s" % (sum(costs), "" if not unknown else "  (%d cloud runs %s)" % (unknown, unknown_label)))
    if has_task_recovery or "retain" in dispositions:
        print("  retained results: no extra whole-task replacement, no strict monetary cap")


class Executor:
    """Runs jobs with a global lock for local models and a per-provider semaphore for cloud ones."""

    def __init__(self, local, log, local_config=None):
        caps = local.get("concurrency") or {}
        self.sems = {p: threading.Semaphore(max(1, math.floor(0.7 * c))) for p, c in caps.items()}
        self.local_lock = threading.Lock()
        self.log = log
        self.local_config = local_config

    def _gate(self, job):
        if job["model"].get("local"):
            return self.local_lock
        return self.sems.get(provider_of(job["model"])) or threading.Semaphore(1)

    def run(self, job, plan):
        gate = self._gate(job)
        with gate:
            for attempt in (1, 2):
                returncode, result = self._run_once(job, plan)
                try:
                    invalid = result is not None and rate_limited(load_json(result))
                except (OSError, json.JSONDecodeError):
                    invalid = False
                if not invalid:
                    return returncode
                moved = archive_rate_limited(result.parent)
                if attempt == 2:
                    self.log("invalid %s: a real rate limit again, run moved to %s; the key stays to do" % (job["key"], moved))
                    return returncode
                # The gate stays held through the wait, which lowers the load on the account whose limit was hit.
                self.log("invalid %s: a real rate limit, run moved to %s; the same key again in %g s"
                         % (job["key"], moved, RATE_LIMIT_RETRY_WAIT_S))
                time.sleep(RATE_LIMIT_RETRY_WAIT_S)

    def _run_once(self, job, plan):
        """(returncode, the run's result.json or None) of one run_hb run."""
        cmd = command(job, plan, self.local_config)
        self.log("start %s" % (job["key"],))
        t0 = time.time()
        out = subprocess.run(cmd, capture_output=True, text=True)
        # run_hb prints one summary JSON last; lines a Harness-Bench adapter printed can come before it
        summary = last_json_object(out.stdout) or {}
        self.log("done  %s score=%s %.0fs%s" % (job["key"], summary.get("outcome_score"), time.time() - t0,
                                                 "" if out.returncode == 0 else " EXIT=%d" % out.returncode))
        result = (run_hb.ROOT / summary["result"]).resolve() if summary.get("result") else None
        return out.returncode, result if result is not None and result.is_file() else None


def max_workers(plan, local):
    if all(m.get("local") for m in plan["models"]):
        return 1
    caps = local.get("concurrency") or {}
    return max(1, sum(max(1, math.floor(0.7 * c)) for c in caps.values()))


def execute(plan, local, screens, results, local_config=None):
    log_lock = threading.Lock()

    def log(msg):
        with log_lock:
            sys.stderr.write("[schedule %s] %s\n" % (time.strftime("%H:%M:%S"), msg))

    ex = Executor(local, log, local_config)
    workers = max_workers(plan, local)
    rng = random.Random(plan.get("shuffle_seed", 0))

    # A rate-limited run from an earlier schedule run goes to the archive before its key runs again, so the runs
    # directory keeps one run per key.
    invalid = {}
    completed_runs(ROOT / "runs", invalid)
    planned = {j["key"] for j in screens + results}
    for key, run_dirs in invalid.items():
        if key in planned:
            for run_dir in run_dirs:
                log("invalid %s: a real rate limit in an earlier run, moved to %s" % (key, archive_rate_limited(run_dir)))

    log("phase 1: %d screens, %d workers" % (len(screens), workers))
    rng.shuffle(screens)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(lambda j: ex.run(j, plan), screens))

    done = completed_runs(ROOT / "runs")
    passed = {j["key"] for j in screens if done.get(j["key"])}
    # A screen from an earlier resume also gates; a screen left without a valid run (rate limited twice) gates its
    # results off until a later schedule run gives it one.
    ready = [j for j in results if j["screen_key"] is None or done.get(j["screen_key"]) or j["screen_key"] in passed]
    no_valid_screen = len({j["key"] for j in screens} - set(done))
    skipped = len(results) - len(ready)
    log("phase 2: %d result runs ready, %d skipped (screen did not pass, or %d screens have no valid run)"
        % (len(ready), skipped, no_valid_screen))
    rng.shuffle(ready)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(lambda j: ex.run(j, plan), ready))
    log("matrix complete")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="schedule")
    ap.add_argument("plan", help="matrix plan JSON, e.g. plan.json")
    ap.add_argument("--local-config", default=str(HERE / "matrix-local.json"),
                    help="git-ignored provider caps, unit prices and token estimates")
    ap.add_argument("--dry-run", action="store_true", help="print the plan, counts and cost, run nothing")
    args = ap.parse_args(argv)

    plan = load_json(args.plan)
    local = load_json(args.local_config) if Path(args.local_config).is_file() else {}
    invalid = {}
    done = completed_runs(ROOT / "runs", invalid)
    screens, results = build_jobs(plan, done)

    print_plan(plan, screens, results, local)
    planned = {j["key"] for j in screens + results}
    redo = sum(len(run_dirs) for key, run_dirs in invalid.items() if key in planned)
    if redo:
        print("  rate-limited runs of these keys, moved to runs/%s when the keys run: %d" % (RATE_LIMITED_ARCHIVE, redo))
    if args.dry_run:
        return 0
    if not local:
        raise SystemExit("no local config at %s; a real run needs provider caps (copy matrix-local.example.json)" % args.local_config)
    execute(plan, local, screens, results, args.local_config)
    return 0


if __name__ == "__main__":
    sys.exit(main())
