#!/bin/sh
# Fetch Terminal-Bench 2.0 (harbor-framework/terminal-bench-2, Apache-2.0) at a pinned commit into external/,
# which is git-ignored. The pinned commit carries the 2.1 task fixes. Tasks run through Harbor from this checkout;
# the audited subset and the reason for each task are in tasks/external/terminal-bench-2.selection.json.
set -e
cd "$(dirname "$0")/.."
COMMIT="${TERMINAL_BENCH_COMMIT:-2fd12b88aafdd04a52c298e3940bcb189f9766d6}"
DEST="external/terminal-bench-2"
if [ ! -d "$DEST/.git" ]; then
  mkdir -p external
  git clone -q https://github.com/harbor-framework/terminal-bench-2.git "$DEST"
fi
cd "$DEST"
git fetch -q origin
git checkout -q "$COMMIT"
echo "terminal-bench-2 at $(git rev-parse HEAD) in $DEST ($(ls -d */ | wc -l | tr -d ' ') tasks)"
