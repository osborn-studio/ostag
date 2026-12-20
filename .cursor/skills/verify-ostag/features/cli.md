# cli

Runs `ostag` from `$RUN_DIR/cli` under a minimal environment (mock backend, no credentials).

| check | expected |
|---|---|
| `--platform feishu\|lark\|slack\|dingtalk --dry-run --event examples/<p>_event.json` | exit 0, "OS Tag mock reply", `当前平台：<p>` |
| `--doctor` | python, safety, audit_log, backend, adapter, event_file all `[ok]` |
| malformed event file | non-zero exit, no reply |
| `run --platform feishu --chat oc_demo --text T --json` | run `succeeded`, executor `mock`, reply quotes T |
| `runs list`, `status --run` | the run is listed and `succeeded` |
| `ledger export --run` | 5 events, first `run_created`, unique ids |
| `context export --run` | citation `feishu://oc_demo/...`, backend `mock`, `apply_enabled` false, a hash |
| `receipts list --pending`, `followups list` | `[]` |
| `connector list` | six platforms; chat connectors `can_apply_action` false; no `can_merge*` / `can_close*` / `can_delete*` true |
| `executor list` | claude_cli, codex_cli, kimi_cli all `disabled` and non-conformant while their command is missing |
| `budget status` | unlimited, run cost 0 |
| `audit export` | lists the run |
| `channel policy set` then `show` | grant and budget round-trip; no leak to another channel |
| `feishu-inbox unknown --json` without `FEISHU_APP_ID` | exit 1, `{"error": "FEISHU_APP_ID is required"}` |
| `feishu-inbox unknown --json` with `FEISHU_APP_ID=cli_synthetic`, no inbox file | exit 0, `{"unknown": []}`; no file created |
| same, with a synthetic private (0600) `logs/feishu-inbox.sqlite3` holding unknown / handled / pending rows for this app and an unknown row for another app | exit 0; only this app's `unknown` row, metadata only (no payload); the file is unchanged |
| same, inbox file mode 0644 | exit 1, `Feishu inbox unavailable` |

`feishu-inbox unknown` (added on `main` by PR #39) reads `feishu-inbox.sqlite3` beside the run ledger (`./logs/` by default) without replaying anything. The checks run in `$RUN_DIR/cli/inbox-probe`.
