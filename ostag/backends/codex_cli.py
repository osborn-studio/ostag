from __future__ import annotations

import asyncio

from ostag.backends.base import BackendError, ReplyStream
from ostag.backends.cli_stream import stream_cli
from ostag.backends.process import owned_cli
from ostag.config import Settings
from ostag.core.safety import scrub_environment


class CodexCLIBackend:
    def __init__(self, config: Settings):
        self.config = config

    async def run(self, prompt: str) -> str:
        return await self.run_raw(prompt) or "Codex CLI finished without output."

    async def run_stream(self, prompt: str, stream: ReplyStream) -> str:
        cmd = build_codex_command(self.config, prompt)
        cmd.insert(2, "--json")
        return await stream_cli(cmd, self.config, stream)

    async def run_raw(self, prompt: str) -> str:
        cmd = build_codex_command(self.config, prompt)
        try:
            async with owned_cli(
                *cmd,
                env=scrub_environment(extra=self.config.env_scrub_extra),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            ) as proc:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(), timeout=self.config.agent_timeout_seconds
                )
        except TimeoutError:
            raise BackendError(
                f"Codex CLI timed out after {self.config.agent_timeout_seconds}s."
            )

        out = stdout.decode("utf-8", errors="replace").strip()
        err = stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            raise BackendError(
                f"Codex CLI exited {proc.returncode}: {(err or out)[-3000:]}"
            )
        return out


def build_codex_command(config: Settings, prompt: str) -> list[str]:
    cmd = [config.codex_bin, "exec", prompt]
    if config.codex_unsafe_mode:
        cmd.insert(2, "--dangerously-bypass-approvals-and-sandbox")
    return cmd
