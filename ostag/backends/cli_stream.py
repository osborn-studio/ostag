"""Only expose top-level answer text from the CLIs' JSONL protocols."""

import asyncio
import json
from contextlib import asynccontextmanager

from ostag.backends.base import BackendError, ReplyStream
from ostag.backends.process import owned_cli
from ostag.config import Settings
from ostag.core.safety import redact_secrets, scrub_environment


async def _events(reader: asyncio.StreamReader):
    """Skip an entire oversized tool record, including any JSON-looking suffix."""
    skipping = False
    while True:
        try:
            line = await reader.readuntil(b"\n")
        except asyncio.LimitOverrunError as exc:
            await reader.readexactly(exc.consumed)
            skipping = True
            continue
        except asyncio.IncompleteReadError as exc:
            if not exc.partial:
                return
            line = exc.partial
        if skipping:
            skipping = False
            continue
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(message, dict):
            yield message


@asynccontextmanager
async def _diagnostics(reader: asyncio.StreamReader):
    async def drain() -> str:
        tail = b""
        while chunk := await reader.read(65536):
            tail = (tail + chunk)[-4096:]
        return redact_secrets(tail.decode(errors="replace").strip())[-800:]

    task = asyncio.create_task(drain())
    try:
        yield task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def stream_cli(
    cmd: list[str], config: Settings, stream: ReplyStream, *, stdin: bytes | None = None,
) -> str:
    answer = ""
    completed = False
    failed = False
    async with owned_cli(
        *cmd, env=scrub_environment(extra=config.env_scrub_extra),
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        limit=config.executor_max_output_bytes,
    ) as proc:
        assert proc.stderr is not None
        async with asyncio.timeout(config.agent_timeout_seconds), _diagnostics(proc.stderr) as errors:
            if stdin is not None:
                assert proc.stdin is not None
                proc.stdin.write(stdin)
                await proc.stdin.drain()
                proc.stdin.close()
            assert proc.stdout is not None
            async for message in _events(proc.stdout):
                kind = message.get("type")
                if stdin is not None:  # Claude Code
                    if message.get("parent_tool_use_id"):
                        continue
                    if kind == "result":
                        completed = not message.get("is_error") and message.get("subtype") == "success"
                        answer = message.get("result") or ""
                    elif kind == "stream_event":
                        event = message["event"]
                        delta = event.get("delta") or {}
                        if event["type"] == "content_block_delta" and delta.get("type") == "text_delta":
                            await stream.text(delta["text"])
                        elif (event["type"] == "content_block_start"
                              and event["content_block"]["type"] == "tool_use"):
                            await stream.flush()
                elif kind == "item.completed" and message["item"]["type"] == "agent_message":
                    answer = message["item"]["text"]
                    await stream.text(answer)
                elif kind == "item.started":
                    await stream.flush()
                elif kind == "turn.completed":
                    completed = True
                elif kind in {"error", "turn.failed"}:
                    failed = True
            if await proc.wait() != 0 or failed or not completed or not isinstance(answer, str):
                raise BackendError(f"Incomplete CLI stream (exit {proc.returncode}): {await errors}")
    return answer.strip()
