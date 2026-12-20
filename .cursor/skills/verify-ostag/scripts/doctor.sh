#!/usr/bin/env bash
# Read-only: is this stack worth driving? Exit 0 = healthy.
source "$(dirname "$0")/env.sh"
bad=0
chk() { if eval "$2"; then printf 'ok       %s\n' "$1"; else printf 'FAIL     %s\n' "$1"; bad=1; fi; }
chk "non-root (uid $(id -u))" '[[ "$(id -u)" != 0 ]]'
chk "product runs on Python $PYTHON_VERSION (ostag-ci.yml's pin)" '[[ "$("$WORK/.venv/bin/python" -c "import sys;print(\"%d.%d\"%sys.version_info[:2])")" == "$PYTHON_VERSION" ]]'
chk "pandoc is available (CommonMark display tests)" 'command -v pandoc >/dev/null'
chk "work monitor /healthz answers 200" '[[ "$(curl -s -m 5 -o /dev/null -w %{http_code} http://127.0.0.1:$MONITOR_PORT/healthz)" == 200 ]]'
chk "work monitor refuses an unsigned event" '[[ "$(curl -s -m 5 -o /dev/null -w %{http_code} -X POST -d "{}" http://127.0.0.1:$MONITOR_PORT/v1/events)" == 401 ]]'
chk "no Feishu/Lark/Slack/DingTalk/Telegram/GitHub/DeepSeek/OpenAI/Anthropic credential in this environment" '! env | grep -qE "^(FEISHU|LARK|SLACK|DINGTALK|TELEGRAM|GH|GITHUB|GITLAB|DEEPSEEK|OPENAI|ANTHROPIC|KIMI|TENCENT)[A-Z_]*="'
chk "no OSTAG_* configuration leaks in from the caller" '! env | grep -q "^OSTAG_"'
chk "this namespace has no route out (no default route)" '! ip route 2>/dev/null | grep -q "^default"'
exit $bad
