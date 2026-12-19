import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from ostag.adapters.feishu import FeishuAdapter
from ostag.adapters.feishu_stream import PAGE, FeishuCardStream
from ostag.config import Settings
from ostag.core.runner import OSTagRunner
from ostag.work_monitor.transport import TransportError
from tests.test_chat_terminal import cli_runner, terminal, wait_for_file
from tests.test_feishu_reactions import after


@asynccontextmanager
async def session(tmp_path, code, *, mode="", codex=False):
    calls = []

    async def respond(reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
        method, path, _ = head[0].split()
        length = next(int(h.split(":")[1]) for h in head if h.lower().startswith("content-length:"))
        body = json.loads(await reader.readexactly(length))
        response = {"code": 0}
        if path.endswith("/tenant_access_token/internal"):
            response["tenant_access_token"] = "token"
        elif "Authorization: Bearer token" not in head:
            calls.append("unauthorized")
        elif (method, path) == ("POST", "/open-apis/cardkit/v1/cards"):
            card = json.loads(body["data"])
            element = card["body"]["elements"][0]
            calls.append((body["type"], card["config"]["streaming_mode"], element["content"]))
            if mode == "denied":
                response = {"code": 99991672}
            else:
                response["data"] = {"card_id": "c1"}
        elif (method, path) == ("POST", "/open-apis/im/v1/messages/om_demo_message/reply"):
            calls.append((body["msg_type"], json.loads(body["content"])))
            response["data"] = {} if mode == "lost" else {"message_id": "m1"}
            (tmp_path / "visible").touch()
        elif (method, path) == ("PUT", "/open-apis/cardkit/v1/cards/c1/elements/answer/content"):
            calls.append(("update", body["sequence"], body["content"]))
            if mode == "slow" and body["sequence"] == 1:
                (tmp_path / "updating").touch()
                await wait_for_file(tmp_path / "release")
                calls.append("ack")
            (tmp_path / f"update-{body['sequence']}").touch()
        elif (method, path) == ("PATCH", "/open-apis/cardkit/v1/cards/c1/settings"):
            calls.append(("close", body["sequence"], json.loads(body["settings"])))
        else:
            calls.append(("unexpected", method, path))
        writer.write(
            b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + json.dumps(response).encode()
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async with await asyncio.start_server(respond, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        runner = cli_runner(
            tmp_path, code, dry_run=False, feishu_app_id="app", feishu_app_secret="test",
            feishu_api_base_url=f"http://127.0.0.1:{port}", feishu_chat_stream_enabled=True,
            feishu_chat_stop_enabled=True,
        )
        if codex:
            runner = OSTagRunner(replace(
                runner.config, backend="codex_cli", codex_bin=runner.config.claude_bin,
            ))
        raw = json.loads(Path("examples/feishu_event.json").read_text())
        yield FeishuAdapter(runner.config), runner, raw, calls


CLAUDE = """
import json, sys, time
assert '--include-partial-messages' in sys.argv and 'stream-json' in sys.argv
assert sys.stdin.read()
def emit(value):
    print(json.dumps(value), flush=True)
def text(value):
    emit({"type":"stream_event","event":{"type":"content_block_delta",
        "delta":{"type":"text_delta","text":value}}})
def tool():
    emit({"type":"stream_event","event":{"type":"content_block_start",
        "content_block":{"type":"tool_use","input":"private"}}})
def done(value):
    emit({"type":"result","subtype":"success","result":value})
text("A")
"""
CARD = ("interactive", {"type": "card", "data": {"card_id": "c1"}})
CLOSED = {"config": {"streaming_mode": False}}


def test_delivery_deadline_accounts_for_two_requests_per_continuation():
    stream = FeishuCardStream(FeishuAdapter(Settings()), "message")
    assert stream.delivery_timeout("a" * (PAGE * 8)) == 45
    stream.card = "cardkit/v1/cards/1"
    assert stream.delivery_timeout("a" * PAGE) == 45
    assert stream.delivery_timeout("a" * (PAGE * 8)) == 115


async def test_first_chunk_tool_boundary_coalescing_and_authoritative_answer(tmp_path):
    code = CLAUDE + after(tmp_path, "visible") + """
text("B")
text("C")
tool()
text("D")
text("E")
""" + after(tmp_path, "update-2") + """
text("late")
done("final")
"""
    async with session(tmp_path, code) as (adapter, runner, raw, calls):
        await adapter._handle_live_event(raw, runner)
        await asyncio.sleep(.4)
        assert calls == [
            ("card_json", True, "A"), CARD, ("update", 1, "ABC"), ("update", 2, "ABCDE"),
            ("update", 3, "final"), ("close", 4, CLOSED),
        ]
        assert terminal(runner, runner.last_run_id) == "succeeded"


async def test_stop_waits_for_inflight_preview_and_seals_card(tmp_path):
    code = CLAUDE + 'text("B")\ntool()\ntime.sleep(20)'
    async with session(tmp_path, code, mode="slow") as (adapter, runner, raw, calls):
        task = asyncio.create_task(adapter._handle_live_event(raw, runner))
        await wait_for_file(tmp_path / "updating")
        event = await adapter.normalize_event(raw)
        await runner.handle_event(replace(event, text="停止", message_id="stop"))
        (tmp_path / "release").touch()
        await task
        assert calls[-3:] == ["ack", ("update", 2, "已停止。"), ("close", 3, CLOSED)]
        assert terminal(runner, runner.last_run_id) == "cancelled"


@pytest.mark.parametrize("mode", ["denied", "lost", "truncated"])
async def test_fallback_only_before_visible_delivery(tmp_path, mode):
    code = CLAUDE + ("" if mode == "truncated" else 'done("answer")')
    async with session(tmp_path, code, mode=mode) as (adapter, runner, raw, calls):
        if mode == "lost":
            with pytest.raises(TransportError):
                await adapter._handle_live_event(raw, runner)
            assert calls == [
                ("card_json", True, "A"), CARD, ("update", 1, "answer"), ("close", 2, CLOSED),
            ]
            assert terminal(runner, runner.last_run_id) == "unknown"
        else:
            await adapter._handle_live_event(raw, runner)
            if mode == "denied":
                assert calls == [("card_json", True, "A"), ("text", {"text": "answer"})]
            else:
                assert calls[-1] == ("close", 2, CLOSED)
                assert "不可用" in calls[-2][2]
                assert terminal(runner, runner.last_run_id) == "failed"


async def test_codex_long_answer_splits_after_terminal_and_never_sends_tool_output(tmp_path):
    code = f"""
import json, sys
assert "--json" in sys.argv
for kind, data in [("command_execution", "private"), ("agent_message", "字"*{PAGE*2+1})]:
    print(json.dumps({{"type":"item.completed","item":{{"type":kind,"text":data}}}}))
print(json.dumps({{"type":"turn.completed"}}))
"""
    async with session(tmp_path, code, codex=True) as (adapter, runner, raw, calls):
        await adapter._handle_live_event(raw, runner)
        assert calls == [
            ("card_json", True, "字" * PAGE), CARD, ("close", 1, CLOSED),
            ("card_json", False, "字" * PAGE), CARD, ("card_json", False, "字"), CARD,
        ]


async def test_skip_noisy_and_oversized_cli_records(tmp_path):
    code = CLAUDE + """
print("CLI warning, not a protocol event")
print("null")
emit({"type":"user","message":{"content":[{"type":"tool_result","content":"x"*1_200_000}]}})
sys.stdout.buffer.write(b"\\xff\\xfe\\n")
sys.stdout.buffer.flush()
print("x"*1_200_000, end="", flush=True)
text("must not parse suffix")
text("B")
tool()
done("AB")
"""
    async with session(tmp_path, code) as (adapter, runner, raw, calls):
        await adapter._handle_live_event(raw, runner)
        assert calls == [
            ("card_json", True, "A"), CARD, ("update", 1, "AB"), ("close", 2, CLOSED),
        ]
        assert terminal(runner, runner.last_run_id) == "succeeded"


async def test_cli_stderr_tail_is_drained_and_only_recorded_redacted(tmp_path):
    code = CLAUDE + """
print("x"*200_000, file=sys.stderr)
print("missing executable FEISHU_APP_SECRET=private123", file=sys.stderr)
raise SystemExit(2)
"""
    async with session(tmp_path, code) as (adapter, runner, raw, calls):
        await adapter._handle_live_event(raw, runner)
        error = json.loads((tmp_path / "audit.log").read_text())["error"]
        assert "missing executable" in error and "private123" not in error
        assert "missing executable" not in str(calls)
        assert terminal(runner, runner.last_run_id) == "failed"


async def test_openai_sdk_streams_before_completion(tmp_path, monkeypatch):
    pytest.importorskip("openai")

    async def respond(reader, writer):
        headers = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
        size = next(int(h.split(":")[1]) for h in headers if h.lower().startswith("content-length:"))
        assert json.loads(await reader.readexactly(size))["stream"] is True
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
        writer.write(b'data: {"type":"response.output_text.delta","delta":"hello"}\n\n')
        await writer.drain()
        await wait_for_file(tmp_path / "visible")
        message = {"type": "message", "content": [{"type": "output_text", "text": "hello!"}]}
        done = {"type": "response.completed", "response": {"output": [message]}}
        writer.write(b"data: " + json.dumps(done).encode() + b"\n\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async with await asyncio.start_server(respond, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{port}/v1")
        monkeypatch.setenv("OPENAI_API_KEY", "local-test")
        async with session(tmp_path, "") as (adapter, runner, raw, calls):
            runner = OSTagRunner(replace(runner.config, backend="openai_api"))
            await adapter._handle_live_event(raw, runner)
            assert calls == [
                ("card_json", True, "hello"), CARD, ("update", 1, "hello!"), ("close", 2, CLOSED),
            ]
