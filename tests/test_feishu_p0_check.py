import asyncio
import json
import os
import subprocess
import sys
from dataclasses import replace

import pytest

from ostag.adapters.feishu import FeishuAdapter
from ostag.adapters.feishu_inbox import FeishuInbox
from ostag.core.runner import OSTagRunner
from scripts.feishu_p0_check import PROFILE, ROOT
from tests.test_chat_terminal import wait_for_file
from tests.test_feishu_stream import session


def check(env, *args):
    return subprocess.run(
        [sys.executable, ROOT / "scripts/feishu_p0_check.py", *args],
        env=env, capture_output=True, text=True,
    )


def profile(tmp_path):
    return dict(
        PROFILE, FEISHU_APP_ID="cli_local", FEISHU_APP_SECRET="example-private",
        FEISHU_CHAT_HISTORY_GROUP_IDS="oc_local", OSTAG_MEMORY_ROOT=str(tmp_path / "memory"),
        OSTAG_RUN_LEDGER_PATH=str(tmp_path / "run_ledger.jsonl"),
        OSTAG_AUDIT_LOG=str(tmp_path / "audit.log"),
    )


def test_preflight_fails_closed_without_loading_dotenv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("FEISHU_APP_ID=cli_local\nFEISHU_APP_SECRET=example-private")
    result = check({})
    assert result.returncode == 3
    assert "FEISHU_APP_ID" in result.stderr and "FEISHU_APP_SECRET" in result.stderr
    env = profile(tmp_path)
    assert check(env).returncode == 0
    for key, value in [("FEISHU_CHAT_HISTORY_GROUP_IDS", "*"), ("FEISHU_APP_SECRET", " "),
                       ("FEISHU_CHAT_STOP_ENABLED", "false"), ("CLAUDE_BIN", "claude")]:
        result = check({**env, key: value})
        assert result.returncode == 3 and key in result.stderr
        assert "example-private" not in result.stdout + result.stderr
    assert check(env, "--expect", "succeeded", "A").returncode == 1
    assert not (tmp_path / "feishu-inbox.sqlite3").exists()


@pytest.mark.parametrize("mode, action, expected", [
    ("", "长", "succeeded"), ("", "失败", "failed"), ("lost", "长", "unknown"),
    ("", "慢", "cancelled"),
])
async def test_rehearsal_through_local_card_and_inbox(tmp_path, mode, action, expected):
    env = profile(tmp_path)
    async with session(tmp_path, "", mode=mode) as (_, base, raw, calls):
        config = replace(base.config, claude_bin=env["CLAUDE_BIN"], feishu_app_id=env["FEISHU_APP_ID"])
        runner = OSTagRunner(config)
        raw["header"]["app_id"] = config.feishu_app_id
        raw["event"]["message"]["content"] = json.dumps({"text": f"@_user_1 验收 A {action}"})
        inbox = FeishuInbox(tmp_path / "feishu-inbox.sqlite3", config.feishu_app_id)
        adapter = FeishuAdapter(config)
        request = asyncio.create_task(adapter._consume(inbox, inbox.accept(raw), runner))
        if expected == "cancelled":
            await wait_for_file(tmp_path / "visible")
            original = await adapter.normalize_event(raw)
            await runner.handle_event(replace(original, message_id="stop", text="停止"))
        await request
    assert "TOOL_ONLY" not in str(calls)
    if expected == "succeeded":
        assert [c[2] for c in calls if c[:2] == ("card_json", False)] == ["乙" * 3500, "终"]
    args = ("--expect", expected, "A")
    result = check(env, *args)
    assert result.returncode == 0
    assert "om_demo_message" not in result.stdout + result.stderr
    assert check(env, *args, "B").returncode == 1
    assert check(dict(env, FEISHU_APP_ID="cli_other"), *args).returncode == 1
    runner.run_ledger.record_status(runner.last_run_id, expected)
    assert check(env, *args).returncode == 1


def test_history_fixture_returns_only_synthetic_marker_bits():
    prompt = "用户消息：验收 H 历史\n聊天历史摘录（测试）\n样本乙 样本丙 private"
    output = subprocess.check_output(
        [PROFILE["CLAUDE_BIN"], "--include-partial-messages"],
        input=prompt, env={"PATH": os.defpath}, text=True,
    )
    assert json.loads(output)["result"] == "标记 011" and "private" not in output
