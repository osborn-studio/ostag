# Sourced by the verify-ostag helpers. Paths, ports and SYNTHETIC values only. No real Feishu/Lark/Slack/DingTalk/Telegram/GitHub/DeepSeek/OpenAI credential lives here.
SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO_ROOT="$(cd "$SKILL_DIR/../../.." && pwd)"
CACHE_DIR="${VERIFY_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/verify-ostag}"
VERIFY_ROOT="${VERIFY_ROOT:-${TMPDIR:-/tmp}/verify-ostag}"
WORK="$VERIFY_ROOT/work"           # private copy of the repo (.git kept: the release scripts read git HEAD); the venv lives in $WORK/.venv; tests and scripts that write (release/, logs/) write here
RUN_DIR="$VERIFY_ROOT/run"         # monitor DB, CLI working directory, home, pids
LOG_DIR="$VERIFY_ROOT/logs"
EVIDENCE_ROOT="${EVIDENCE_ROOT:-$VERIFY_ROOT/evidence}"
PYTHON_VERSION=3.11                # what ostag-ci.yml pins
export UV_CACHE_DIR="$CACHE_DIR/uv" UV_PYTHON_INSTALL_DIR="$CACHE_DIR/python"
MONITOR_PORT=18841
# synthetic identities for the central work monitor (loopback only; none of these is a real secret)
SECRET_A="synthetic-secret-instance-a"; SECRET_B="synthetic-secret-instance-b"; SECRET_C="synthetic-secret-instance-c"
TOKEN_MEMBER="synthetic-token-alice-member"; TOKEN_ADMIN="synthetic-token-boss-admin"; TOKEN_UNBOUND="synthetic-token-mallory-unbound"
TOOLS_VENV="$CACHE_DIR/tools"      # pypandoc_binary: a pandoc for the CommonMark display tests (ostag-ci.yml apt-installs pandoc; no root here)
PANDOC_DIR="$(dirname "$(find "$TOOLS_VENV" -name pandoc -type f 2>/dev/null | head -1)" 2>/dev/null || true)"
export PATH="$WORK/.venv/bin:${PANDOC_DIR:+$PANDOC_DIR:}$PATH"
PY=python3                         # drive.py is stdlib-only; the product runs from $WORK/.venv (Python $PYTHON_VERSION)
