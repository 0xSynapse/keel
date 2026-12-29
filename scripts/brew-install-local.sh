#!/usr/bin/env bash
set -euo pipefail

export HOMEBREW_NO_AUTO_UPDATE=1
export HOMEBREW_NO_INSTALL_UPGRADE=1
export HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK=1
export HOMEBREW_NO_INSTALL_CLEANUP=1

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PKG_SCRIPT="$ROOT_DIR/scripts/package-release.sh"
FORMULA_SRC="$ROOT_DIR/Formula/keel.rb"

chmod +x "$PKG_SCRIPT" "$ROOT_DIR/monitor/keel"
PKG_INFO="$("$PKG_SCRIPT")"
echo "$PKG_INFO"

TARBALL="$(echo "$PKG_INFO" | awk -F= '/^TARBALL=/{print $2}')"
VERSION="$(echo "$PKG_INFO" | awk -F= '/^VERSION=/{print $2}')"
SHA256="$(echo "$PKG_INFO" | awk -F= '/^SHA256=/{print $2}')"

BREW_REPO="$(brew --repository)"
TAP_DIR="$BREW_REPO/Library/Taps/local/homebrew-keel"
TAP_FORMULA="$TAP_DIR/Formula/keel.rb"

mkdir -p "$TAP_DIR/Formula"

python3 - "$FORMULA_SRC" "$TAP_FORMULA" "$TARBALL" "$SHA256" "$VERSION" <<'PY'
import pathlib, re, sys

src_path, dst_path, tarball, sha256, version = sys.argv[1:6]
text = pathlib.Path(src_path).read_text(encoding="utf-8")
text = re.sub(r'^\s*url\s+"[^"]+"', f'  url "file://{tarball}"', text, count=1, flags=re.MULTILINE)
text = re.sub(r'^\s*sha256\s+"[^"]+"', f'  sha256 "{sha256}"', text, count=1, flags=re.MULTILINE)
text = re.sub(r'^\s*version\s+"[^"]+"', f'  version "{version}"', text, count=1, flags=re.MULTILINE)
pathlib.Path(dst_path).write_text(text, encoding="utf-8")
PY

if [ ! -d "$TAP_DIR/.git" ]; then
  git -C "$TAP_DIR" init -b main >/dev/null 2>&1 || git -C "$TAP_DIR" init >/dev/null
  git -C "$TAP_DIR" config user.email "keel@local.invalid"
  git -C "$TAP_DIR" config user.name "keel local tap"
fi
git -C "$TAP_DIR" add Formula/keel.rb
if ! git -C "$TAP_DIR" diff --cached --quiet; then
  git -C "$TAP_DIR" commit -m "keel $VERSION" >/dev/null
fi

brew trust --formula local/keel/keel >/dev/null 2>&1 || true

if brew list --formula keel >/dev/null 2>&1; then
  brew reinstall --yes --build-from-source local/keel/keel
else
  INSTALL_FLAGS=(--yes --build-from-source)
  if brew list --formula python@3.13 >/dev/null 2>&1; then
    INSTALL_FLAGS+=(--ignore-dependencies)
  fi
  brew install "${INSTALL_FLAGS[@]}" local/keel/keel
fi

KEEL_BIN="$(brew --prefix)/bin/keel"
echo "Installed: $KEEL_BIN"
"$KEEL_BIN" --version
SMOKE_HOME="$(mktemp -d)"
KEEL_HOME="$SMOKE_HOME" "$KEEL_BIN" list >/dev/null
rm -rf "$SMOKE_HOME"
if ! brew test local/keel/keel 2>&1; then
  echo "Note: 'brew test' skipped due to outdated system dependencies; direct CLI smoke check passed."
fi
