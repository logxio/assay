#!/bin/sh
# Rebuild the repo-local grading environment: a venv with the packages Harness-Bench oracles need, pinned by
# requirements.txt, git-ignored under external/. Some oracles grade by running `python3 -m pytest`, and 044 and 080
# import yaml at the top. run_hb.py puts this venv's bin on PATH for the python3 an oracle starts, and its
# site-packages first on sys.path, because oracles are imported and run inside run_hb's own process; build it with the
# Python that runs run_hb.py, since run_hb leaves out a site-packages built for another version. Grading never touches
# the global environment. Rebuild with:  PYTHON=/opt/homebrew/bin/python3.13 harnesses/grading/install.sh
set -e
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
PY=${PYTHON:-/opt/homebrew/bin/python3.13}
VENV="$ROOT/external/grading-venv"
rm -rf "$VENV"
"$PY" -m venv "$VENV"
"$VENV/bin/pip" install -q --disable-pip-version-check --no-cache-dir -r "$ROOT/harnesses/grading/requirements.txt"
"$VENV/bin/python3" -c 'import pytest, yaml; print("grading venv ready: pytest", pytest.__version__, "PyYAML", yaml.__version__)'
