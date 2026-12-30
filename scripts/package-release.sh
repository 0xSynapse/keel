#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="${1:-$(python3 -c "import sys; sys.path.insert(0, '$ROOT_DIR/monitor/engine'); from config import KEEL_VERSION; print(KEEL_VERSION)")}"
DIST_DIR="$ROOT_DIR/dist"
STAGE_ROOT="$(mktemp -d)"
PKG_DIR="$STAGE_ROOT/keel-$VERSION"
OUT_TAR="$DIST_DIR/keel-$VERSION.tar.gz"

cleanup() {
  rm -rf "$STAGE_ROOT"
}
trap cleanup EXIT

mkdir -p "$DIST_DIR" "$PKG_DIR/monitor/engine" "$PKG_DIR/monitor/service" "$PKG_DIR/monitor/server" "$PKG_DIR/monitor/evals/datasets" "$PKG_DIR/monitor/assets"

cp "$ROOT_DIR/monitor/cli.py" "$PKG_DIR/monitor/"
cp "$ROOT_DIR/monitor/fetch.py" "$PKG_DIR/monitor/"
cp "$ROOT_DIR/monitor/keel" "$PKG_DIR/monitor/"
cp "$ROOT_DIR/monitor/config.yaml" "$PKG_DIR/monitor/"
cp "$ROOT_DIR/monitor/FRAMEWORK.md" "$PKG_DIR/monitor/"
cp "$ROOT_DIR/monitor/RUNBOOK.md" "$PKG_DIR/monitor/"
for doc in pyproject.toml README.md HOMEBREW.md LICENSE CHANGELOG.md .env.example; do
  if [ -f "$ROOT_DIR/$doc" ]; then
    cp "$ROOT_DIR/$doc" "$PKG_DIR/"
  fi
done

cp "$ROOT_DIR"/monitor/engine/*.py "$PKG_DIR/monitor/engine/"
cp "$ROOT_DIR"/monitor/service/*.py "$PKG_DIR/monitor/service/"
cp "$ROOT_DIR"/monitor/server/*.py "$PKG_DIR/monitor/server/"
cp "$ROOT_DIR"/monitor/evals/*.py "$PKG_DIR/monitor/evals/"
cp "$ROOT_DIR"/monitor/evals/datasets/*.json "$PKG_DIR/monitor/evals/datasets/"
cp "$ROOT_DIR"/monitor/assets/*.json "$PKG_DIR/monitor/assets/"
if [ -d "$ROOT_DIR/skills" ]; then
  cp -R "$ROOT_DIR/skills" "$PKG_DIR/skills"
fi
if [ -d "$ROOT_DIR/.claude-plugin" ]; then
  cp -R "$ROOT_DIR/.claude-plugin" "$PKG_DIR/.claude-plugin"
fi

find "$PKG_DIR" \( -name "__pycache__" -o -name "*.pyc" -o -name ".DS_Store" -o -name "._*" \) -exec rm -rf {} + 2>/dev/null || true

COPYFILE_DISABLE=1 tar -czf "$OUT_TAR" -C "$STAGE_ROOT" "keel-$VERSION"
SHA256="$(shasum -a 256 "$OUT_TAR" | awk '{print $1}')"

echo "TARBALL=$OUT_TAR"
echo "VERSION=$VERSION"
echo "SHA256=$SHA256"
