---
name: verify-ostag
description: Verify ostag (OS Tag, the self-hosted Python control plane that turns chat events from Feishu / Lark / Slack / DingTalk / Telegram into governed, audited agent runs, plus the central work monitor and the meeting-preview CLI) the way its CI, operators and chat users do, entirely on loopback with the mock backend and no real credentials. Use for "verify ostag", "does OS Tag still pass its gates", or after changes under ostag/, scripts/, deploy/ or tests/.
---

# verify-ostag

Product (default branch `main`, public, Python >= 3.11, fork-derived from `zilliztech/mfs` open-tag, Apache-2.0):

- **Event adapters** (`ostag/adapters`): Feishu, Lark, Slack, DingTalk, Telegram. Dry-run takes an example event file and prints the reply; live mode needs the vendor's credentials.
- **Run pipeline**: admit -> context packet -> executor -> reply, with a run ledger, receipts, followups, budgets, channel policy and an audit export. The backend is `mock` by default; `codex_cli`, `claude_cli`, `kimi_cli`, `openai_api` are opt-in.
- **Governed writes**: proposal -> `approve <ref>` -> `apply <ref>`, gated by actor permission level (`propose` < `write`), `OSTAG_GOVERNED_WRITES`, `OSTAG_APPLY_ENABLED`, `OSTAG_ACTOR_PERMISSIONS`.
- **Work monitor**: a reporter on each machine tails the run ledger and posts HMAC-signed events to one central FastAPI service (`ostag.work_monitor.server:app`, `--workers 1`; the Docker image's CMD) that serves board / task / instance / report endpoints to bound humans.
- **Meeting**: `ostag meeting preview --input FILE` (synthetic local preview) and `meeting collect` (needs `gh` and `lark-cli`; with no session it must fail closed with exit 3 and list the gaps).
- Production deploy is Docker on a Tencent host; none of it is touched here.

## Ground rules

- Changes no product code and never weakens a check. Everything runs in a private copy of the repo (`$VERIFY_ROOT/work`, `.git` kept because release scripts read HEAD); scripts that write `release/` or `logs/` write there. Cleanup deletes the copy.
- `session.sh` runs everything after `setup.sh` inside `unshare -rn` (loopback only) as a mapped non-root user. No Feishu / Lark / Slack / DingTalk / Telegram / GitHub / GitLab / DeepSeek / OpenAI / Anthropic credential exists there; `doctor.sh` fails if one does, or if a default route exists.
- The work monitor runs under `env -i` with made-up secrets and tokens (see `scripts/env.sh`). Anything that needs a real service or a tool this box lacks is **BLOCKED**, never PASS.
- `services.sh` starts uvicorn with cwd and `--app-dir` set to the work copy. Never start it from the real checkout: uvicorn puts cwd first on `sys.path`, so the code under test would silently be the checkout, not the copy (a mutation in the copy went unnoticed until this was fixed).
- A failing check stays FAIL and is reported, not fixed here.

## Quick start

```bash
.cursor/skills/verify-ostag/scripts/session.sh                    # everything (~8 min after setup; the full pytest suite is ~5 min)
.cursor/skills/verify-ostag/scripts/session.sh cli work-monitor   # chosen features (~1 min)
```

`session.sh` = `setup.sh` (network, once: uv, Python 3.11, `uv sync --all-extras --locked` into the work copy, a pandoc binary from `pypandoc_binary`; caches in `~/.cache/verify-ostag`) then, in the namespace: `launch.sh` -> `doctor.sh` -> `drive.py <features>` -> `cleanup.sh` (always, via trap). Exit 0 only if nothing FAILED and nothing is BLOCKED; with the blocked list present the exit is 1 by design.

Pieces usable on their own: `setup.sh`, `launch.sh` (idempotent), `services.sh start|stop|restart monitor`, `doctor.sh`, `drive.py` (stdlib only; needs a launched stack), `cleanup.sh`.

## Launch

`launch.sh` binds two synthetic humans with the product's own CLI (`ostag monitor access bind-instance`: `u_alice` member of `local-a`, `u_boss` admin of `local-b`), then starts the central monitor on `127.0.0.1:18841`. A third token (`u_mallory`) is configured but never bound. Instance secrets exist for `local-a`, `local-b`, `local-c`. Ready = the port accepts connections.

## Drive

Details and expected values in `features/README.md`.

| feature | what it does |
|---|---|
| `ci-gates` | `ostag-ci.yml` / `release_check.sh` step by step on Python 3.11: compileall, ruff, collection, the full pytest suite, work-monitor smoke, secret hygiene, launchd plist, and the credential-gated evidence scripts failing closed |
| `cli` | dry-run for four platforms, `--doctor`, `run`, runs / status / ledger / context / receipts / followups / connector / executor / budget / audit / channel policy |
| `governance` | permission gate on `apply`, governed-writes env, requirement writes failing closed without a Base |
| `meeting` | preview (json and markdown) and a fail-closed `collect` |
| `work-monitor` | the live central service: signatures, replay, spoofing, auth levels, reports, restart durability, access commands |
| `monitor-loop` | a real run -> the reporter -> the central board, end to end over loopback |
| `blocked` | each line names the service it needs |

## Evidence

`$VERIFY_ROOT/evidence/<timestamp>/` holds `results.json` (every check with status and detail) and one log per command. `$VERIFY_ROOT` defaults to `/tmp/verify-ostag`; service and setup logs in `$VERIFY_ROOT/logs`.
A claim of "verified" must cite a `results.json` with 0 FAIL; BLOCKED counts are reported next to the passes.

## Cleanup

`cleanup.sh` stops what it started (pid files), deletes `$RUN_DIR` (monitor DB, CLI working directory, home) and the work copy. Evidence, logs and caches stay.

## Known behaviour that is not a bug (recorded, not failed)

- `ostag` writes `./logs/audit.log` and `run_ledger.jsonl` into the current directory; the driver runs the CLI from `$RUN_DIR/cli`.
- `GET /healthz` is 200 `{"status":"ok"}`; its `X-OStag-Brief-Status` header reads `degraded` when the Brief service is disabled. Recorded, not asserted.
- A bound private destination sees every instance's tasks (destination scope defaults to `all`); instance ownership (`bind-instance`) is about control rights, and `revoke-instance` removes that ownership, not read access.
- `meeting preview` and `meeting collect` exit 3 when the result is `needs_input` / has gaps. That is the designed "not ready" code.
- A malformed event file makes the dry-run CLI die with a JSON traceback (non-zero exit, no reply). Asserted only as "no reply".
- The suite is pinned to Python 3.11 like CI. On Python 3.12, `tests/test_brief_control_bridge_integration.py::test_real_card_send_uncertainty_survives_seal_stop_and_manual_apply[seal|io_timeout]` fail (`active_operations == 1`); on 3.11 they pass.
- `ostag-ci.yml` apt-installs `pandoc` and `sqlite3`. This box has no root: pandoc comes from `pypandoc_binary`; the one test that needs the `sqlite3` CLI and the two that need `docker compose` are deselected and reported BLOCKED, not skipped silently.
- A 2 MiB request body to `/v1/events` gets the connection closed rather than a 413.

## Proof that a check can fail

One mutation run (private copy, discarded): replacing the signature comparison in `ostag/work_monitor/server.py` (`hmac.compare_digest(supplied, expected)` -> `True`) in the work copy and running `session.sh work-monitor` turned 3 checks FAIL (wrong secret, body changed after signing, poll with wrong secret); the unmutated run is 0 FAIL.

## Maintain

When an endpoint, CLI flag, exit code or suite size changes: update the expected values in `drive.py` from `features/README.md`, rerun the affected feature, keep what cannot be proven here BLOCKED with the reason. Do not relax a check to make it pass.
