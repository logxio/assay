#!/bin/sh
# Build the pinned mini-SWE-agent environment at external/mini-swe-agent/venv (git-ignored). Every version lives in
# requirements.txt next to this file; upgrading mini-SWE-agent or LiteLLM means regenerating that file.
set -e
cd "$(dirname "$0")/../.."
PYTHON="${PYTHON:-python3.13}"
VENV=external/mini-swe-agent/venv
[ -x "$VENV/bin/python" ] || "$PYTHON" -m venv "$VENV"
PIP_DISABLE_PIP_VERSION_CHECK=1 "$VENV/bin/python" -m pip install --no-cache-dir --quiet -r harnesses/mini-swe-agent/requirements.txt
"$VENV/bin/python" -c "import importlib.metadata as m, platform; print('mini-swe-agent', m.version('mini-swe-agent'), 'litellm', m.version('litellm'), 'python', platform.python_version())"
