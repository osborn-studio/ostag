from __future__ import annotations

import asyncio

from ostag.backends.base import BackendError, ReplyStream
from ostag.backends.cli_stream import stream_cli
from ostag.backends.process import owned_cli
from ostag.config import Settings
from ostag.core.safety import scrub_environment


class ClaudeCLIBackend:
    def __init__(self, config: Settings):
        self.config = config

    async def run(self, prompt: str) -> str:
        return await self.run_raw(prompt) or "Claude CLI finished without output."

    async def run_stream(self, prompt: str, stream: ReplyStream) -> str:
        cmd = build_claude_command(self.config)
        cmd.extend(["--verbose", "--output-format", "stream-json", "--include-partial-messages"])
        return await stream_cli(cmd, self.config, stream, stdin=prompt.encode())

    async def run_raw(self, prompt: str) -> str:
        cmd = build_claude_command(self.config)
        try:
            async with owned_cli(
                *cmd,
                env=scrub_environment(extra=self.config.env_scrub_extra),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            ) as proc:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(input=prompt.encode("utf-8")),
                    timeout=self.config.agent_timeout_seconds,
                )
        except TimeoutError:
            raise BackendError(
                f"Claude CLI timed out after {self.config.agent_timeout_seconds}s."
            )

        out = stdout.decode("utf-8", errors="replace").strip()
        err = stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            raise BackendError(
                f"Claude CLI exited {proc.returncode}: {(err or out)[-3000:]}"
            )
        return out


def build_claude_command(config: Settings) -> list[str]:
    cmd = [config.claude_bin, "-p"]
    if config.claude_unsafe_mode:
        cmd.append("--dangerously-skip-permissions")
    return cmd
