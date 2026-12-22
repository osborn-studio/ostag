"""Offline checks for a dedicated Feishu P0 app. Never load .env or call Feishu."""

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROFILE = {
    "OSTAG_ENV": "test",
    "OSTAG_PLATFORM": "feishu",
    "OSTAG_DRY_RUN": "false",
    "OSTAG_AGENT_TIMEOUT_SECONDS": "30",
    "OSTAG_EXECUTOR_MAX_OUTPUT_BYTES": "1048576",
    "OSTAG_BACKEND": "claude_cli",
    "CLAUDE_BIN": str(ROOT / "tests/fixtures/feishu_p0_cli.py"),
    "OSTAG_CLAUDE_UNSAFE_MODE": "false",
    "OSTAG_CODEX_UNSAFE_MODE": "false",
    "OSTAG_ALLOW_SHELL": "false",
    "OSTAG_APPLY_ENABLED": "false",
    "OSTAG_AUTO_BASE_ENABLED": "false",
    "OSTAG_MONITOR_ENABLED": "false",
    "OSTAG_AMBIENT_ENABLED": "false",
    "OSTAG_COPILOT_RELAY_ENABLED": "false",
    "OSTAG_GITHUB_VERCEL_RELEASE_ENABLED": "false",
    "OSTAG_DAILY_TASK_BOARDS_ENABLED": "false",
    "MFS_ENABLED": "false",
    "FEISHU_API_BASE_URL": "https://open.feishu.cn",
    "FEISHU_USE_WEBSOCKET": "true",
    "FEISHU_WS_INBOX_ENABLED": "true",
    "FEISHU_CHAT_STOP_ENABLED": "true",
    "FEISHU_CHAT_REACTIONS_ENABLED": "true",
    "FEISHU_CHAT_STREAM_ENABLED": "true",
}


def preflight(env, phase=1):
    invalid = [key for key, value in PROFILE.items() if env.get(key) != value]
    history = phase == 2
    if env.get("FEISHU_CHAT_HISTORY_ENABLED") != ("true" if history else "false"):
        invalid.append("FEISHU_CHAT_HISTORY_ENABLED")
    # Require an explicit empty value in phase 1. Never infer the phase from a group ID.
    groups = env.get("FEISHU_CHAT_HISTORY_GROUP_IDS")
    valid_groups = re.fullmatch(r"oc_[a-zA-Z0-9]+", groups or "") if history else groups == ""
    if not valid_groups:
        invalid.append("FEISHU_CHAT_HISTORY_GROUP_IDS")
    if not os.access(PROFILE["CLAUDE_BIN"], os.X_OK):
        invalid.append("fixture executable")
    for key, pattern in (
        ("FEISHU_APP_ID", r"cli_[a-zA-Z0-9]+"),
        ("FEISHU_APP_SECRET", r"[^\s<>$]+"),
    ):
        value = env.get(key, "")
        if not re.fullmatch(pattern, value) or value.lower() in {
            "changeme", "placeholder", "secret", "...", "replace-me",
        }:
            invalid.append(key)
    for key in ("OSTAG_AUDIT_LOG", "OSTAG_RUN_LEDGER_PATH", "OSTAG_MEMORY_ROOT"):
        path = Path(env.get(key, ""))
        if not path.is_absolute() or path.resolve().is_relative_to(ROOT) or not path.parent.is_dir():
            invalid.append(key)
            continue
        info = path.parent.stat()
        if info.st_mode & 0o077 or info.st_uid != os.getuid():
            invalid.append(key)
    return invalid


def verify(ledger, app, cases, expected):
    """Match each synthetic case to one message, one run and one terminal event."""
    runs, finished = {}, defaultdict(list)
    with ledger.open(encoding="utf-8") as events:
        for line in events:
            row = json.loads(line)
            run_id, payload = row["run_id"], row["payload"]
            if row["event_type"] == "run_created":
                run = payload["run"]
                parts = run["intent"]["raw_text"].split()
                if (run["source"]["platform"] == "feishu" and len(parts) >= 2
                        and parts[0] == "验收" and parts[1] in cases):
                    if parts[1] in runs:
                        return False
                    runs[parts[1]] = (run_id, run["source"]["message_id"])
            elif row["event_type"] == "run_finished":
                finished[run_id].append(payload)

    if (len(runs) != len(cases) or len({r for r, _ in runs.values()}) != len(cases)
            or len({m for _, m in runs.values()}) != len(cases)):
        return False
    uri = ledger.with_name("feishu-inbox.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        for run_id, message in runs.values():
            rows = db.execute(
                "SELECT state, payload IS NULL FROM inbox WHERE app=? AND message_id=?",
                (app, message),
            ).fetchall()
            # The only unknown case here is an interrupted IM acknowledgement.
            state = "unknown" if expected == "unknown" else "handled"
            ends = finished[run_id]
            if rows != [(state, 1)] or len(ends) != 1 or ends[0]["status"] != expected:
                return False
            if expected == "unknown" and ends[0].get("detail") != "delivery_unconfirmed":
                return False
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--phase", type=int, choices=(1, 2), default=1,
        help="1 (default) requires history off, 2 requires one approved history group",
    )
    parser.add_argument("--expect", choices=["succeeded", "cancelled", "failed", "unknown"])
    parser.add_argument("cases", nargs="*", help="synthetic labels from 验收 <label> ...")
    args = parser.parse_args()
    if bool(args.cases) != bool(args.expect):
        parser.error("use --expect STATUS with one or more case labels")
    try:
        invalid = preflight(os.environ, args.phase)
        if invalid:
            print("Missing or invalid test configuration:", ", ".join(invalid), file=sys.stderr)
            return 3
        if not args.expect:
            print(f"Phase {args.phase} local checks passed. Verify app, groups and grants manually.")
            return 0
        if verify(Path(os.environ["OSTAG_RUN_LEDGER_PATH"]), os.environ["FEISHU_APP_ID"],
                  args.cases, args.expect):
            print(f"Validated {args.expect} terminal events. Matched cases: {len(args.cases)}")
            return 0
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
        # Exceptions may contain private paths, identifiers or partial records.
        pass
    print("Evidence missing, unreadable, duplicated or inconsistent. Check locally.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
