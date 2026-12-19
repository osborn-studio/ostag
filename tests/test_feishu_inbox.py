import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from ostag.adapters.feishu import FeishuAdapter
from ostag.adapters.feishu_inbox import FeishuInbox
from ostag.config import Settings


def event(key):
    raw = json.loads(Path("examples/feishu_event.json").read_text())
    raw["header"].update(app_id="app", event_id=f"evt-{key}", token="never-persist")
    raw["event"]["message"].update(message_id=f"msg-{key}", content='{"text":"@_user_1 hello"}')
    return raw


def test_pending_recovery_scope_and_irreversible_dispatch(tmp_path):
    path = tmp_path / "inbox.sqlite3"
    inbox = FeishuInbox(path, "app")
    key = inbox.accept(event(1))
    assert path.stat().st_mode & 0o077 == 0
    assert b"never-persist" not in path.read_bytes()
    assert FeishuInbox(path, "elsewhere").pending() == []
    reopened = FeishuInbox(path, "app")
    assert reopened.pending() == [key]
    assert reopened.claim(key)["header"]["event_id"] == "evt-1"
    assert reopened.claim(key) is None
    assert b"hello" not in path.read_bytes()
    assert FeishuInbox(path, "app").pending() == []
    assert inbox.accept(event(1)) is None
    replay = event(1)
    replay["header"]["event_id"] = "different-delivery"
    assert inbox.accept(replay) is None
    other = event(1)
    other["header"]["tenant_key"] = "other"
    assert inbox.accept(other) != key


def test_refuse_shared_inbox(tmp_path):
    path = tmp_path / "inbox.sqlite3"
    path.touch()
    path.chmod(0o644)
    with pytest.raises(PermissionError):
        FeishuInbox(path, "app")


def test_unknown_cli_is_read_only_and_app_scoped(tmp_path):
    path = tmp_path / "feishu-inbox.sqlite3"
    command = [sys.executable, "-m", "ostag.main", "feishu-inbox", "unknown", "--json"]
    env = {**os.environ, "FEISHU_APP_ID": "app", "OSTAG_RUN_LEDGER_PATH": str(tmp_path / "ledger")}
    assert json.loads(subprocess.check_output(command, env=env)) == {"unknown": []}
    assert not path.exists()
    inbox = FeishuInbox(path, "app")
    inbox.accept(event(1))
    inbox.claim(inbox.accept(event(2)))
    done = inbox.accept(event(3))
    inbox.claim(done)
    inbox.handled(done)
    other = FeishuInbox(path, "different")
    raw = event(4)
    raw["header"]["app_id"] = "different"
    other.claim(other.accept(raw))
    before = path.read_bytes()
    records = json.loads(subprocess.check_output(command, env=env))["unknown"]
    assert len(records) == 1
    assert records[0]["event_id"] == "evt-2" and records[0]["message_id"] == "msg-2"
    assert set(records[0]) == {"id", "tenant", "event_id", "message_id", "received"}
    assert path.read_bytes() == before


async def test_rejected_event_logged_without_payload(tmp_path, caplog):
    adapter = FeishuAdapter(Settings())
    adapter._loop = asyncio.get_running_loop()
    adapter._inbox = FeishuInbox(tmp_path / "inbox.sqlite3", "app")
    raw = event(1)
    del raw["event"]["message"]["message_id"]
    adapter._run_live_event_handler(raw, None)
    assert "invalid Feishu event" in caplog.text
    assert "never-persist" not in caplog.text and "hello" not in caplog.text
    assert adapter._inbox.pending() == []


async def exchange(ws, key, raw=None):
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    frame = Frame(service=1, method=1, SeqID=key, LogID=key)
    for name, value in {"message_id": str(key), "trace_id": "trace", "sum": "1",
                        "seq": "0", "type": "event"}.items():
        header = frame.headers.add()
        header.key, header.value = name, value
    frame.payload = json.dumps(raw if raw is not None else event(key)).encode()
    await ws.send(frame.SerializeToString())
    while True:
        frame.ParseFromString(await asyncio.wait_for(ws.recv(), 5))
        if frame.method == 1:
            assert frame.SeqID == key
            return json.loads(frame.payload)["code"]


# Run the installed SDK in a fresh interpreter so it owns its bridge event loop.
CLIENT = """
import asyncio, sys
from pathlib import Path
from ostag.adapters.feishu import FeishuAdapter
from ostag.config import Settings
from ostag.core.runner import OSTagRunner

async def main():
    root = Path(sys.argv[1])
    config = Settings(
        audit_log=root/"audit.log", run_ledger_path=root/"ledger.jsonl", dry_run=False,
        backend="claude_cli", claude_bin=str(root/"cli"), feishu_app_id="app",
        feishu_app_secret="local", feishu_api_base_url=sys.argv[2], feishu_ws_inbox_enabled=True,
        feishu_chat_history_enabled="history" in sys.argv,
        feishu_chat_history_group_ids=("oc_demo_chat",),
    )
    stop = asyncio.Event()
    task = asyncio.create_task(FeishuAdapter(config, runner=OSTagRunner(config)).run(stop))
    while not task.done() and not (root/"stop").exists():
        await asyncio.sleep(.02)
    stop.set()
    await task

asyncio.run(main())
"""


async def test_real_sdk_ack_after_commit_reconnect_and_restart(tmp_path):
    pytest.importorskip("lark_oapi")
    from websockets.asyncio.server import serve

    path = tmp_path / "feishu-inbox.sqlite3"
    inbox = FeishuInbox(path, "app")
    inbox.accept(event(1))  # crash after commit, before scheduling
    inbox.claim(inbox.accept(event(2)))  # already dispatched, result uncertain
    cli = tmp_path / "cli"
    cli.write_text(f"#!{sys.executable}\nprint('answer')\n")
    cli.chmod(0o700)
    sockets = asyncio.Queue()
    replies = []

    async def connected(ws):
        await sockets.put(ws)
        await ws.wait_closed()

    async def respond(reader, writer):
        headers = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
        size = next(int(h.split(":")[1]) for h in headers if h.lower().startswith("content-length:"))
        body = json.loads(await reader.readexactly(size))
        url = headers[0].split()[1]
        result = {"code": 0}
        if url == "/callback/ws/endpoint":
            result["data"] = {
                "URL": f"ws://127.0.0.1:{port}/?device_id=test&service_id=1",
                "ClientConfig": {"ReconnectCount": 3, "ReconnectInterval": 1,
                                 "ReconnectNonce": 0, "PingInterval": 30},
            }
        elif url.endswith("/tenant_access_token/internal"):
            result["tenant_access_token"] = "test"
        else:
            replies.append((url.split("/")[-2], json.loads(body["content"])["text"]))
            result["data"] = {"message_id": "reply"}
        writer.write(
            b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + json.dumps(result).encode()
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async with serve(connected, "127.0.0.1", 0) as ws_server:
        port = ws_server.sockets[0].getsockname()[1]
        async with await asyncio.start_server(respond, "127.0.0.1", 0) as server:
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            startup_lock = sqlite3.connect(path)
            startup_lock.execute("BEGIN EXCLUSIVE")
            child = await asyncio.create_subprocess_exec(
                sys.executable, "-c", CLIENT, str(tmp_path), url,
                env={**os.environ, "NO_PROXY": "127.0.0.1"},
            )
            try:
                ws = await asyncio.wait_for(sockets.get(), 15)
                # Keep the write lock longer than the inbox busy timeout.
                await asyncio.sleep(0.5)
                startup_lock.rollback()
                async with asyncio.timeout(5):
                    while replies != [("msg-1", "answer")]:
                        await asyncio.sleep(.02)
                with closing(sqlite3.connect(path)) as db:
                    wrong = event(5)
                    wrong["header"]["app_id"] = "wrong"
                    missing = event(6)
                    del missing["header"]["tenant_key"]
                    assert await exchange(ws, 5, wrong) == 200
                    assert await exchange(ws, 6, missing) == 200
                    assert not db.execute(
                        "SELECT id FROM inbox WHERE event_id IN ('evt-5','evt-6')"
                    ).fetchall()
                    db.execute("BEGIN IMMEDIATE")
                    assert await exchange(ws, 3) == 500
                    assert not db.execute("SELECT id FROM inbox WHERE event_id='evt-3'").fetchall()
                    db.rollback()
                    assert await exchange(ws, 3) == 200
                    assert db.execute("SELECT id FROM inbox WHERE event_id='evt-3'").fetchone()
                await ws.close()
                resumed = await asyncio.wait_for(sockets.get(), 8)
                assert await exchange(resumed, 3) == 200
                assert await exchange(resumed, 4) == 200
                async with asyncio.timeout(6):
                    while len(replies) < 3:
                        await asyncio.sleep(.02)
                (tmp_path / "stop").touch()
                assert await asyncio.wait_for(child.wait(), 8) == 0
                assert sorted(replies) == [(f"msg-{n}", "answer") for n in (1, 3, 4)]
            finally:
                startup_lock.close()
                if child.returncode is None:
                    child.kill()
                    await child.wait()
