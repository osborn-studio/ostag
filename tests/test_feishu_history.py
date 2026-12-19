"""The installed SDK, a loopback Feishu HTTP service and a real CLI subprocess."""

import asyncio
import json
import os
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

from ostag.adapters.feishu import FeishuAdapter
from ostag.adapters.feishu_history import FeishuHistory, _excerpts
from ostag.config import Settings, load_settings
from ostag.core.prompt import ChatHistory
from ostag.core.runner import OSTagRunner
from tests.test_chat_terminal import cli_runner
from tests.test_feishu_inbox import CLIENT, event, exchange


def now():
    return time.time_ns() // 1_000_000


def membership(key, kind="user.added", **fields):
    raw = event(key)
    raw["header"].update(event_type=f"im.chat.member.{kind}_v1", create_time=str(now()))
    raw["event"] = {
        "chat_id": "oc_demo_chat", "external": False,
        "users": [{"tenant_key": "tenant_demo", "user_id": {"open_id": "ou_demo_sender"}}],
        **fields,
    }
    return raw


def question(key, **fields):
    raw = event(key)
    raw["event"]["message"].update(create_time=str(now()), **fields)
    return raw


def row(mid, timestamp, text, **fields):
    return {
        "chat_id": "oc_demo_chat", "message_id": mid, "create_time": str(timestamp),
        "msg_type": "text", "sender": {"sender_type": "user", "id": "ou_peer"},
        "body": {"content": json.dumps({"text": text})}, **fields,
    }


@asynccontextmanager
async def service(port=0):
    replies = asyncio.Queue()
    reads = []
    state = {
        "thread": [], "chat": [],
        "members": [{"member_id_type": "open_id", "member_id": "ou_demo_sender",
                     "tenant_key": "tenant_demo"}],
    }

    async def respond(reader, writer):
        headers = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
        size = next((int(h.split(":")[1]) for h in headers if h.lower().startswith("content-length:")), 0)
        body = json.loads(await reader.readexactly(size) or b"{}")
        url = urlsplit(headers[0].split()[1])
        params = dict((k, v[0]) for k, v in parse_qs(url.query).items())
        result = {"code": 0}
        if url.path == "/callback/ws/endpoint":
            result["data"] = {
                "URL": f"ws://127.0.0.1:{port}/?device_id=test&service_id=1",
                "ClientConfig": {"ReconnectCount": 3, "ReconnectInterval": 1,
                                 "ReconnectNonce": 0, "PingInterval": 30},
            }
        elif url.path.endswith("/tenant_access_token/internal"):
            result["tenant_access_token"] = "local"
        elif "Authorization: Bearer local" not in headers:
            result["code"] = 401
        elif url.path.endswith("/reply"):
            replies.put_nowait(json.loads(body["content"])["text"])
            result["data"] = {"message_id": "reply"}
        elif url.path == "/open-apis/bot/v3/info":
            result["bot"] = {"open_id": "ou_bot"}
        else:
            if url.path in ("/open-apis/im/v1/chats/oc_demo_chat/members",
                            "/open-apis/im/v1/chats/oc_other/members"):
                key = "members"
            else:
                assert url.path == "/open-apis/im/v1/messages"
                key = params["container_id_type"]
            reads.append((key, params))
            if state.get("revoke") and key == "chat":
                state["revoke"]()
            result["data"] = {"items": state[key]}
            if state.get("denied") == key:
                result["code"] = 403
        writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + json.dumps(result).encode())
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async with await asyncio.start_server(respond, "127.0.0.1", 0) as server:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", state, reads, replies


async def test_membership_sdk_inbox_to_cli_and_reconnect(tmp_path):
    pytest.importorskip("lark_oapi")
    from websockets.asyncio.server import serve

    sockets = asyncio.Queue()

    async def connected(ws):
        await sockets.put(ws)
        await ws.wait_closed()

    prompt = tmp_path / "input"
    cli = tmp_path / "cli"
    cli.write_text(f"#!{sys.executable}\nimport sys, pathlib\n"
                   f"pathlib.Path({str(prompt)!r}).write_text(sys.stdin.read())\nprint('answer')\n")
    cli.chmod(0o700)
    async with serve(connected, "127.0.0.1", 0) as server, service(
        server.sockets[0].getsockname()[1]
    ) as (url, state, reads, replies):
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-c", CLIENT, str(tmp_path), url, "history",
            env={**os.environ, "NO_PROXY": "127.0.0.1"},
        )
        try:
            ws = await asyncio.wait_for(sockets.get(), 15)
            assert await exchange(ws, 1, question(1)) == 200
            assert "未读聊天历史" in await asyncio.wait_for(replies.get(), 5)
            original = prompt.read_text()
            assert not reads
            joined = membership(2)
            assert await exchange(ws, 2, joined) == await exchange(ws, 3, joined) == 200
            await asyncio.sleep(.02)
            t = now()
            state["thread"] = [
                row("a", t, "topic-context", thread_id="omt_test"),
                row("b", int(joined["header"]["create_time"]), "before", thread_id="omt_test"),
            ]
            state["chat"] = [row("c", t + 1, "recent-context"), row("a", t, "duplicate")]
            await asyncio.sleep(.02)
            assert await exchange(ws, 4, question(4, thread_id="omt_test")) == 200
            reply = await asyncio.wait_for(replies.get(), 5)
            assert "answer\n\n已参考话题 1 条、近期群聊 1 条" in reply
            assert datetime.fromtimestamp(t / 1000, timezone(timedelta(hours=8))).strftime(
                "%Y-%m-%d %H:%M:%S"
            ) in reply
            actual = prompt.read_text()
            assert actual.index("topic-context") < actual.index("recent-context")
            assert "duplicate" not in actual and "before" not in actual
            assert [r[0] for r in reads] == ["members", "thread", "chat"]
            assert reads[0][1]["member_id_type"] == "open_id"
            assert reads[1][1]["container_id"] == "omt_test" and "start_time" not in reads[1][1]
            assert reads[2][1]["container_id"] == "oc_demo_chat" and "end_time" in reads[2][1]
            for path in (tmp_path / "audit.log", tmp_path / "ledger.jsonl"):
                assert "topic-context" not in path.read_text()
            await ws.close()
            ws = await asyncio.wait_for(sockets.get(), 8)
            assert await exchange(ws, 5, joined) == 200  # pre-disconnect redelivery
            assert await exchange(ws, 6, question(6)) == 200
            assert "未读聊天历史" in await asyncio.wait_for(replies.get(), 5)
            assert len(reads) == 3 and prompt.read_text() == original.replace("msg-1", "msg-6")
            (tmp_path / "stop").touch()
            assert await asyncio.wait_for(child.wait(), 8) == 0
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()


@pytest.mark.parametrize("case", [
    "disabled", "empty", "other", "private", "no-reader", "wrong-bot", "tenant", "app", "missing",
    "rejoin", "second-join", "external", "withdrawn", "bot-left", "removed", "denied", "race", "ok",
])
async def test_scope_and_revocation(tmp_path, case):
    async with service() as (url, state, reads, replies):
        runner = cli_runner(
            tmp_path, "print('answer')", dry_run=False, feishu_api_base_url=url, feishu_app_id="app",
            feishu_chat_history_enabled=case != "disabled", feishu_chat_stop_enabled=True,
            feishu_chat_history_group_ids=() if case == "empty" else ("oc_demo_chat",),
        )
        adapter = FeishuAdapter(runner.config)
        history = adapter._history = FeishuHistory(adapter)
        if case == "no-reader":
            adapter._history = None  # webhook or SDK without reconnect callbacks
        history.connect()
        joined = membership(1, external=case == "external")
        if case == "missing":
            del joined["header"]["create_time"]
        history.observe(joined)
        if case == "rejoin":
            history.observe(membership(2, "user.deleted"))
        if case in {"rejoin", "second-join"}:
            history.observe(membership(3))
        if case == "withdrawn":
            history.observe(membership(4, "user.withdrawn"))
        if case == "bot-left":
            history.observe(membership(5, "bot.deleted"))
        if case == "race":
            state["revoke"] = lambda: history.observe(membership(6, "user.deleted"))
        if case == "removed":
            state["members"] = []
        if case == "denied":
            state["denied"] = "chat"
        await asyncio.sleep(.01)
        state["chat"] = [row("one", now(), "context"), row("old", now() - 1_800_001, "old")]
        await asyncio.sleep(.01)
        raw = question(7)
        if case == "tenant":
            raw["header"]["tenant_key"] = "other"
        if case == "app":
            raw["header"]["app_id"] = "wrong"
        msg = raw["event"]["message"]
        if case == "other":
            msg["chat_id"] = "oc_other"
        if case == "private":
            msg["chat_type"] = "p2p"
        if case == "wrong-bot":
            msg["mentions"][0]["id"]["open_id"] = "ou_other"
        await adapter._handle_live_event(raw, runner)
        reply = replies.get_nowait()
        if case == "ok":
            assert "近期群聊 1 条" in reply
        elif case in {"disabled", "empty", "other", "private"}:
            assert reply == "answer"
        else:
            assert reply == "answer\n\n" + ChatHistory().notice
        expected = ["members", "chat"] if case in {"denied", "race", "ok"} else []
        assert [key for key, _ in reads] == (["members"] if case == "removed" else expected)


@pytest.mark.parametrize("backend,unsafe_backend,can_read", [
    ("claude_cli", "claude_cli", False), ("codex_cli", "codex_cli", False),
    ("kimi_cli", None, False),
    ("claude_cli", "codex_cli", True), ("codex_cli", "claude_cli", True),
])
async def test_history_excluded_before_calling_writable_cli(tmp_path, backend, unsafe_backend, can_read):
    async with service() as (url, state, reads, replies):
        prompt = tmp_path / "prompt"
        code = (
            "import pathlib, sys\n"
            f"data = sys.stdin.read() if {backend!r} == 'claude_cli' else ' '.join(sys.argv)\n"
            f"pathlib.Path({str(prompt)!r}).write_text(data)\nprint('answer')"
        )
        config = cli_runner(
            tmp_path, code, dry_run=False, feishu_api_base_url=url, feishu_app_id="app",
            feishu_chat_history_enabled=True, feishu_chat_history_group_ids=("oc_demo_chat",),
        ).config
        runner = OSTagRunner(replace(
            config, backend=backend, codex_bin=config.claude_bin, kimi_bin=config.claude_bin,
            executor_runtime_enabled=True, kimi_executor_enabled=True,
            claude_unsafe_mode=unsafe_backend == "claude_cli",
            codex_unsafe_mode=unsafe_backend == "codex_cli",
        ))
        adapter = FeishuAdapter(runner.config)
        adapter._history = FeishuHistory(adapter)
        adapter._history.connect()
        adapter._history.observe(membership(1))
        await asyncio.sleep(.01)
        state["chat"] = [row("one", now(), "untrusted-history")]
        await asyncio.sleep(.01)
        await adapter._handle_live_event(question(2), runner)
        actual = prompt.read_text()
        assert "hello" in actual and ("untrusted-history" in actual) == can_read
        assert [key for key, _ in reads] == (["members", "chat"] if can_read else [])
        if can_read:
            assert "近期群聊 1 条" in replies.get_nowait()
        else:
            assert replies.get_nowait() == "answer\n\n" + ChatHistory().notice


async def test_bad_membership_invalidates_only_its_group():
    async with service() as (url, state, reads, _):
        adapter = FeishuAdapter(Settings(
            dry_run=False, feishu_api_base_url=url, feishu_app_id="app",
            feishu_chat_history_enabled=True, feishu_chat_history_group_ids=("oc_demo_chat", "oc_other"),
        ))
        history = FeishuHistory(adapter)
        history.connect()
        history.observe(membership(1))
        other = membership(2, chat_id="oc_other")
        history.observe(other)
        await asyncio.sleep(.01)
        state["chat"] = [row("one", now(), "kept")]
        history.observe(membership(3, chat_id="oc_other", users=[{}]))
        await asyncio.sleep(.01)
        history.observe(other)  # a delayed pre-error join cannot recreate evidence
        revoked = await adapter.normalize_event(question(4, chat_id="oc_other"))
        assert await history.read(revoked) == ChatHistory()
        assert not reads
        kept = await adapter.normalize_event(question(5))
        assert "kept" in (await history.read(kept)).text
        assert [key for key, _ in reads] == ["members", "chat"]


async def test_filter_bounds_and_speaker_labels():
    normalized = await FeishuAdapter(Settings()).normalize_event(question(1))
    data = [
        row("wrong", 3, "unsafe", chat_id="oc_other"), row("msg-1", 4, "unsafe"),
        row("future", 100, "unsafe"), row("before", 1, "unsafe"),
        row("deleted", 5, "unsafe", deleted=True), row("edit", 6, "unsafe", updated=True),
        row("image", 7, "unsafe", msg_type="image"), row("elsewhere", 8, "unsafe", thread_id="x"),
        row("bot", 9, "previous answer", sender={"id": "app", "sender_type": "app"}),
        row("peer", 10, "FEISHU_APP_SECRET=sensitive\nnew line"),
    ]
    rows = [row(str(i), i, "s" * 80) for i in range(60, 20, -1)]
    h = _excerpts(normalized, 1, 100, None, [], data + rows, "bot", "app")
    assert len(h.text.splitlines()) == 20 and "unsafe" not in h.text and "sensitive" not in h.text
    assert "助手" in h.text and "previous answer" in h.text and "[REDACTED]" in h.text
    large = [row(str(i), i, "大" * 4001) for i in range(60, 20, -1)]
    h = _excerpts(normalized, 1, 100, None, [], large, "bot", "app")
    assert 3000 <= len(h.text) <= 4000


def test_history_settings(monkeypatch):
    assert not Settings().feishu_chat_history_enabled and not Settings().feishu_chat_history_group_ids
    monkeypatch.setenv("FEISHU_CHAT_HISTORY_ENABLED", "true")
    monkeypatch.setenv("FEISHU_CHAT_HISTORY_GROUP_IDS", "oc_a, oc_b , , ")
    settings = load_settings()
    assert settings.feishu_chat_history_enabled
    assert settings.feishu_chat_history_group_ids == ("oc_a", "oc_b")
