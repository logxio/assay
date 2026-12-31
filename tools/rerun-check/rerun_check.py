#!/usr/bin/env python3
"""rerun-check: fragility against re-execution movement, for any per-run, per-task verdict table.

Input is a CSV with the columns run, task, system, pass (1/0, true/false, pass/fail, yes/no, or
no_output for a cell that produced nothing and so carries no verdict an audit could overturn), or
the official per-trial releases of tau-bench (historical_trajectories/*.json, one file per model)
and tau2-bench (data/tau2/results/final/*_4trials.json, one file per model and domain).

For a compared pair A vs B and every paired run r:

  numerator_r = passes_A(r) - passes_B(r)     tasks weighted equally
  k_r         = |numerator_r|, or 1 when 0    the fewest verdict flips on changeable cells that
                                              change the numerator's sign (to the other sign or
                                              to zero); none when the changeable cells cannot
                                              supply that many flips
  movement    = max_r numerator_r - min_r numerator_r      over the paired runs
  inside      = k_r <= movement               re-execution already moved the numerator by at
                                              least its binary verdict margin; descriptive
                                              only, not a future-selection guarantee

Runs are paired by run id when both systems have the same run ids, otherwise by position after a
natural sort; when one side has a single run, every run of the other side is paired with it and
the movement is that side's own re-execution spread. Every injective pairing of the two run sets
is also enumerated for the range and median of the movement.

The same rule for the equal-weight leader: k is the fewest flips that change the set of systems
with the most passes, which is the leader's margin over the runner-up (1 when tied), again
limited to changeable cells.

With original.csv --corrected checked.csv, compare the same complete grid before and after
pass revocations. --correction-mode bidirectional explicitly also allows fail-to-pass changes.
Evaluate both selectors on the same checked test scores, then report both
leader sets, differential revoked credit and each scoring rule's own cross-run selection loss,
choosing uniformly from every tied leader. Each input pair declares one comparable group
of executions. This mode pairs exact run ids and never enumerates alternative pairings.

--gate-table compares the fixed raw margin and paired source 1-SE and 2-SE rules.
--null-draws N randomizes source corrections within each run and task, keeping the real checked
target fixed. --null-direction selects removal, promotion or both; --null-seed fixes the draw.

Standard library only. --png needs matplotlib (single-input mode).
"""
from __future__ import annotations

import argparse
import csv
import itertools
import json
import math
import random
import re
import statistics
import sys
from fractions import Fraction
from pathlib import Path

TRUE = {"1", "1.0", "true", "t", "pass", "passed", "yes", "y", "success", "solved"}
FALSE = {"0", "0.0", "false", "f", "fail", "failed", "no", "n", "failure", "unsolved"}
NO_OUTPUT = {"no_output", "no-output", "nooutput", "no output"}
PAIRING_CAP = 1_000_000  # injective pairings enumerated exactly up to this count


class InputError(Exception):
    """The input cannot be read as a verdict table; the message names the row or file."""


def parse_pass(raw):
    """-> (verdict 0/1, changeable). A no_output cell is a fail that no audit could overturn."""
    s = str(raw).strip().lower()
    if s in TRUE:
        return 1, True
    if s in FALSE:
        return 0, True
    if s in NO_OUTPUT:
        return 0, False
    raise InputError(f"pass value {raw!r} is not one of 1/0, true/false, pass/fail, yes/no, no_output")


def natural_key(s):
    return [(0, int(p)) if p.isdigit() else (1, p) for p in re.split(r"(\d+)", str(s)) if p != ""]


def natsorted(xs):
    return sorted(xs, key=natural_key)


def k_of(n):
    """Fragility of a numerator when every cell is changeable: its distance from zero, 1 at zero."""
    return abs(n) if n else 1


# ----------------------------------------------------------------------------- the table
class Table:
    """grid[system][run][task] = (verdict 0/1, changeable)."""

    def __init__(self, name=""):
        self.name = name
        self.grid = {}

    def add(self, system, run, task, verdict, changeable=True):
        system, run, task = str(system), str(run), str(task)
        cells = self.grid.setdefault(system, {}).setdefault(run, {})
        if task in cells:
            raise InputError(f"duplicate cell: system {system!r}, run {run!r}, task {task!r}")
        cells[task] = (int(verdict), bool(changeable))

    @property
    def systems(self):
        return list(self.grid)

    def runs(self, system):
        return natsorted(self.grid[system])

    def tasks(self, system):
        first = self.grid[system][self.runs(system)[0]]
        return set(first)

    def passes(self, system, run):
        return sum(v for v, _ in self.grid[system][run].values())

    def check(self):
        """Every run of a system covers the same task set."""
        for s in self.systems:
            runs = self.runs(s)
            base = set(self.grid[s][runs[0]])
            for r in runs[1:]:
                got = set(self.grid[s][r])
                if got != base:
                    raise InputError(
                        f"system {s!r}: run {r!r} covers a different task set than run {runs[0]!r} "
                        f"(only in {r!r}: {natsorted(got - base)[:5]}, missing: {natsorted(base - got)[:5]})")
        return self


def table_from_rows(rows, name=""):
    """rows: iterable of (run, task, system, pass)."""
    t = Table(name)
    for run, task, system, p in rows:
        v, c = parse_pass(p)
        t.add(system, run, task, v, c)
    if not t.grid:
        raise InputError("the table has no rows")
    return t.check()


def load_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None:
            raise InputError(f"{path}: empty file")
        cols = {c.strip().lower(): c for c in reader.fieldnames}
        missing = [c for c in ("run", "task", "system", "pass") if c not in cols]
        if missing:
            raise InputError(f"{path}: missing column(s) {missing}; found {reader.fieldnames}")
        rows = []
        for i, rec in enumerate(reader, start=2):
            vals = [rec[cols[c]] for c in ("run", "task", "system", "pass")]
            if any(v is None for v in vals):
                raise InputError(f"{path} line {i}: fewer fields than the header")
            try:
                parse_pass(vals[3])
            except InputError as e:
                raise InputError(f"{path} line {i}: {e}") from None
            rows.append((vals[0].strip(), vals[1].strip(), vals[2].strip(), vals[3]))
    return table_from_rows(rows, Path(path).name)


def _name_and_path(spec):
    """'name=path' names the system; a bare path names it by the file stem."""
    if "=" in spec and not Path(spec).exists():
        name, _, path = spec.partition("=")
        return name, Path(path)
    return Path(spec).stem, Path(spec)


def _reward(r, where):
    if r in (0, 1, 0.0, 1.0, True, False):
        return int(r == 1)
    raise InputError(f"{where}: reward {r!r} is not 0 or 1; this tool reads pass/fail verdicts only")


def load_tau_bench(specs):
    """tau-bench historical_trajectories: a JSON list of {task_id, reward, trial, ...} per model."""
    t = Table("tau-bench")
    for spec in specs:
        name, path = _name_and_path(spec)
        data = json.loads(path.read_bytes())
        if not isinstance(data, list) or not data or not all(k in data[0] for k in ("task_id", "reward", "trial")):
            raise InputError(f"{path}: not a tau-bench trajectory file (a list of task_id/reward/trial records)")
        if name in t.grid:
            raise InputError(f"{path}: system name {name!r} already used; pass name=path to rename")
        for e in data:
            t.add(name, e["trial"], e["task_id"], _reward(e["reward"], f"{path} task {e['task_id']} trial {e['trial']}"))
    return t.check()


def load_tau2_bench(specs):
    """tau2-bench results: {info, tasks, simulations}; one table per domain, systems named by agent llm."""
    files = []
    for spec in specs:
        p = Path(spec)
        if p.is_dir():
            files += [(None, f) for f in sorted(p.glob("*.json"))]
        else:
            files.append(_name_and_path(spec))
    tables = {}
    for name, path in files:
        d = json.loads(path.read_bytes())
        if not (isinstance(d, dict) and "simulations" in d and "info" in d):
            raise InputError(f"{path}: not a tau2-bench results file (needs info and simulations)")
        info = d["info"]
        domain = info["environment_info"]["domain_name"]
        system = name or info["agent_info"]["llm"]
        t = tables.setdefault(domain, Table(f"tau2-bench {domain}"))
        if system in t.grid:
            raise InputError(f"{path}: system {system!r} appears twice in domain {domain!r}; pass name=path to rename")
        for s in d["simulations"]:
            t.add(system, s["trial"], s["task_id"], _reward(s["reward_info"]["reward"], f"{path} task {s['task_id']}"))
    if not tables:
        raise InputError("no tau2-bench results files found")
    for t in tables.values():
        t.check()
    return tables


# ----------------------------------------------------------------------------- the quantities
def numerator_k(cells_a, cells_b):
    """-> (numerator, k or None, changeable flips available in the direction that moves it)."""
    d = sum(v for v, _ in cells_a.values()) - sum(v for v, _ in cells_b.values())
    if d > 0:
        pool = sum(1 for v, c in cells_a.values() if c and v == 1) + sum(1 for v, c in cells_b.values() if c and v == 0)
    elif d < 0:
        pool = sum(1 for v, c in cells_a.values() if c and v == 0) + sum(1 for v, c in cells_b.values() if c and v == 1)
    else:
        pool = sum(1 for _, c in cells_a.values() if c) + sum(1 for _, c in cells_b.values() if c)
    need = k_of(d)
    return d, (need if pool >= need else None), pool


def leader_k(cells_by_system):
    """Fewest changeable flips that change the equal-weight leader set. -> (totals, leaders, margin, k)."""
    totals = {s: sum(v for v, _ in cells.values()) for s, cells in cells_by_system.items()}
    chg_pass = {s: sum(1 for v, c in cells.values() if c and v == 1) for s, cells in cells_by_system.items()}
    chg_fail = {s: sum(1 for v, c in cells.values() if c and v == 0) for s, cells in cells_by_system.items()}
    m = max(totals.values())
    leaders = [s for s in totals if totals[s] == m]
    others = [s for s in totals if totals[s] != m]
    ranked = sorted(totals.values())
    margin = ranked[-1] - ranked[-2] if len(ranked) >= 2 else 0  # leader minus runner-up system, 0 when tied
    cands = []
    if len(leaders) >= 2:
        if any(chg_pass[s] + chg_fail[s] > 0 for s in leaders):
            cands.append(1)
        for j in others:  # j can only join by raising its own fails
            if chg_fail[j] >= m - totals[j]:
                cands.append(m - totals[j])
    else:
        lead = leaders[0]
        for j in others:  # lower the leader, raise j, or both: each flip closes the gap by one
            if chg_pass[lead] + chg_fail[j] >= m - totals[j]:
                cands.append(m - totals[j])
    return totals, leaders, margin, (min(cands) if cands else None)


def pair_runs(runs_a, runs_b):
    a, b = natsorted(runs_a), natsorted(runs_b)
    if set(a) == set(b):
        return [(r, r) for r in a], "by run id"
    if len(b) == 1:
        return [(r, b[0]) for r in a], "one-sided, B has one run"
    if len(a) == 1:
        return [(a[0], r) for r in b], "one-sided, A has one run"
    n = min(len(a), len(b))
    return list(zip(a[:n], b[:n])), f"by index, first {n} of {len(a)} and {len(b)}"


def all_pairings(table, a, b):
    """Movement over every injective pairing of A's runs with B's runs (None unless both have >= 2)."""
    ra, rb = table.runs(a), table.runs(b)
    if len(ra) < 2 or len(rb) < 2:
        return None
    ca = {r: table.passes(a, r) for r in ra}
    cb = {r: table.passes(b, r) for r in rb}
    n = math.perm(max(len(ra), len(rb)), min(len(ra), len(rb)))
    out = {"n": n, "max": (max(ca.values()) - min(ca.values())) + (max(cb.values()) - min(cb.values())),
           "min": None, "median": None, "run_cells_inside": None, "run_cells": None, "enumerated": n <= PAIRING_CAP}
    if not out["enumerated"]:
        return out
    kk = {(x, y): numerator_k(table.grid[a][x], table.grid[b][y])[1] for x in ra for y in rb}
    swings, inside, cells = [], 0, 0
    if len(ra) >= len(rb):
        pairings = (list(zip(perm, rb)) for perm in itertools.permutations(ra, len(rb)))
    else:
        pairings = (list(zip(ra, perm)) for perm in itertools.permutations(rb, len(ra)))
    for pairing in pairings:
        nums = [ca[x] - cb[y] for x, y in pairing]
        s = max(nums) - min(nums)
        swings.append(s)
        for x, y in pairing:
            cells += 1
            inside += kk[x, y] is not None and kk[x, y] <= s
    assert len(swings) == n and max(swings) == out["max"], "pairing enumeration disagrees with the closed form"
    out.update(min=min(swings), median=statistics.median(swings), run_cells_inside=inside, run_cells=cells)
    return out


def compare(table, a, b):
    """The pair A vs B under the rule: one row per paired run, the movement, and the zone."""
    for s in (a, b):
        if s not in table.grid:
            raise InputError(f"system {s!r} not in the table; systems: {table.systems}")
    ta, tb = table.tasks(a), table.tasks(b)
    if ta != tb:
        raise InputError(f"{a!r} and {b!r} do not share a task set (only in {a!r}: {natsorted(ta - tb)[:5]}, "
                         f"only in {b!r}: {natsorted(tb - ta)[:5]}); the rule weights the same tasks equally")
    pairs, kind = pair_runs(table.runs(a), table.runs(b))
    rows = []
    for x, y in pairs:
        d, k, pool = numerator_k(table.grid[a][x], table.grid[b][y])
        rows.append({"run_a": x, "run_b": y, "passes_a": table.passes(a, x), "passes_b": table.passes(b, y),
                     "numerator": d, "k": k, "changeable_flips_available": pool})
    nums = [r["numerator"] for r in rows]
    movement = (max(nums) - min(nums)) if len(rows) >= 2 else None
    for r in rows:
        r["inside"] = None if movement is None else (r["k"] is not None and r["k"] <= movement)
    inside = sum(1 for r in rows if r["inside"])
    if movement is None:
        zone = "unmeasured"
    elif inside == len(rows):
        zone = "confirm"
    elif inside == 0:
        zone = "screen"
    else:
        zone = "mixed"
    mean_a = statistics.mean(table.passes(a, r) for r in table.runs(a))
    mean_b = statistics.mean(table.passes(b, r) for r in table.runs(b))
    return {"A": a, "B": b, "n_tasks": len(ta), "runs_a": len(table.runs(a)), "runs_b": len(table.runs(b)),
            "pairing": kind, "gap": mean_a - mean_b, "rows": rows, "movement": movement,
            "inside": inside, "n_paired": len(rows), "zone": zone, "all_pairings": all_pairings(table, a, b)}


def leaders(table):
    """Per run shared by every system: totals, leader set, margin and k. None when not comparable."""
    systems = table.systems
    if len(systems) < 2:
        return None
    base = table.tasks(systems[0])
    if any(table.tasks(s) != base for s in systems[1:]):
        return {"note": "systems do not share one task set; leader per run not computed", "runs": []}
    common = set.intersection(*(set(table.grid[s]) for s in systems))
    if not common:
        return {"note": "no run id is shared by every system; leader per run not computed", "runs": []}
    out = []
    for run in natsorted(common):
        totals, lead, margin, k = leader_k({s: table.grid[s][run] for s in systems})
        out.append({"run": run, "totals": totals, "leaders": lead, "margin": margin, "k": k})
    sets = {tuple(r["leaders"]) for r in out}
    return {"note": None, "runs": out, "leader_set_changed_across_runs": len(sets) > 1,
            "runs_not_shared": {s: [r for r in table.runs(s) if r not in common] for s in systems}}


def analyse(table, pairs=None):
    """All pairs (A = the higher mean, ties by input order) unless --pair fixed them."""
    if pairs is None:
        pairs = []
        for a, b in itertools.combinations(table.systems, 2):
            ma = statistics.mean(table.passes(a, r) for r in table.runs(a))
            mb = statistics.mean(table.passes(b, r) for r in table.runs(b))
            pairs.append((a, b) if ma >= mb else (b, a))
    return {"table": table.name, "systems": {s: {"runs": table.runs(s), "n_tasks": len(table.tasks(s)),
                                                 "passes_per_run": [table.passes(s, r) for r in table.runs(s)]}
                                             for s in table.systems},
            "pairs": [compare(table, a, b) for a, b in pairs], "leaders": leaders(table)}


def check_correction_grid(original, checked, correction_mode="revocations"):
    """Require an identical complete grid, fixed output presence and explicit promotion authority."""
    if correction_mode not in ("revocations", "bidirectional"):
        raise InputError("correction mode must be revocations or bidirectional")
    for label, table in (("original", original), ("checked", checked)):
        if not table.grid:
            raise InputError(f"{label}: the table has no rows")
        table.check()
        first = table.systems[0]
        runs, tasks = set(table.runs(first)), table.tasks(first)
        for s in table.systems:
            if not s.strip() or any(not r.strip() for r in table.runs(s)) or any(not t.strip() for t in table.tasks(s)):
                raise InputError(f"{label}: system, run and task ids must be nonempty")
            if set(table.runs(s)) != runs:
                raise InputError(f"{label}: system {s!r} must have the same run set as {first!r}")
            if table.tasks(s) != tasks:
                raise InputError(f"{label}: system {s!r} must share the task set of {first!r}")
    if set(original.systems) != set(checked.systems):
        raise InputError("original/checked grid mismatch: different system sets "
                         f"(missing: {natsorted(set(original.systems) - set(checked.systems))}, "
                         f"extra: {natsorted(set(checked.systems) - set(original.systems))})")
    for s in original.systems:
        for kind, before, after in (("run", set(original.runs(s)), set(checked.runs(s))),
                                    ("task", original.tasks(s), checked.tasks(s))):
            if before != after:
                raise InputError(f"original/checked grid mismatch: system {s!r}, different {kind} sets "
                                 f"(missing: {natsorted(before - after)[:5]}, extra: {natsorted(after - before)[:5]})")
        for r, cells in original.grid[s].items():
            for task, (v, changeable) in cells.items():
                cv, cc = checked.grid[s][r][task]
                where = f"system {s!r}, run {r!r}, task {task!r}"
                if changeable != cc:
                    raise InputError(f"{where}: no_output must stay no_output in both files; output presence is fixed")
                if cv > v and correction_mode != "bidirectional":
                    raise InputError(f"{where}: 0->1 promotion is not a pass revocation")
                if not changeable and (v or cv):
                    raise InputError(f"{where}: no_output must stay zero")


def exact_number(value):
    """A JSON number plus its exact rational representation."""
    value = Fraction(value)
    return {"value": float(value), "numerator": value.numerator, "denominator": value.denominator}


def cross_run_selection_loss(runs, score, evaluation_score=None):
    """Choose every leader on i with equal weight, then evaluate that choice on j != i."""
    evaluation_score = evaluation_score or score
    bests = {r["run"]: max(t[evaluation_score] for t in r["systems"].values()) for r in runs}
    rows, losses = [], []
    for source in runs:
        selected = source[f"{score}_leaders"]
        for target in runs:
            if source["run"] == target["run"]:
                continue
            best = bests[target["run"]]
            chosen = Fraction(sum(target["systems"][s][evaluation_score] for s in selected), len(selected))
            loss = best - chosen
            losses.append(loss)
            rows.append({"select_run": source["run"], "evaluate_run": target["run"],
                         "selected_systems": selected, "selected_count": len(selected),
                         "evaluation_best": best, "selected_mean": exact_number(chosen),
                         "loss": exact_number(loss)})
    return {"rows": rows, "sum_loss": exact_number(sum(losses)) if losses else None,
            "mean_loss": exact_number(sum(losses) / len(losses)) if losses else None,
            "max_loss": exact_number(max(losses)) if losses else None}


def common_target_selection_loss(runs, checked_loss, n_tasks):
    """Compare original and checked selectors against the same checked test scores."""
    original_loss = cross_run_selection_loss(runs, "original", "checked")
    rows, deltas = [], []
    counts = {"positive": 0, "zero": 0, "negative": 0}
    for o, c in zip(original_loss["rows"], checked_loss["rows"]):
        delta = (Fraction(o["loss"]["numerator"], o["loss"]["denominator"])
                 - Fraction(c["loss"]["numerator"], c["loss"]["denominator"]))
        sign = "positive" if delta > 0 else "negative" if delta < 0 else "zero"
        counts[sign] += 1
        deltas.append(delta)
        rows.append({"select_run": o["select_run"], "evaluate_run": o["evaluate_run"],
                     "original_selected_systems": o["selected_systems"],
                     "checked_selected_systems": c["selected_systems"],
                     "evaluation_best": c["evaluation_best"],
                     "original_selected_mean": o["selected_mean"], "checked_selected_mean": c["selected_mean"],
                     "L_OC": o["loss"], "L_CC": c["loss"], "delta": exact_number(delta), "sign": sign})
    return {"status": "measured" if rows else "unmeasured", "evaluation_scores": "checked",
            "unit": "tasks", "n_tasks": n_tasks, "ordered_run_pairs": len(rows),
            "tie_handling": "uniform over the complete selected leader set",
            "delta_definition": "L_OC - L_CC; positive favors checked selection",
            "rows": rows, "counts": counts,
            "mean_L_OC": original_loss["mean_loss"], "mean_L_CC": checked_loss["mean_loss"],
            "max_L_OC": original_loss["max_loss"], "max_L_CC": checked_loss["max_loss"],
            "mean_delta": exact_number(sum(deltas) / len(deltas)) if deltas else None,
            "min_delta": exact_number(min(deltas)) if deltas else None,
            "max_delta": exact_number(max(deltas)) if deltas else None}


def analyse_correction(original, checked, pairs=None, correction_mode="revocations",
                       gate_table=False, raw_margin=1, null_draws=0, null_seed=0, null_direction="removal"):
    check_correction_grid(original, checked, correction_mode)
    systems = natsorted(original.systems)
    run_ids = original.runs(systems[0])
    n_tasks = len(original.tasks(systems[0]))
    if pairs is None:
        pairs = list(itertools.combinations(systems, 2))
    for a, b in pairs:
        if a == b or a not in systems or b not in systems:
            raise InputError(f"pair {a!r} vs {b!r} needs two distinct systems from {systems}")
    runs = []
    for r in run_ids:
        totals = {}
        for s in systems:
            before, after = original.passes(s, r), checked.passes(s, r)
            totals[s] = {"original": before, "checked": after, "revoked": before - after,
                         "no_output": sum(not c for _, c in original.grid[s][r].values())}
            if correction_mode == "bidirectional":
                cells = original.grid[s][r]
                totals[s]["net_revoked"] = before - after
                totals[s]["revoked"] = sum(v > checked.grid[s][r][t][0] for t, (v, _) in cells.items())
                totals[s]["promoted"] = sum(v < checked.grid[s][r][t][0] for t, (v, _) in cells.items())
        original_best = max(t["original"] for t in totals.values())
        checked_best = max(t["checked"] for t in totals.values())
        original_leaders = [s for s in systems if totals[s]["original"] == original_best]
        checked_leaders = [s for s in systems if totals[s]["checked"] == checked_best]
        runs.append({"run": r, "systems": totals, "original_leaders": original_leaders,
                     "checked_leaders": checked_leaders, "leader_set_changed": original_leaders != checked_leaders})
    comparisons = []
    for a, b in pairs:
        rows = []
        for run in runs:
            ta, tb = run["systems"][a], run["systems"][b]
            rows.append({"run": run["run"], "original_margin": ta["original"] - tb["original"],
                         "checked_margin": ta["checked"] - tb["checked"],
                         "differential_revoked_credit": (ta["original"] - ta["checked"]) - (tb["original"] - tb["checked"])})
        comparisons.append({"A": a, "B": b, "rows": rows})
    checked_loss = cross_run_selection_loss(runs, "checked")
    result = {"mode": "correction", "table": original.name, "corrected_table": checked.name,
            "systems": systems, "run_ids": run_ids, "n_tasks": n_tasks, "runs": runs, "pairs": comparisons,
            "common_target": common_target_selection_loss(runs, checked_loss, n_tasks),
            "selection_loss": {"status": "measured" if len(runs) > 1 else "unmeasured",
                               "unit": "tasks", "n_tasks": n_tasks,
                               "tie_handling": "uniform over the complete selected leader set",
                               "ordered_run_pairs": len(runs) * (len(runs) - 1),
                               "original": cross_run_selection_loss(runs, "original"),
                               "checked": checked_loss}}
    counts = {"revoked": 0, "promoted": 0, "unchanged_pass": 0, "unchanged_fail": 0, "no_output": 0}
    for s in systems:
        for r in run_ids:
            for t, (v, changeable) in original.grid[s][r].items():
                cv = checked.grid[s][r][t][0]
                key = ("no_output" if not changeable else "revoked" if v > cv else
                       "promoted" if cv > v else "unchanged_pass" if v else "unchanged_fail")
                counts[key] += 1
    result["corrections"] = dict(counts, mode=correction_mode, cells=sum(counts.values()))
    if gate_table:
        result["gates"] = selector_gates(original, checked, raw_margin)
    if null_draws:
        result["conditioned_null"] = conditioned_null(original, checked, null_draws, null_seed, null_direction)
    return result


def leader_weights(scores):
    best = max(scores.values())
    leaders = [s for s, score in scores.items() if score == best]
    return {s: Fraction(int(s in leaders), len(leaders)) for s in scores}


def selector_gates(original, checked, raw_margin=1):
    """Freeze the selector contrast and paired source SE before reading any target."""
    if not math.isfinite(raw_margin) or raw_margin < 0:
        raise InputError("raw margin must be finite and nonnegative")
    systems = natsorted(original.systems)
    runs = original.runs(systems[0])
    tasks = natsorted(original.tasks(systems[0]))
    policies = {name: [] for name in ("Original", "Unconditional", "Raw Margin", "1-SE", "2-SE")}
    sources = []
    for r in runs:
        wo = leader_weights({s: original.passes(s, r) for s in systems})
        wc = leader_weights({s: checked.passes(s, r) for s in systems})
        q = {s: wc[s] - wo[s] for s in systems}
        contrast = [sum(q[s] * checked.grid[s][r][t][0] for s in systems) for t in tasks]
        gap = sum(contrast)
        se = math.sqrt(len(tasks) * float(statistics.variance(contrast))) if len(tasks) > 1 else None
        z = float(gap) / se if se else (math.inf if gap > 0 and se == 0 else 0 if se == 0 else None)
        changed = wo != wc
        adopt = {"Original": False, "Unconditional": changed, "Raw Margin": changed and gap >= Fraction(str(raw_margin)),
                 "1-SE": changed and z is not None and z >= 1, "2-SE": changed and z is not None and z >= 2}
        sources.append({"run": r, "raw_margin": exact_number(gap), "paired_source_se": se,
                        "z_source": "Infinity" if z == math.inf else z, "adopt": adopt})
        for target in runs:
            if r == target:
                continue
            scores = {s: checked.passes(s, target) for s in systems}
            base = sum(wo[s] * scores[s] for s in systems)
            full_gain = sum(q[s] * scores[s] for s in systems)
            for policy, accepted in adopt.items():
                gain = full_gain if accepted else Fraction(0)
                policies[policy].append({"select_run": r, "evaluate_run": target, "adopted": accepted,
                    "G": exact_number(gain), "regret": exact_number(max(scores.values()) - base - gain),
                    "avoided_adverse_loss": exact_number(max(-full_gain, 0) - max(-gain, 0)),
                    "forgone_positive_gain": exact_number(max(full_gain, 0) - max(gain, 0))})
    def total(rows, key):
        return sum((Fraction(x[key]["numerator"], x[key]["denominator"]) for x in rows), Fraction(0))
    summary = {}
    for policy, rows in policies.items():
        gains = [Fraction(x["G"]["numerator"], x["G"]["denominator"]) for x in rows]
        adopted = [x for x in rows if x["adopted"]]
        summary[policy] = {"transfers": len(rows), "adopted_changes": len(adopted),
            "adoption_rate": len(adopted) / len(rows) if rows else None,
            "W_T_L": [sum(x["G"]["value"] > 0 for x in adopted), sum(x["G"]["value"] == 0 for x in adopted),
                      sum(x["G"]["value"] < 0 for x in adopted)],
            "total_gain": exact_number(sum(gains)), "mean_gain": exact_number(sum(gains) / len(rows)) if rows else None,
            "mean_regret": exact_number(total(rows, "regret") / len(rows)) if rows else None,
            "avoided_adverse_loss": exact_number(total(rows, "avoided_adverse_loss")),
            "forgone_positive_gain": exact_number(total(rows, "forgone_positive_gain")), "rows": rows}
    return {"raw_threshold": raw_margin, "source_only": True, "tie_handling": "uniform complete leader sets",
            "se_definition": "sqrt(n * sample variance of checked source per-task selector contrast)",
            "sources": sources, "policies": summary}


def randomized_source(original, checked, rng, direction):
    """Preserve each run/task correction count and every no_output cell."""
    if direction not in ("removal", "promotion", "bidirectional"):
        raise InputError("null direction must be removal, promotion or bidirectional")
    table = Table("conditioned random corrections")
    systems = natsorted(original.systems)
    for r in original.runs(systems[0]):
        for t in natsorted(original.tasks(systems[0])):
            passes = [s for s in systems if original.grid[s][r][t] == (1, True)]
            fails = [s for s in systems if original.grid[s][r][t] == (0, True)]
            removed = sum(original.grid[s][r][t][0] > checked.grid[s][r][t][0] for s in systems)
            promoted = sum(original.grid[s][r][t][0] < checked.grid[s][r][t][0] for s in systems)
            down = set(rng.sample(passes, removed)) if direction in ("removal", "bidirectional") else set()
            up = set(rng.sample(fails, promoted)) if direction in ("promotion", "bidirectional") else set()
            for s in systems:
                v, c = original.grid[s][r][t]
                table.add(s, r, t, 0 if s in down else 1 if s in up else v, c)
    return table


def conditioned_null(original, checked, draws, seed=0, direction="removal"):
    """Randomize only source corrections; evaluate on the fixed real checked target."""
    if draws < 1:
        raise InputError("null draws must be positive")
    if direction not in ("removal", "promotion", "bidirectional"):
        raise InputError("invalid null direction")
    systems = natsorted(original.systems)
    runs = original.runs(systems[0])
    if len(runs) < 2:
        raise InputError("conditioned null needs at least two executions")
    base_weights = {r: leader_weights({s: original.passes(s, r) for s in systems}) for r in runs}
    target = {r: {s: checked.passes(s, r) for s in systems} for r in runs}
    def gain(table):
        total = Fraction(0)
        for r in runs:
            w = leader_weights({s: table.passes(s, r) for s in systems})
            for j in runs:
                if j != r:
                    total += sum((w[s] - base_weights[r][s]) * target[j][s] for s in systems)
        return total / (len(runs) * (len(runs) - 1))
    observed = gain(checked)
    rng = random.Random(seed)
    values = sorted(gain(randomized_source(original, checked, rng, direction)) for _ in range(draws))
    extreme = sum(v >= observed for v in values)
    edits = {"removal": 0, "promotion": 0}
    for s in systems:
        for r in runs:
            for t, (v, _) in original.grid[s][r].items():
                cv = checked.grid[s][r][t][0]
                edits["removal"] += int(v > cv)
                edits["promotion"] += int(cv > v)
    matching = direction == "bidirectional" or not edits["promotion" if direction == "removal" else "removal"]
    informative = matching and sum(edits.values()) > 0
    return {"conditioning": "fixed correction counts within each source run and task across systems",
            "direction": direction, "target": "fixed real checked scores", "seed": seed, "draws": draws,
            "edits": edits, "direction_matches": matching, "informative": informative,
            "observed_mean_gain": exact_number(observed), "null_mean_gain": exact_number(sum(values) / draws),
            "null_interval": [exact_number(values[int((draws - 1) * q)]) for q in (0.025, 0.975)],
            "exceedances": extreme, "p_empirical": extreme / draws if informative else None,
            "p_add_one": (extreme + 1) / (draws + 1) if informative else None,
            "status": "measured" if informative else "degenerate or direction mismatch"}


# ----------------------------------------------------------------------------- rendering
def fmt_gap(x):
    return f"{x:.2f}".rstrip("0").rstrip(".") if not float(x).is_integer() else str(int(x))


def fmt_signed(n):
    return f"{n:+d}" if n else "0"


def fmt_k(k):
    return "n/a" if k is None else str(k)


def fmt_exact(number):
    return str(Fraction(number["numerator"], number["denominator"]))


def render_correction_markdown(result):
    out = [f"## rerun-check: {result['table']} with {result['corrected_table']}", ""]
    common = result["common_target"]
    if common["status"] == "unmeasured":
        out.append("Selection effect on the same checked test scores: unmeasured (one run, no other execution to test on).")
    else:
        delta = Fraction(common["mean_delta"]["numerator"], common["mean_delta"]["denominator"])
        effect = (f"reduced mean loss by {delta} tasks" if delta > 0 else
                  f"increased mean loss by {-delta} tasks" if delta < 0 else "left mean loss unchanged")
        out.extend([f"On the same checked test scores, corrected selection {effect}.", "",
                    f"Mean loss: original selection (L_OC) {fmt_exact(common['mean_L_OC'])}, "
                    f"checked selection (L_CC) {fmt_exact(common['mean_L_CC'])}. "
                    f"Delta = L_OC - L_CC = {fmt_exact(common['mean_delta'])}; positive means checked selection helps.", "",
                    f"Across {common['ordered_run_pairs']} ordered i != j pairs: "
                    f"{common['counts']['positive']} improved, {common['counts']['zero']} tied, "
                    f"{common['counts']['negative']} worsened. "
                    f"Worst loss: original selection {fmt_exact(common['max_L_OC'])}, "
                    f"checked selection {fmt_exact(common['max_L_CC'])}; "
                    f"worst delta {fmt_exact(common['min_delta'])}.", "",
                    "Both selectors keep every tied leader with equal weight. All test scores are checked scores. "
                    f"Loss is in tasks out of {common['n_tasks']}; pairs reuse executions and are not independent samples.", "",
                    "| Select on | Evaluate on | Original selected set | Checked selected set | L_OC | L_CC | Delta |",
                    "|---|---|---|---|---:|---:|---:|"])
        for r in common["rows"]:
            out.append(f"| {r['select_run']} | {r['evaluate_run']} | {', '.join(r['original_selected_systems'])} | "
                       f"{', '.join(r['checked_selected_systems'])} | {fmt_exact(r['L_OC'])} | "
                       f"{fmt_exact(r['L_CC'])} | {fmt_exact(r['delta'])} |")
    out.append("")
    changed = [r["run"] for r in result["runs"] if r["leader_set_changed"]]
    out.append("Correction changed the leader set on: " + (", ".join(changed) if changed else "none of the runs") + ".")
    out.extend(["", "| Run | Original leaders | Checked leaders |", "|---|---|---|"])
    for r in result["runs"]:
        out.append(f"| {r['run']} | {', '.join(r['original_leaders'])} | {', '.join(r['checked_leaders'])} |")
    out.extend(["", "Pairwise margins in tasks, always A minus B: checked margin = original margin - differential net revoked credit. Net revoked credit is revocations minus promotions.",
                "", "| Run | A vs B | Original margin | Differential revoked credit | Checked margin |",
                "|---|---|---:|---:|---:|"])
    for p in result["pairs"]:
        for r in p["rows"]:
            out.append(f"| {r['run']} | {p['A']} vs {p['B']} | {fmt_signed(r['original_margin'])} | "
                       f"{fmt_signed(r['differential_revoked_credit'])} | {fmt_signed(r['checked_margin'])} |")
    loss = result["selection_loss"]
    out.extend(["", "Descriptive loss within each scoring rule: select the complete leader set on i, "
                "average its scores equally on j, then subtract from j's best score. "
                f"Each scoring rule uses its own leaders and scores; {result['n_tasks']} tasks per system per run. "
                "Their difference changes both selection and evaluation scores; the common-target table above isolates selection."])
    if loss["status"] == "unmeasured":
        out.append("Unmeasured: one run, 0 ordered i != j pairs. Loss is not estimated.")
    else:
        out.extend([f"Mean loss over {loss['ordered_run_pairs']} ordered i != j pairs: "
                    f"original {fmt_exact(loss['original']['mean_loss'])}, "
                    f"checked {fmt_exact(loss['checked']['mean_loss'])}.", "",
                    "| Scores | Select on | Evaluate on | Selected systems (equal weight) | Best on j | Selected mean on j | Loss |",
                    "|---|---|---|---|---:|---:|---:|"])
        for score in ("original", "checked"):
            for r in loss[score]["rows"]:
                out.append(f"| {score} | {r['select_run']} | {r['evaluate_run']} | "
                           f"{', '.join(r['selected_systems'])} | {r['evaluation_best']} | "
                           f"{fmt_exact(r['selected_mean'])} | {fmt_exact(r['loss'])} |")
    bidirectional = result.get("corrections", {}).get("mode") == "bidirectional"
    out.extend(["", "Per-system totals (no_output stays fixed at zero in both files):", "",
                "| Run | System | Original | Checked | Revoked |" + (" Promoted |" if bidirectional else "") + " no_output |",
                "|---|---|---:|---:|---:|" + ("---:|" if bidirectional else "") + "---:|"])
    for r in result["runs"]:
        for s, t in r["systems"].items():
            out.append(f"| {r['run']} | {s} | {t['original']} | {t['checked']} | {t['revoked']} | "
                       + (f"{t['promoted']} | " if bidirectional else "") + f"{t['no_output']} |")
    if "gates" in result:
        out.extend(["", "Selector gates using source scores only:", "",
                    "| Policy | Transfers | Adopted | W/T/L adopted | Total G | Mean regret | Forgone gain |",
                    "|---|---:|---:|---|---:|---:|---:|"])
        for name, item in result["gates"]["policies"].items():
            regret = fmt_exact(item["mean_regret"]) if item["mean_regret"] else "unmeasured"
            out.append(f"| {name} | {item['transfers']} | {item['adopted_changes']} | "
                       f"{'/'.join(map(str, item['W_T_L']))} | {fmt_exact(item['total_gain'])} | "
                       f"{regret} | {fmt_exact(item['forgone_positive_gain'])} |")
    if "conditioned_null" in result:
        item = result["conditioned_null"]
        out.extend(["", f"Within-task conditioned random {item['direction']}: {item['draws']} draws, "
                    f"seed {item['seed']}, observed G {fmt_exact(item['observed_mean_gain'])}, "
                    f"null mean {fmt_exact(item['null_mean_gain'])}, add-one p {item['p_add_one']}; "
                    f"{item['status']}. Target scores stay fixed."])
    if "corrections" in result:
        c = result["corrections"]
        out.extend(["", f"Corrections: {c['cells']} cells, {c['revoked']} revoked, {c['promoted']} promoted, "
                    f"{c['no_output']} fixed no_output cells."])
    return "\n".join(out) + "\n"


def render_markdown(result):
    out = []
    if result["table"]:
        out.append(f"## rerun-check: {result['table']}")
        out.append("")
    for s, info in result["systems"].items():
        spread = max(info["passes_per_run"]) - min(info["passes_per_run"])
        out.append(f"- {s}: {len(info['runs'])} run(s), {info['n_tasks']} tasks, passes per run "
                   f"{', '.join(str(p) for p in info['passes_per_run'])}"
                   + (f", own re-execution spread {spread}" if len(info["runs"]) >= 2 else ""))
    out.append("")
    if not result["pairs"]:
        out.append("One system only: a comparison needs two. Give a second file, or a CSV with two systems.")
        return "\n".join(out) + "\n"
    out.append("| # | A vs B | Runs (A, B; pairing) | Gap | Numerator per run | k per run | Movement | Inside | Zone | Movement over all pairings |")
    out.append("|---:|---|---|---:|---|---|---:|---:|---|---|")
    for i, p in enumerate(result["pairs"], start=1):
        ap = p["all_pairings"]
        if ap is None:
            allp = "-"
        elif not ap["enumerated"]:
            allp = f"max {ap['max']}, min and median not enumerated (n={ap['n']:,})"
        else:
            allp = f"{ap['min']}-{ap['max']} (median {ap['median']:g}), n={ap['n']:,}"
        out.append("| {} | {} vs {} | {}, {}; {} | {} | {} | {} | {} | {} | {} | {} |".format(
            i, p["A"], p["B"], p["runs_a"], p["runs_b"], p["pairing"], fmt_gap(p["gap"]),
            ", ".join(fmt_signed(r["numerator"]) for r in p["rows"]),
            ", ".join(fmt_k(r["k"]) for r in p["rows"]),
            "-" if p["movement"] is None else p["movement"],
            "-" if p["movement"] is None else f"{p['inside']}/{p['n_paired']}",
            p["zone"], allp))
    L = result["leaders"]
    if L is not None:
        out.append("")
        if L["note"]:
            out.append(f"Leader per run: {L['note']}.")
        else:
            out.append("Leader per run (equal weight; k = fewest flips that change the leader set):")
            out.append("")
            out.append("| Run | Passes | Leader | Margin | k |")
            out.append("|---|---|---|---:|---:|")
            for r in L["runs"]:
                out.append("| {} | {} | {} | {} | {} |".format(
                    r["run"], ", ".join(f"{s} {t}" for s, t in r["totals"].items()), ", ".join(r["leaders"]),
                    r["margin"], fmt_k(r["k"])))
            out.append("")
            out.append("Leader set changed across runs: {}.".format("yes" if L["leader_set_changed_across_runs"] else "no"))
            extra = {s: v for s, v in L["runs_not_shared"].items() if v}
            if extra:
                out.append("Runs not shared by every system, left out of this table: " +
                           "; ".join(f"{s}: {', '.join(v)}" for s, v in extra.items()) + ".")
    return "\n".join(out) + "\n"


def plot(results, path):
    """Fragility k against re-execution movement, one square per paired run; the diagonal is k = movement."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.lines import Line2D
        from matplotlib.ticker import MaxNLocator
    except ImportError:
        raise InputError("--png needs matplotlib (pip install matplotlib); the table above is complete without it")
    INK, INK2, MUTED, GRID, AXIS, SURFACE = "#0b0b0b", "#52514e", "#898781", "#e1e0d9", "#c3c2b7", "#ffffff"
    pts = []
    for res in results:
        for p in res["pairs"]:
            if p["movement"] is None:
                continue
            label = f"{p['A']} vs {p['B']}" + (f" ({res['table']})" if len(results) > 1 and res["table"] else "")
            for j, r in enumerate(p["rows"]):
                if r["k"] is not None:
                    pts.append((label, j, len(p["rows"]), r["k"], p["movement"]))
    if not pts:
        raise InputError("--png: no pair has a measured movement (every side ran once), nothing to plot")
    lim = max(max(k for *_, k, _ in pts), max(m for *_, m in pts)) + 1.5
    fig = plt.figure(figsize=(4.2, 3.5))
    fig.patch.set_facecolor(SURFACE)
    ax = fig.add_axes([0.14, 0.12, 0.83, 0.78])
    ax.set_facecolor(SURFACE)
    ax.grid(color=GRID, linewidth=0.5, zorder=0)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(AXIS)
        ax.spines[side].set_linewidth(0.6)
    ax.tick_params(length=0, colors=INK2, labelsize=7)
    ax.plot([0, lim], [0, lim], color=INK2, linewidth=0.7, zorder=1)
    ax.text(lim * 0.84, lim * 0.84 + 0.2, "k = movement", ha="right", va="bottom", fontsize=6.5, color=INK2, rotation=45)
    labels, anchors = [], {}
    for label, j, n, k, m in pts:
        dy = (j - (n - 1) / 2) * 0.13
        ax.plot([k], [m + dy], marker="s", markersize=4, markerfacecolor=INK if j == 0 else MUTED,
                markeredgecolor=SURFACE, markeredgewidth=0.5, linestyle="none", zorder=3)
        if label not in labels:
            labels.append(label)
    for label in labels:
        own = [(k, m) for lb, _, _, k, m in pts if lb == label]
        x, y = max(k for k, _ in own), own[0][1]
        used = anchors.get((x, y), 0)
        anchors[x, y] = used + 1
        ax.text(x + 0.15, y - 0.4 * used, label if len(labels) <= 8 else f"#{labels.index(label) + 1}",
                fontsize=5.5, color=INK2, ha="left", va="center")
    ax.set_xlim(0, lim)
    ax.set_ylim(-0.5, lim)
    ax.xaxis.set_major_locator(MaxNLocator(integer=True))
    ax.yaxis.set_major_locator(MaxNLocator(integer=True))
    ax.set_xlabel("fragility k, fewest verdict changes", fontsize=7, color=INK2)
    ax.set_ylabel("re-execution movement of the numerator", fontsize=7, color=INK2)
    handles = [Line2D([], [], marker="s", linestyle="none", markersize=4, markerfacecolor=INK, markeredgecolor=SURFACE,
                      label="first paired run"),
               Line2D([], [], marker="s", linestyle="none", markersize=4, markerfacecolor=MUTED, markeredgecolor=SURFACE,
                      label="later paired runs"),
               Line2D([], [], color=INK2, linewidth=0.7, label="above the line: inside the movement")]
    fig.legend(handles=handles, loc="upper center", bbox_to_anchor=(0.5, 1.0), ncol=3, frameon=False, fontsize=6,
               handletextpad=0.4, columnspacing=1.0, borderaxespad=0.2)
    fig.savefig(path, dpi=300)
    plt.close(fig)
    return labels


# ----------------------------------------------------------------------------- command line
def main(argv=None):
    ap = argparse.ArgumentParser(prog="rerun-check", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="\n\n".join(__doc__.split("\n\n")[1:]))
    ap.add_argument("csv", nargs="?", help="verdict table with columns run, task, system, pass")
    ap.add_argument("--corrected", metavar="CSV", help="compare this pass-revocation table with the original CSV")
    ap.add_argument("--correction-mode", choices=("revocations", "bidirectional"), default="revocations",
                    help="bidirectional explicitly allows fail-to-pass corrections; no_output stays fixed")
    ap.add_argument("--gate-table", action="store_true", help="compare Original, Unconditional, Raw Margin, 1-SE and 2-SE")
    ap.add_argument("--raw-margin", type=float, default=1, help="fixed source raw task margin, default 1")
    ap.add_argument("--null-draws", type=int, default=0, help="within-task conditioned random correction draws")
    ap.add_argument("--null-seed", type=int, default=0)
    ap.add_argument("--null-direction", choices=("removal", "promotion", "bidirectional"), default="removal")
    ap.add_argument("--tau-bench", nargs="+", metavar="FILE", help="tau-bench trajectory files, one per model ([name=]path)")
    ap.add_argument("--tau2-bench", nargs="+", metavar="PATH", help="tau2-bench results files or a directory of them ([name=]path)")
    ap.add_argument("--pair", nargs=2, action="append", metavar=("A", "B"), help="compare A minus B (repeatable); default: every pair, higher mean first (name order with --corrected)")
    ap.add_argument("--png", metavar="PATH", help="scatter of k against movement (matplotlib)")
    ap.add_argument("--json", metavar="PATH", help="write every number to a JSON file")
    args = ap.parse_args(argv)
    modes = [m for m in (args.csv, args.tau_bench, args.tau2_bench) if m]
    if len(modes) != 1:
        ap.error("give exactly one input: a CSV, --tau-bench files, or --tau2-bench files")
    if args.corrected and (not args.csv or args.png):
        ap.error("--corrected requires an original CSV; --png is for single-input fragility reports")
    if not args.corrected and (args.gate_table or args.null_draws or args.correction_mode != "revocations"):
        ap.error("correction, gate and null options require --corrected")
    if args.null_draws < 0:
        ap.error("--null-draws must be nonnegative")
    try:
        if args.csv:
            tables = [load_csv(args.csv)]
        elif args.tau_bench:
            tables = [load_tau_bench(args.tau_bench)]
        else:
            tables = list(load_tau2_bench(args.tau2_bench).values())
        pairs = [tuple(p) for p in args.pair] if args.pair else None
        if args.corrected:
            results = [analyse_correction(tables[0], load_csv(args.corrected), pairs, args.correction_mode,
                       args.gate_table, args.raw_margin, args.null_draws, args.null_seed, args.null_direction)]
            text = render_correction_markdown(results[0])
        else:
            results = [analyse(t, pairs) for t in tables]
            text = "\n".join(render_markdown(r) for r in results)
        sys.stdout.write(text)
        if args.png:
            labels = plot(results, args.png)
            if len(labels) > 8:
                sys.stdout.write("\nPNG labels: " + "; ".join(f"#{i + 1} {lb}" for i, lb in enumerate(labels)) + "\n")
            sys.stdout.write(f"\nwrote {args.png}\n")
        if args.json:
            Path(args.json).write_text(json.dumps(results, indent=2) + "\n")
            sys.stdout.write(f"wrote {args.json}\n")
    except InputError as e:
        sys.stderr.write(f"rerun-check: {e}\n")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
