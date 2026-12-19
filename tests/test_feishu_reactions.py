import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from ostag.adapters.feishu import FeishuAdapter
from ostag.work_monitor.transport import TransportError
from tests.test_chat_terminal import cli_runner, terminal, wait_for_file


@asynccontextmanager
async def chat(tmp_path, code, *, mode="", enabled=True):
    """Run the live adapter against a loopback HTTP server and a real CLI."""
    calls = []
    replied = asyncio.Event()
    raw = json.loads(Path("examples/feishu_event.json").read_text())
    base = "/open-apis/im/v1/messages/om_demo_message"

    async def respond(reader, writer):
        headers = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
        method, path, _ = headers[0].split()
        length = next(
            (int(h.split(":")[1]) for h in headers if h.lower().startswith("content-length:")), 0
        )
        body = json.loads(await reader.readexactly(length) or b"{}")
        response = {"code": 0}
        status = b"200 OK"
        if path.endswith("/tenant_access_token/internal"):
            response["tenant_access_token"] = "token"
            response["expire"] = 3600
            if mode == "cache" or mode.startswith("expired"):
                calls.append("auth")
        elif path == "/open-apis/bot/v3/info":
            response["bot"] = {"open_id": "ou_bot"}
            if mode == "cache":
                calls.append("identity")
        elif "Authorization: Bearer token" not in headers:
            calls.append("unauthorized")
        elif (method, path) == ("POST", base + "/reply"):
            calls.append("reply")
            replied.set()
            if mode in {"expired-reply", "expired-http"}:
                response = {"code": 99991663}
                if mode == "expired-http":
                    status = b"400 Bad Request"
            elif mode == "lost":
                response = None
            else:
                response["data"] = {"message_id": "reply-id"}
        elif (method, path) == ("POST", base + "/reactions"):
            emoji = body["reaction_type"]["emoji_type"]
            calls.append(emoji)
            (tmp_path / emoji).touch()
            if mode == "expired-reaction":
                response = {"code": 99991663}
            elif mode == "denied":
                response = {"code": 99991672}
            else:
                if mode == "late":
                    await asyncio.wait_for(replied.wait(), 4)
                response["data"] = {"reaction_id": f"own/{emoji}"}
        elif method == "DELETE" and path.startswith(base + "/reactions/own%2F"):
            calls.append("remove " + path.split("%2F")[1])
            if mode == "slow":
                await wait_for_file(tmp_path / "release")
            if mode == "retry" and calls[-1] == "remove OnIt" and calls.count("remove OnIt") == 1:
                response = None
        else:
            calls.append(f"unexpected {method} {path}")
        if response is not None:
            writer.write(
                b"HTTP/1.1 " + status + b"\r\nConnection: close\r\n\r\n" + json.dumps(response).encode()
            )
            await writer.drain()
        writer.close()
        await writer.wait_closed()

    async with await asyncio.start_server(respond, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        runner = cli_runner(
            tmp_path, code, dry_run=False, feishu_app_id="app", feishu_app_secret="test",
            feishu_api_base_url=f"http://127.0.0.1:{port}",
            feishu_chat_stop_enabled=mode in {"retry", "direct"},
            feishu_chat_reactions_enabled=enabled,
        )
        yield FeishuAdapter(runner.config), runner, raw, calls


def after(tmp_path, emoji):
    return f"""
from pathlib import Path
import time
for _ in range(400):
    if Path({str(tmp_path / emoji)!r}).exists():
        break
    time.sleep(.01)
else:
    raise SystemExit(1)
"""


@pytest.mark.parametrize("fail", [False, True])
async def test_execution_and_completion_are_distinct(tmp_path, fail):
    code = after(tmp_path, "OnIt") + ("raise SystemExit(1)" if fail else "print('answer')")
    async with chat(tmp_path, code) as (adapter, runner, raw, calls):
        await asyncio.gather(*(adapter._handle_live_event(raw, runner) for _ in range(2)))
        assert calls == ["Get", "remove Get", "OnIt", "reply", "remove OnIt"] + (
            [] if fail else ["DONE"]
        )
        assert terminal(runner, runner.last_run_id) == ("failed" if fail else "succeeded")


@pytest.mark.parametrize("mode", ["late", "denied", "lost"])
async def test_reaction_does_not_block_or_certify_unconfirmed_delivery(tmp_path, mode):
    code = after(tmp_path, "Get") + "print('answer')"
    async with chat(tmp_path, code, mode=mode) as (adapter, runner, raw, calls):
        if mode == "lost":
            with pytest.raises(ConnectionError):
                await adapter._handle_live_event(raw, runner)
            assert terminal(runner, runner.last_run_id) == "unknown"
            assert calls == ["Get", "reply", "remove Get"]
        else:
            await adapter._handle_live_event(raw, runner)
            assert terminal(runner, runner.last_run_id) == "succeeded"
            assert calls == ["Get", "reply"] + (["remove Get", "DONE"] if mode == "late" else [])


async def test_stop_clears_working_reaction(tmp_path):
    async with chat(tmp_path, "import time; time.sleep(30)", mode="retry") as ctx:
        adapter, runner, raw, calls = ctx
        task = asyncio.create_task(adapter._handle_live_event(raw, runner))
        await wait_for_file(tmp_path / "OnIt")
        original = await adapter.normalize_event(raw)
        await runner.handle_event(replace(original, message_id="stop", text="/stop"))
        await task
        assert terminal(runner, runner.last_run_id) == "cancelled"
        assert calls == ["Get", "remove Get", "OnIt", "reply", "remove OnIt", "remove OnIt"]


@pytest.mark.parametrize("skip", ["disabled", "other", "private", "direct"])
async def test_no_reactions_for_other_messages(tmp_path, skip):
    async with chat(tmp_path, "print('answer')", mode=skip, enabled=skip != "disabled") as ctx:
        adapter, runner, raw, calls = ctx
        message = raw["event"]["message"]
        if skip == "other":
            message["mentions"][0]["id"]["open_id"] = "ou_same_name"
            message["content"] = '{"text":"@_user_1 hello"}'
        if skip == "private":
            message["chat_type"] = "p2p"
        if skip == "direct":
            message["content"] = '{"text":"@_user_1 /stop"}'
        await adapter._handle_live_event(raw, runner)
        assert calls == ["reply"]


async def test_renamed_bot_uses_cached_identity_and_expiring_token(tmp_path):
    code = after(tmp_path, "Get") + "print('answer')"
    async with chat(tmp_path, code, mode="cache") as (adapter, runner, raw, calls):
        raw["event"]["message"]["mentions"][0]["name"] = "renamed"
        await adapter._handle_live_event(raw, runner)
        assert calls == ["auth", "identity", "Get", "reply", "remove Get", "DONE"]
        assert await adapter._bot_identity(await adapter._tenant_access_token()) == "ou_bot"
        assert calls.count("identity") == calls.count("auth") == 1
        adapter._token_deadline = 0
        await adapter._tenant_access_token()
        assert calls.count("auth") == 2


async def test_slow_reaction_cleanup_does_not_block_shutdown(tmp_path):
    code = after(tmp_path, "Get") + "print('answer')"
    async with chat(tmp_path, code, mode="slow") as (adapter, runner, raw, calls):
        await asyncio.wait_for(adapter._handle_live_event(raw, runner), 3)
        await asyncio.wait_for(adapter.stop(), 1.5)
        assert adapter._reaction_tasks and calls[-1] == "remove Get"
        (tmp_path / "release").touch()
        await asyncio.gather(*adapter._reaction_tasks)
        assert calls[-1] == "DONE"


async def test_shutdown_drains_reactions_that_finish_during_grace_period(tmp_path):
    code = after(tmp_path, "Get") + "print('answer')"
    async with chat(tmp_path, code, mode="slow") as (adapter, runner, raw, calls):
        await adapter._handle_live_event(raw, runner)
        stopping = asyncio.create_task(adapter.stop())
        await asyncio.sleep(0)
        assert not stopping.done()
        (tmp_path / "release").touch()
        await stopping
        assert not adapter._reaction_tasks and calls[-1] == "DONE"


@pytest.mark.parametrize("mode", ["expired-reply", "expired-http", "expired-reaction"])
async def test_expired_token_invalidated_without_replaying_post(tmp_path, mode):
    code = after(tmp_path, "Get") + "print('answer')"
    async with chat(tmp_path, code, mode=mode) as (adapter, runner, raw, calls):
        if mode == "expired-reaction":
            await adapter._handle_live_event(raw, runner)
            await adapter._tenant_access_token()
            assert calls.count("auth") == 2
            assert [call for call in calls if call != "auth"] == ["Get", "reply"]
        else:
            with pytest.raises(TransportError):
                await adapter.reply(await adapter.normalize_event(raw), "answer")
            await adapter._tenant_access_token()
            assert calls == ["auth", "reply", "auth"]
