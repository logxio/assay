#!/bin/sh
# Fetch Harness-Bench (Qihoo360/harness-bench) at a pinned commit into external/, which is git-ignored.
# The upstream repository carries no license file, so its tasks, fixtures and code are never copied into
# this repository; they are fetched at run time and cited by commit.
set -e
cd "$(dirname "$0")/.."
COMMIT="${HARNESS_BENCH_COMMIT:-1025086a446653702b80cfb48babbeec35db6b2c}"
DEST="external/harness-bench"
if [ ! -d "$DEST/.git" ]; then
  mkdir -p external
  git clone -q https://github.com/Qihoo360/harness-bench.git "$DEST"
fi
cd "$DEST"
git fetch -q origin
git checkout -q "$COMMIT"
echo "harness-bench at $(git rev-parse HEAD) in $DEST ($(ls tasks | wc -l | tr -d ' ') tasks)"
# Apply the audit's prompt patches (state output formats the oracle checks but the prompt omits); fixtures,
# ground truth and oracle files are untouched, and `scripts/apply_task_patches.py --restore` undoes them.
cd - >/dev/null
if [ -f tasks/external/harness-bench.prompt-patches.json ]; then
  python3 scripts/apply_task_patches.py || echo "prompt patches not applied (see scripts/apply_task_patches.py)"
fi
