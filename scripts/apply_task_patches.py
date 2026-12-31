#!/usr/bin/env python3
"""Apply (or restore) the audit's prompt patches on the fetched Harness-Bench prompts.

    python3 scripts/apply_task_patches.py            # append each patch to its prompt file (idempotent)
    python3 scripts/apply_task_patches.py --restore  # remove the appended blocks
    python3 scripts/apply_task_patches.py --check     # report which prompts are patched

Each patch in tasks/external/harness-bench.prompt-patches.json states an output format, vocabulary, structure or
rubric that the oracle checks but the upstream prompt never states. Only the prompt file changes; fixtures, ground
truth and oracle files are never touched, and the original prompt is also recoverable with
`git -C external/harness-bench checkout -- tasks`. Run this after scripts/fetch_harness_bench.sh.
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HB = os.path.join(ROOT, "external", "harness-bench")
PATCHES = os.path.join(ROOT, "tasks", "external", "harness-bench.prompt-patches.json")


def _block(marker, text):
    return "\n\n%s\n%s\n" % (marker, text.strip())


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--restore", action="store_true", help="remove appended patch blocks")
    ap.add_argument("--check", action="store_true", help="only report patched/clean state")
    ap.add_argument("--patches", default=PATCHES)
    args = ap.parse_args(argv)
    if not os.path.isdir(os.path.join(HB, "tasks")):
        print("external/harness-bench missing: run scripts/fetch_harness_bench.sh first", file=sys.stderr)
        return 2
    with open(args.patches, encoding="utf-8") as f:
        data = json.load(f)
    marker = data["marker"]
    changed = 0
    for p in data["patches"]:
        path = os.path.join(HB, "tasks", p["id"], p["prompt_file"])
        if not os.path.isfile(path):
            print("missing prompt: %s" % path, file=sys.stderr)
            return 2
        with open(path, encoding="utf-8") as f:
            text = f.read()
        patched = marker in text
        if args.check:
            print("%-8s %s" % ("patched" if patched else "clean", p["id"]))
            continue
        if args.restore:
            if patched:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text[: text.index(marker)].rstrip() + "\n")
                changed += 1
        elif not patched:
            with open(path, "w", encoding="utf-8") as f:
                f.write(text.rstrip() + _block(marker, p["patch_text"]))
            changed += 1
    if not args.check:
        print("%s %d prompt file(s) at %s" % ("restored" if args.restore else "patched", changed, data["commit"][:12]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
