"""Live chat lifecycle with real CLI processes, JSONL, and SQLite receipts."""

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from ostag.adapters.feishu import FeishuAdapter
from ostag.config import load_settings
from ostag.core.event import NormalizedEvent
from ostag.core.receipts import ReceiptCommand
from ostag.core.runner import OSTagRunner
from ostag.work_monitor.transport import TransportError
from tests.test_effect_journal import journal_rig


def event(text: str = "请总结项目", **fields) -> NormalizedEvent:
    return replace(
        NormalizedEvent(
            platform="feishu",
            chat_id="chat",
            destination_id="chat",
            chat_type="group",
            sender_id="sender",
            message_id="message",
            event_id="event",
            mention_bot=True,
            text=text,
        ),
        **fields,
    )


def terminal(runner: OSTagRunner, run_id: str) -> str:
    records = runner.run_ledger.export_run(run_id)
    finished = [row["payload"]["status"] for row in records if row["event_type"] == "run_finished"]
    assert len(finished) == 1
    assert runner.run_ledger.run_status(run_id)["status"] == finished[0]
    if finished[0] == "unknown":
        assert not any(row["event_type"] == "completion_assessed" for row in records)
    return finished[0]


def cli_runner(tmp_path: Path, code: str, **settings) -> OSTagRunner:
    cli = tmp_path / "cli"
    cli.write_text(f"#!{sys.executable}\n{code}\n")
    cli.chmod(0o700)
    return OSTagRunner(
        load_settings(
            None,
            audit_log=tmp_path / "audit.log",
            backend="claude_cli",
            claude_bin=str(cli),
            **settings,
        )
    )


async def wait_for_file(path: Path) -> None:
    async with asyncio.timeout(5):
        while not path.exists():
            await asyncio.sleep(0.01)


async def test_stop_only_own_request_and_ignore_late_output(tmp_path):
    marker = tmp_path / "started"
    runner = cli_runner(
        tmp_path,
        f"""
import signal, time
from pathlib import Path
def late_answer(*args):
    print('late success')
    raise SystemExit()
signal.signal(signal.SIGTERM, late_answer)
Path({str(marker)!r}).touch()
time.sleep(10)
""",
        feishu_chat_stop_enabled=True,
    )
    original = event(thread_id="thread")
    request = asyncio.create_task(runner.handle_event(original))
    try:
        await wait_for_file(marker)
        run_id = runner.last_run_id
        stop = replace(original, text="停止", message_id="stop")
        for changes in (
            {"sender_id": "other"},
            {"chat_id": "other"},
            {"thread_id": "other"},
            {"quote_message_id": "other"},
        ):
            assert "没有" in await runner.handle_event(replace(stop, **changes))
        assert not request.done()
        assert await runner.handle_event(stop) == ""
        assert "已停止" in await asyncio.wait_for(request, 3)
        assert terminal(runner, run_id) == "cancelled"
        assert "没有" in await runner.handle_event(stop)
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)


@pytest.mark.parametrize("kimi", [False, True])
async def test_topic_parent_is_not_always_an_explicit_quote(tmp_path, kimi):
    started = tmp_path / "started"
    runner = cli_runner(
        tmp_path, f"import time; open({str(started)!r}, 'w').close(); time.sleep(15)",
        feishu_chat_stop_enabled=True,
    )
    if kimi:
        runner = OSTagRunner(replace(
            runner.config, backend="kimi_cli", kimi_bin=runner.config.claude_bin,
            executor_runtime_enabled=True, kimi_executor_enabled=True,
        ))
    adapter = FeishuAdapter(runner.config)
    raw = json.loads(Path("examples/feishu_event.json").read_text())
    message = raw["event"]["message"]
    message.update(thread_id="omt_topic", parent_id=message["root_id"])
    original = await adapter.normalize_event(raw)
    task = asyncio.create_task(runner.handle_event(original))
    try:
        await wait_for_file(started)
        message.update(message_id="om_stop", content='{"text":"@_user_1 停止"}')
        stop = await adapter.normalize_event(raw)
        assert stop.quote_message_id != original.message_id
        assert await runner.handle_event(stop) == ""
        assert ("结果不明" if kimi else "已停止") in await asyncio.wait_for(task, 3)
        assert terminal(runner, runner.last_run_id) == ("unknown" if kimi else "cancelled")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(("platform", "enabled"), [("slack", True), ("feishu", False)])
async def test_legacy_workflow_can_exceed_backend_deadline(tmp_path, platform, enabled):
    class Workflow:
        async def handle(self, event):
            await asyncio.sleep(1.1)
            return "stored"

    runner = cli_runner(tmp_path, "pass", agent_timeout_seconds=1, feishu_chat_stop_enabled=enabled)
    runner.auto_base = Workflow()
    assert await runner.handle_event(event(platform=platform)) == "stored"
    assert terminal(runner, runner.last_run_id) == "succeeded"


@pytest.mark.parametrize("enabled", [False, True])
async def test_unsafe_backend_error_only_changes_with_stop_enabled(tmp_path, enabled):
    runner = cli_runner(
        tmp_path, "raise SystemExit(2)", claude_unsafe_mode=True,
        feishu_chat_stop_enabled=enabled,
    )
    reply = await runner.handle_event(event())
    assert ("结果不明" if enabled else "当前通用问答后端暂时不可用") in reply
    assert terminal(runner, runner.last_run_id) == ("unknown" if enabled else "failed")


async def test_plain_stop_and_legacy_empty_output(tmp_path):
    runner = cli_runner(tmp_path, "pass", feishu_chat_stop_enabled=False)
    assert "finished without output" in await runner.handle_event(event())
    runner = cli_runner(tmp_path, "print('ordinary')", feishu_chat_stop_enabled=True)
    assert await runner.handle_event(event("stop")) == "ordinary"


async def test_stop_requires_quote_when_ambiguous_and_shutdown_propagates(tmp_path):
    runner = cli_runner(tmp_path, "import time; time.sleep(10)", feishu_chat_stop_enabled=True)
    requests = []
    try:
        for message in ("first", "second"):
            requests.append(asyncio.create_task(runner.handle_event(event(message_id=message))))
        async with asyncio.timeout(3):
            while len(runner.run_ledger.list_runs()) != 2:
                await asyncio.sleep(0.01)
        assert "引用" in await runner.handle_event(event("停止"))
        assert await runner.handle_event(event("停止", quote_message_id="second")) == ""
        assert "已停止" in await asyncio.wait_for(requests[1], 3)
        assert not requests[0].done()
        requests[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await requests[0]
        for run in runner.run_ledger.list_runs():
            assert terminal(runner, run["run_id"]) == "cancelled"
    finally:
        for request in requests:
            request.cancel()
        await asyncio.gather(*requests, return_exceptions=True)


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("print('answer')", "succeeded"),
        ("print('   ')", "failed"),
        ("import time; time.sleep(10)", "failed"),
    ],
)
async def test_cli_has_one_terminal_status(tmp_path, code, expected):
    runner = cli_runner(tmp_path, code, agent_timeout_seconds=1, feishu_chat_stop_enabled=True)
    reply = await asyncio.wait_for(runner.handle_event(event()), 4)
    assert reply.strip()
    assert terminal(runner, runner.last_run_id) == expected


@pytest.mark.parametrize("stop", [True, False])
async def test_unverified_write_is_never_success_or_safe_stop(tmp_path, stop):
    started = asyncio.Event()
    writes = tmp_path / "outcome"

    async def operation(permit):
        writes.write_text(permit.to_dict()["attempt_id"])
        started.set()
        if stop:
            await asyncio.sleep(10)
        return {"accepted": True}

    approvals, receipt, journal, scope, chat = journal_rig(tmp_path, operation)
    await approvals.execute(
        ReceiptCommand("approve", receipt.action_id), principal=scope.principal, chat_id=chat
    )
    config = replace(
        approvals.config,
        audit_log=tmp_path / "audit.log",
        run_ledger_path=journal.ledger.path,
        feishu_chat_stop_enabled=True,
    )
    runner = OSTagRunner(config, approvals=approvals, run_ledger=journal.ledger)
    original = event(
        f"apply {receipt.action_id}",
        sender_id=scope.principal.actor_id,
        chat_id=chat,
        destination_id=chat,
    )
    request = asyncio.create_task(runner.handle_event(original))
    await asyncio.wait_for(started.wait(), 3)
    run_id = runner.last_run_id
    if stop:
        assert await runner.handle_event(replace(original, text="/stop", message_id="stop")) == ""
    reply = await asyncio.wait_for(request, 3)
    if stop:
        assert "结果不明" in reply
    else:
        assert "待核验" in reply and receipt.action_id in reply
    assert writes.read_text().startswith("attempt_")
    assert terminal(runner, run_id) == "unknown"
    assert journal.ledger.get_receipt(receipt.action_id).state == "applying"


async def test_failed_receipt_and_pre_backend_error_are_terminal(tmp_path):
    runner = cli_runner(tmp_path, "print('must not run')")
    assert "无法执行" in await runner.handle_event(event("apply 1"))
    assert terminal(runner, runner.last_run_id) == "failed"
    runner.config.audit_log.unlink()
    runner.config.audit_log.mkdir()
    assert "失败" in await runner.handle_event(event("apply 2"))
    assert terminal(runner, runner.last_run_id) == "failed"


@pytest.mark.parametrize(
    ("ack", "expected"),
    [
        ({"code": 0, "data": {"message_id": "om_reply"}}, "succeeded"),
        ({"code": 230001}, "failed"),
        ({"code": 0}, "unknown"),
        (None, "unknown"),
    ],
)
async def test_live_feishu_reply_once_even_if_ack_is_lost(tmp_path, ack, expected):
    deliveries = []

    async def respond(reader, writer):
        headers = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
        length = next(
            int(h.split(":")[1]) for h in headers if h.lower().startswith("content-length:")
        )
        data = json.loads(await reader.readexactly(length))
        if "/reply " in headers[0]:
            deliveries.append(json.loads(data["content"])["text"])
            response = ack
        else:
            response = {"code": 0, "tenant_access_token": "test"}
        if response is not None:
            writer.write(
                b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + json.dumps(response).encode()
            )
            await writer.drain()
        writer.close()
        await writer.wait_closed()

    async with await asyncio.start_server(respond, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        runner = cli_runner(
            tmp_path,
            "print('answer')",
            dry_run=False,
            feishu_chat_stop_enabled=True,
            feishu_api_base_url=f"http://127.0.0.1:{port}",
            feishu_app_id="app",
            feishu_app_secret="test",
        )
        adapter = FeishuAdapter(runner.config)
        raw = json.loads(Path("examples/feishu_event.json").read_text())
        attempts = await asyncio.gather(
            adapter._handle_live_event(raw, runner),
            adapter._handle_live_event(raw, runner),
            return_exceptions=True,
        )
        if expected == "succeeded":
            assert attempts == [None, None]
        else:
            assert isinstance(attempts[0], (ConnectionError, TransportError))
        await adapter._handle_live_event(raw, runner)
    assert deliveries == ["answer"]
    assert len(runner.run_ledger.list_runs()) == 1
    assert terminal(runner, runner.last_run_id) == expected
