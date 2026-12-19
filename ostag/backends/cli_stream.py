"""Only expose top-level answer text from the CLIs' JSONL protocols."""

import asyncio
import json

from ostag.backends.base import BackendError, ReplyStream
from ostag.backends.process import owned_cli
from ostag.config import Settings
from ostag.core.safety import scrub_environment


async def stream_cli(
    cmd: list[str], config: Settings, stream: ReplyStream, *, stdin: bytes | None = None,
) -> str:
    answer = ""
    completed = False
    async with owned_cli(
        *cmd, env=scrub_environment(extra=config.env_scrub_extra),
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        limit=config.executor_max_output_bytes,
    ) as proc:
        async with asyncio.timeout(config.agent_timeout_seconds):
            if stdin is not None:
                assert proc.stdin is not None
                proc.stdin.write(stdin)
                await proc.stdin.drain()
                proc.stdin.close()
            assert proc.stdout is not None
            async for line in proc.stdout:
                message = json.loads(line)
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
                    raise BackendError("Codex stream failed")
            if await proc.wait() != 0 or not completed or not isinstance(answer, str):
                raise BackendError("Incomplete CLI stream")
    return answer.strip()
