# meeting

| check | expected |
|---|---|
| `meeting preview --input examples/meeting-preview.json --format json` | exit 3; `synthetic` true, `authorization` `simulated_only`, `status` `needs_input`, `meeting_ready` false |
| same, markdown | exit 3; "SYNTHETIC LOCAL PREVIEW", "不等于上线", `meeting_ready=false` |
| `meeting collect --repo osborn-studio/ostag --start/--end ...` with no gh / lark-cli session | exit 3; gaps for github:pulls, issues, commits, releases and feishu; never reports a complete result |
| `collect` with end before start | rejected, no gaps report |

BLOCKED: a real collection, and the DeepSeek-written Brief.
