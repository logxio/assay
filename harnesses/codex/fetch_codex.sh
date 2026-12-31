#!/bin/sh
# Fetch the Codex CLI at a pinned version into external/codex-cli, which is git-ignored.
# This is the platform package `npm i -g @openai/codex` resolves to, unpacked as published, with the native
# binary at vendor/<target>/bin/codex where the npm launcher looks for it. The tarball is checked against the
# sha512 integrity the npm registry publishes for this version before unpacking; a different version already
# unpacked there is replaced. The version is pinned here only; the adapter reads it back from the binary.
# The binary is not run here: without CODEX_HOME set, every Codex start creates ~/.codex/tmp/arg0.
set -e
cd "$(dirname "$0")/../.."
VERSION="${CODEX_VERSION:-0.154.0}"
PLATFORM="${CODEX_PLATFORM:-darwin-arm64}"
INTEGRITY="${CODEX_INTEGRITY:-sha512-HP/vJCH/t2hB9Kg6hotN9UglClJ6/z584fal5lEP14C9gNAgAQS4/kTQC7l5V+BA3TqwDPwINSjul28cX8AYXg==}"
case "$PLATFORM" in
  darwin-arm64) TARGET=aarch64-apple-darwin ;;
  darwin-x64) TARGET=x86_64-apple-darwin ;;
  linux-arm64) TARGET=aarch64-unknown-linux-musl ;;
  linux-x64) TARGET=x86_64-unknown-linux-musl ;;
  *) echo "unsupported platform $PLATFORM" >&2; exit 1 ;;
esac
DEST="external/codex-cli"
if ! grep -q "\"version\": \"$VERSION\"" "$DEST/vendor/$TARGET/codex-package.json" 2>/dev/null; then
  mkdir -p external
  TGZ="external/.codex-$VERSION-$PLATFORM.tgz"
  trap 'rm -f "$TGZ"' EXIT
  curl -fsSL "https://registry.npmjs.org/@openai/codex/-/codex-$VERSION-$PLATFORM.tgz" -o "$TGZ"
  GOT="sha512-$(openssl dgst -sha512 -binary "$TGZ" | openssl base64 -A)"
  if [ "$GOT" != "$INTEGRITY" ]; then
    echo "integrity mismatch for codex $VERSION-$PLATFORM: got $GOT" >&2
    exit 1
  fi
  rm -rf "$DEST"
  mkdir -p "$DEST"
  tar -xzf "$TGZ" -C "$DEST" --strip-components 1
fi
echo "codex $VERSION-$PLATFORM at $DEST/vendor/$TARGET/bin/codex"
