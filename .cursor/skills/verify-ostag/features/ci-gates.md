# ci-gates

Runs on the work copy with the 3.11 venv from `uv sync --all-extras --locked`, mock backend, `OSTAG_SKIP_OSSTACK_CROSS_REPO_SMOKE=1` (as in `ostag-ci.yml`).

| check | expected |
|---|---|
| venv version | Python 3.11 |
| `python -m compileall ostag`, `ruff check ostag tests` | exit 0, "All checks passed" |
| `pytest --collect-only` | exit 0 and every `tests/test_*.py` module appears (the rule in `release_check.sh`) |
| full `pytest -vv` | 0 failed, 0 errors, > 5000 passed; skips are listed in the check name |
| `scripts/work_monitor_smoke.sh` | 1 passed |
| `scripts/secret_hygiene_check.sh` | exit 0 and `release/secret-hygiene.json` written |
| `scripts/render_launchd_plist.sh` | plist names this checkout, `ostag.main`, `--live` |
| `live_validation_record.sh feishu` | record says `blocked_missing_credentials` |
| `validate_live_validation_record.sh feishu` | exit 3; with the synthetic pass fixture from `ci_release_gates.sh`: exit 0 "live validation record passed" |
| `connector_live_smoke.sh feishu\|dingtalk\|github\|gitlab` | exit 3, artifact `status: blocked`, `read_ready`/`write_ready` false |
| `provider_evidence_live_smoke.sh github\|gitlab` | exit 3, artifact `status: blocked` |
| `mfs_validation_record.sh` | `blocked_mfs_disabled` |

BLOCKED: two `docker compose config` tests (no docker), the `sqlite3`-CLI migration test (no sqlite3), `copilot_relay_smoke.sh` (needs a sibling osstack-copilot-session checkout), every live connector smoke.
