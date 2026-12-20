# verify-ostag features

Each file lists what `drive.py` checks and the expected values. Status words: PASS / FAIL (real defect, reported) / BLOCKED (needs a real service or missing tool).

| feature | file | checks |
|---|---|---|
| ci-gates | [ci-gates.md](ci-gates.md) | the CI and release-check steps that can run offline |
| cli | [cli.md](cli.md) | the operator CLI on the mock backend, including `feishu-inbox unknown` |
| governance | [governance.md](governance.md) | permission gate and fail-closed writes |
| meeting | [meeting.md](meeting.md) | meeting preview and collect |
| work-monitor | [work-monitor.md](work-monitor.md) | the central service, over HTTP |
| monitor-loop | [monitor-loop.md](monitor-loop.md) | run -> reporter -> central board |

Ports: monitor 18841 (loopback). Identities and secrets are synthetic and live in `scripts/env.sh` / `scripts/services.sh`.

## Blocked (needs something this offline, non-root run does not have)

`drive.py` reports each as BLOCKED with the reason; the list is also its `blocked` feature. Never turn one into PASS without running the real thing.

- Two `docker compose config` tests and the CI `image-smoke` job (docker + network to build the image); `scripts/work_monitor_container_smoke.sh`.
- `test_legacy_migration_is_once_only_and_preserves_audit_rows` (needs the `sqlite3` CLI; CI apt-installs it).
- `scripts/copilot_relay_smoke.sh` and the osstack cross-repo smoke (need sibling checkouts outside this repo).
- Live connector smokes for feishu, dingtalk, github, gitlab (real credentials, network).
- Real Feishu / Lark / DingTalk / Slack / Telegram event delivery, cards and button callbacks.
- The opt-in Feishu chat features from PRs #36-#40 on a live Feishu connection: durable WebSocket inbox (`FEISHU_WS_INBOX_ENABLED`), `/stop` / 停止 (`FEISHU_CHAT_STOP_ENABLED`), group-mention reactions (`FEISHU_CHAT_REACTIONS_ENABLED`), CardKit streaming (`FEISHU_CHAT_STREAM_ENABLED`) and the group history pilot (`FEISHU_CHAT_HISTORY_ENABLED` + `FEISHU_CHAT_HISTORY_GROUP_IDS`). All default off; their offline behaviour is covered by the unit suite under `ci-gates`. The read-only `ostag feishu-inbox unknown` CLI is driven under `cli`.
- Governed writes applied against real GitHub / GitLab / Feishu Base (`lark-cli` / `gh` sessions).
- `meeting collect` against real GitHub and Feishu with the DeepSeek-written Brief.
- `codex_cli` / `claude_cli` / `kimi_cli` / `openai_api` executors, Brief production activation, the ambient monitor on live chat.
- Tencent production deploy (`deploy-production.yml`, `promote_production_candidate.sh`, `inspect_production_host.py`).
- The CI step that runs the maintenance-seal test as real root under sudo.
- The full pytest suite: 93 tests cannot pass inside the uid-mapped namespace (maintenance seal needs root-owned ancestors); `session.sh` reruns exactly those outside the namespace via `drive.py --host-rerun`, so the suite total is still proven.

## Uncovered (no check yet)

- Telegram dry-run (only Feishu, Lark, Slack, DingTalk are driven).
- `ostag/copilot_relay` HTTP routes beyond what the unit suite covers.
- Feishu card-callback endpoint over HTTP (unit-tested only).
- Browser rendering of `/v1/report.html` (only status, content type and "no inline script" are checked).
