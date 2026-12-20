#!/usr/bin/env bash
# Network phase. Idempotent. Everything after this runs in a no-network namespace.
#   cache: uv, Python 3.11 (CI's pin), uv's wheel cache
#   work : a fresh copy of the repo (.git included), then `uv sync --all-extras --locked` (what ostag-ci.yml runs)
set -euo pipefail
source "$(dirname "$0")/env.sh"
for t in git uv curl python3 unshare tar rg; do command -v "$t" >/dev/null || { echo "missing tool: $t" >&2; exit 1; }; done
mkdir -p "$CACHE_DIR" "$LOG_DIR" "$EVIDENCE_ROOT"
chmod -R u+rwX "$WORK" 2>/dev/null || true
rm -rf "$WORK"; mkdir -p "$WORK"
tar -C "$REPO_ROOT" --exclude=./.venv --exclude='__pycache__' --exclude=./.pytest_cache --exclude=./.ruff_cache --exclude=./.cursor -cf - . | tar -C "$WORK" -xf -
( cd "$WORK" && env -u VIRTUAL_ENV uv sync --python "$PYTHON_VERSION" --all-extras --locked ) >"$LOG_DIR/uv-sync.log" 2>&1 \
  || { echo "uv sync failed; see $LOG_DIR/uv-sync.log" >&2; exit 1; }
[[ "$("$WORK/.venv/bin/python" -c 'import sys;print("%d.%d"%sys.version_info[:2])')" == "$PYTHON_VERSION" ]] || { echo "venv is not Python $PYTHON_VERSION" >&2; exit 1; }
if [[ -z "$(find "$TOOLS_VENV" -name pandoc -type f 2>/dev/null | head -1)" ]]; then
  uv venv -q --python "$PYTHON_VERSION" "$TOOLS_VENV" && uv pip install -q --python "$TOOLS_VENV/bin/python" pypandoc_binary >"$LOG_DIR/pandoc-install.log" 2>&1 \
    || { echo "pandoc install failed; see $LOG_DIR/pandoc-install.log" >&2; exit 1; }
fi
git -C "$WORK" rev-parse HEAD >/dev/null
echo "setup ok: work copy $WORK (HEAD $(git -C "$WORK" rev-parse --short HEAD), Python $PYTHON_VERSION)"
