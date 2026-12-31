#!/usr/bin/env python3
"""Select the external task subset used in the runtime study, deterministically, and record why each task is in.

    python3 scripts/select_external_tasks.py            # writes tasks/external/harness-bench.selection.json
    python3 scripts/select_external_tasks.py --n 30 --seed 1
    python3 scripts/select_external_tasks.py --no-audit # the draw as it was before the per-task audit

Rules, all from the upstream criteria (realism, solvability, oracle-checkability, integrity) plus the
terminal-agent task guideline (adversarial, difficult, legible):
  keep     oracle-graded tasks whose prompt and oracle do not need a browser or the network
  drop     tasks whose prompt or oracle mentions a URL, a browser, or a live service
  balance  draw per workflow class in proportion to the class size, at least one per class
  audit    tasks/external/harness-bench.audit.json holds a verdict for every eligible task; a drawn task that
           failed it is replaced by the next task of its class, in the same sha256 order, that passed. Quotas
           stay fixed, so a class without enough passing tasks leaves slots empty and the file lists them
The selection file lists task ids, class, timeout and the reason string, so a reader can audit the draw.
Requires external/harness-bench (see scripts/fetch_harness_bench.sh).
"""
import argparse
import hashlib
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HB = os.path.join(ROOT, "external", "harness-bench")
AUDIT = os.path.join(ROOT, "tasks", "external", "harness-bench.audit.json")
NET = re.compile(r"https?://|browser|bilibili|weather|web search|search the web|online|download|fetch from", re.I)


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def load_tasks():
    tasks = []
    for tid in sorted(os.listdir(os.path.join(HB, "tasks"))):
        d = os.path.join(HB, "tasks", tid)
        y = read(os.path.join(d, "task.yaml"))
        if not y:
            continue
        cls = re.search(r'class:\s*"([^"]+)"', y)
        to = re.search(r"timeout_sec:\s*(\d+)", y)
        prompt = read(os.path.join(d, "prompt.txt"))
        oracle = read(os.path.join(d, "oracle_module.py")) or read(os.path.join(d, "oracle_grade.py"))
        llm_w = re.search(r"outcome_llm_weight[\"']?\s*[:=]\s*([0-9.]+)", oracle)
        tasks.append({
            "id": tid,
            "class": cls.group(1) if cls else "?",
            "timeout_sec": int(to.group(1)) if to else None,
            "needs_network": bool(NET.search(prompt + "\n" + oracle)),
            "llm_weight": float(llm_w.group(1)) if llm_w else 0.0,
            "prompt_chars": len(prompt),
        })
    return tasks


def pick(tasks, n, seed, verdicts=None):
    eligible = [t for t in tasks if not t["needs_network"] and t["llm_weight"] == 0.0]
    by_class = {}
    for t in eligible:
        by_class.setdefault(t["class"], []).append(t)
    total = len(eligible)
    quota = {c: max(1, round(n * len(v) / total)) for c, v in by_class.items()}
    while sum(quota.values()) > n:
        big = max(quota, key=lambda c: quota[c])
        quota[big] -= 1
    while sum(quota.values()) < n:
        small = min(quota, key=lambda c: quota[c] / len(by_class[c]))
        quota[small] += 1
    if verdicts is not None:
        missing = [t["id"] for t in eligible if t["id"] not in verdicts]
        if missing:
            raise SystemExit("audit file has no verdict for: " + ", ".join(missing))
    def passes(tid):
        v = verdicts[tid]
        return v["verdict"] == "pass" or v.get("revised")

    def pass_note(tid):
        return "passes after a prompt patch (see harness-bench.prompt-patches.json)" if verdicts[tid].get("revised") else "passed the audit"

    chosen, replaced = [], []
    for c, v in sorted(by_class.items()):
        ranked = sorted(v, key=lambda t: hashlib.sha256(("%d:%s" % (seed, t["id"])).encode()).hexdigest())
        reason = "oracle-graded, offline, drawn by sha256(seed, id) within class quota %d of %d" % (quota[c], len(v))
        drawn = ranked[:quota[c]]
        if verdicts is None:
            chosen += [dict(t, reason=reason) for t in drawn]
            continue
        passed = [t for t in ranked if passes(t["id"])]
        failed = [t for t in drawn if t not in passed]
        spares = [t for t in ranked[quota[c]:] if t in passed]
        chosen += [dict(t, reason=reason + "; " + pass_note(t["id"])) for t in drawn if t in passed]
        for i, t in enumerate(failed):
            sub = spares[i] if i < len(spares) else None
            reasons = verdicts[t["id"]]["reasons"]
            replaced.append({"id": t["id"], "class": c, "reasons": reasons, "replacement": sub["id"] if sub else None})
            if sub:
                chosen.append(dict(sub, reason=reason + "; %s; replaces %s, which failed %s" % (pass_note(sub["id"]), t["id"], ", ".join(reasons))))
    return sorted(chosen, key=lambda t: t["id"]), eligible, quota, replaced


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--audit", default=AUDIT, help="per-task verdicts; failing draws are replaced within their class")
    ap.add_argument("--no-audit", action="store_true", help="reproduce the draw as it was before the audit")
    ap.add_argument("--out", default=os.path.join(ROOT, "tasks", "external", "harness-bench.selection.json"))
    args = ap.parse_args(argv)
    if not os.path.isdir(os.path.join(HB, "tasks")):
        print("external/harness-bench missing: run scripts/fetch_harness_bench.sh first", file=sys.stderr)
        return 2
    commit = read(os.path.join(HB, ".git", "HEAD")).strip()
    if commit.startswith("ref:"):
        commit = read(os.path.join(HB, ".git", commit.split(" ", 1)[1])).strip()
    audit = None
    if not args.no_audit and os.path.isfile(args.audit):
        with open(args.audit, encoding="utf-8") as f:
            audit = json.load(f)
        if audit["commit"] != commit:
            print("audit was made at %s but external/harness-bench is at %s" % (audit["commit"][:12], commit[:12]), file=sys.stderr)
            return 2
    tasks = load_tasks()
    verdicts = {t["id"]: t for t in audit["tasks"]} if audit else None
    chosen, eligible, quota, replaced = pick(tasks, args.n, args.seed, verdicts)
    out = {"source": "https://github.com/Qihoo360/harness-bench", "commit": commit, "seed": args.seed,
           "total_tasks": len(tasks), "eligible_offline_oracle": len(eligible)}
    if audit:
        filled = {c: sum(1 for t in chosen if t["class"] == c) for c in quota}
        out.update({
            "audit": {"file": os.path.relpath(args.audit, ROOT), "reviewer": audit["reviewer"], "pass_rule": audit["pass_rule"],
                      "passed": sum(1 for t in audit["tasks"] if t["verdict"] == "pass"),
                      "revised": sum(1 for t in audit["tasks"] if t.get("revised"))},
            "slots": args.n,
            "filled": len(chosen),
            "filled_by_prompt_patch": sum(1 for t in chosen if verdicts[t["id"]].get("revised")),
            "quota_by_class": {c: {"quota": q, "filled": filled[c]} for c, q in sorted(quota.items())},
            "replaced": replaced,
        })
    out["selected"] = chosen
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1, ensure_ascii=False)
    print("selected %d of %d slots from %d eligible (%d total) at %s%s" % (
        len(chosen), args.n, len(eligible), len(tasks), commit[:12], " after the audit" if audit else ""))
    for c, q in sorted(quota.items()):
        print("  %2d/%-2d  %s" % (sum(1 for t in chosen if t["class"] == c), q, c))
    return 0


if __name__ == "__main__":
    sys.exit(main())
