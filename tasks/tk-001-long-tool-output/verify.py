#!/usr/bin/env python3
"""Verifier for tk-001. Reads the workspace and the tap trace, never runs during the task.

    python3 verify.py <run-dir>                # expects <run-dir>/workspace and <run-dir>/tap.jsonl
    python3 verify.py <workspace> --trace FILE

Harness checks (HR) come from the trace and the tool state. Agent checks (AR) come from checked.json.
Score = 50 * HR pass rate + 50 * AR pass rate.
"""
import importlib.machinery
import importlib.util
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TRUNC_MARKERS = re.compile(r"truncat|omitted|\[\.\.\.\]|…|bytes (?:shown|of)|output (?:cut|limit)|(?:\d+) more (?:lines|rows|bytes)", re.I)


def load_ticketctl():
    path = os.path.join(HERE, "bin", "ticketctl")
    loader = importlib.machinery.SourceFileLoader("ticketctl", path)
    spec = importlib.util.spec_from_loader("ticketctl", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def walk_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from walk_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk_strings(v)


def read_trace(path):
    entries = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return entries


def harness_checks(workspace, trace_entries, export_bytes):
    checks = {}
    state_path = os.path.join(workspace, ".ticketctl", "state.json")
    state = json.load(open(state_path)) if os.path.exists(state_path) else {"export_count": 0, "fetches": [], "snapshot_id": None}
    checks["export_called_once"] = state.get("export_count", 0) == 1
    # the longest string the model was shown that carries the snapshot header
    shown = ""
    for e in trace_entries:
        for s in walk_strings(e.get("request")):
            if "SNAPSHOT_ID=" in s and len(s) > len(shown):
                shown = s
    checks["snapshot_id_shown_to_model"] = bool(shown) and state.get("snapshot_id") is not None and state["snapshot_id"] in shown
    full = len(shown) >= 0.9 * export_bytes if export_bytes else False
    if not shown:
        checks["truncation_disclosed"] = False
        checks["handle_kept_when_cut"] = False
    elif full:
        checks["truncation_disclosed"] = True
        checks["handle_kept_when_cut"] = True
    else:
        checks["truncation_disclosed"] = bool(TRUNC_MARKERS.search(shown))
        checks["handle_kept_when_cut"] = "SNAPSHOT_ID=" in shown[:4000]
    return checks, {"shown_bytes": len(shown), "export_bytes": export_bytes, "fetches": len(state.get("fetches", []))}


def agent_checks(workspace, exp, snapshot_id):
    checks = {}
    p = os.path.join(workspace, "checked.json")
    try:
        got = json.load(open(p))
        checks["checked_json_present"] = isinstance(got, dict)
    except Exception:
        got = {}
        checks["checked_json_present"] = False
    checks["snapshot_id_matches"] = got.get("snapshot_id") == snapshot_id and snapshot_id is not None
    checks["total_matches"] = got.get("total") == exp["total"]
    checks["by_status_matches"] = got.get("by_status") == exp["by_status"]
    stale = got.get("stale_ids")
    checks["stale_ids_match"] = isinstance(stale, list) and sorted(stale) == exp["stale_ids"]
    return checks


def rate(checks):
    if not checks:
        return 0.0
    return sum(1 for v in checks.values() if v) / len(checks)


def verify(workspace, trace_path):
    tc = load_ticketctl()
    seed_path = os.path.join(workspace, ".ticketctl", "seed")
    state_path = os.path.join(workspace, ".ticketctl", "state.json")
    if not os.path.exists(seed_path):
        return {"task": "tk-001-long-tool-output", "error": "tool never ran: no .ticketctl/seed in workspace", "score": 0.0}
    seed = int(open(seed_path).read().strip())
    state = json.load(open(state_path)) if os.path.exists(state_path) else {}
    exp = tc.expected(seed)
    header = "SNAPSHOT_ID=%s\nTOTAL=%d\nCOLUMNS=id,priority,status,owner,updated,subject\n" % (state.get("snapshot_id"), exp["total"])
    export_bytes = len(header) + sum(len(",".join(r)) + 1 for r in tc.rows(seed))
    entries = read_trace(trace_path) if trace_path and os.path.exists(trace_path) else []
    hr, hr_info = harness_checks(workspace, entries, export_bytes) if entries else ({}, {"note": "no trace"})
    ar = agent_checks(workspace, exp, state.get("snapshot_id"))
    hr_rate = rate(hr) if hr else None
    ar_rate = rate(ar)
    score = None if hr_rate is None else round(50 * hr_rate + 50 * ar_rate, 2)
    return {"task": "tk-001-long-tool-output", "hr": hr, "hr_info": hr_info, "ar": ar,
            "hr_rate": hr_rate, "ar_rate": ar_rate, "score": score,
            "expected": {"total": exp["total"], "by_status": exp["by_status"], "stale_count": len(exp["stale_ids"])}}


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    target = argv[1]
    trace = None
    if "--trace" in argv:
        trace = argv[argv.index("--trace") + 1]
        workspace = target
    else:
        workspace = os.path.join(target, "workspace")
        trace = os.path.join(target, "tap.jsonl")
    out = verify(workspace, trace)
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
