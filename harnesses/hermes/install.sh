#!/bin/sh
# Install Hermes Agent (NousResearch/hermes-agent) at a pinned release into git-ignored external/.
#
# This is the Python stage of the official installer (scripts/install.sh in the checkout): uv placed with
# UV_UNMANAGED_INSTALL, a venv, then `uv sync --extra all --locked` against upstream uv.lock with user uv
# config hidden. It leaves out the installer steps that write to the account (~/.hermes, the ~/.local/bin
# link, PATH lines in shell profiles, Node, Playwright, Browser Use and computer-use downloads, the setup
# wizard). The venv sits outside the source tree, as the upstream manual install asks. Python 3.11 to 3.13
# is supported upstream; this machine uses its one owned interpreter.
#
#   sh harnesses/hermes/install.sh      then run_hb.py --shell hermes finds external/hermes-runtime/venv/bin/hermes
set -e
# Inherited interpreter settings would shadow the checkout or pick another Python, as upstream warns.
unset PYTHONPATH PYTHONHOME VIRTUAL_ENV UV_PYTHON UV_PROJECT_ENVIRONMENT
cd "$(dirname "$0")/../.."
TAG="${HERMES_AGENT_TAG:-v2026.9.11}"
COMMIT="${HERMES_AGENT_COMMIT:-939e45c91d751fadd94dcd1b873ac3cb44846213}"
PYTHON="${HERMES_AGENT_PYTHON:-/opt/homebrew/bin/python3.13}"
SRC="$PWD/external/hermes-agent"
RT="$PWD/external/hermes-runtime"

if [ ! -d "$SRC/.git" ]; then
  git init -q "$SRC"
  git -C "$SRC" remote add origin https://github.com/NousResearch/hermes-agent.git
  # contributors/ holds paths that differ only in case, which a case-insensitive macOS volume cannot check out
  printf '/*\n!/contributors/\n' | git -C "$SRC" sparse-checkout set --no-cone --stdin
fi
git -C "$SRC" fetch -q --depth=1 origin "+refs/tags/$TAG:refs/tags/$TAG"
test "$(git -C "$SRC" rev-parse "refs/tags/$TAG^{commit}")" = "$COMMIT"
git -C "$SRC" checkout -q --detach "$COMMIT"

mkdir -p "$RT/bin"
if [ ! -x "$RT/bin/uv" ]; then
  curl -LsSf https://astral.sh/uv/install.sh -o "$RT/uv-installer.sh"
  UV_UNMANAGED_INSTALL="$RT/bin" sh "$RT/uv-installer.sh"
  rm -f "$RT/uv-installer.sh"
fi

export UV_CACHE_DIR="$RT/cache"
if [ ! -x "$RT/venv/bin/python" ]; then
  UV_NO_CONFIG=1 "$RT/bin/uv" venv "$RT/venv" --python "$PYTHON"
fi
# A locked sync needs the project's own [tool.uv] settings, so only user and system uv config is hidden.
mkdir -p "$RT/uv-config"
(cd "$SRC" && env -u UV_NO_CONFIG -u UV_CONFIG_FILE XDG_CONFIG_HOME="$RT/uv-config" XDG_CONFIG_DIRS="$RT/uv-config" \
  UV_PYTHON="$RT/venv/bin/python" UV_PROJECT_ENVIRONMENT="$RT/venv" "$RT/bin/uv" sync --extra all --locked)
rm -rf "$RT/cache" "$RT/uv-config"

# Any hermes invocation initializes a state directory; keep the probe's away from the account.
probe="$RT/probe-home"
mkdir -p "$probe"
version="$(HOME="$probe" HERMES_HOME="$probe/.hermes" "$RT/venv/bin/hermes" --version | head -n 1)"
rm -rf "$probe"
echo "$version at $COMMIT, executable $RT/venv/bin/hermes"
