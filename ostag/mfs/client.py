from __future__ import annotations

import asyncio
import logging

from ostag.backends.process import owned_cli
from ostag.config import Settings
from ostag.core.safety import scrub_environment
from ostag.mfs.helpers import build_mfs_search_command

logger = logging.getLogger(__name__)


class MFSClient:
    def __init__(self, config: Settings):
        self.config = config

    async def search(self, query: str) -> list[str]:
        if not self.config.mfs_enabled:
            return []

        results: list[str] = []
        for scope in self.config.mfs_allowed_scopes:
            cmd = build_mfs_search_command(self.config, query, scope)
            try:
                async with owned_cli(
                    *cmd,
                    env=scrub_environment(extra=self.config.env_scrub_extra),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                ) as proc:
                    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15)
            except Exception as exc:  # noqa: BLE001
                logger.warning("MFS search failed for scope %s: %s", scope, exc)
                continue
            if proc.returncode != 0:
                logger.warning("MFS search failed: %s", stderr.decode(errors="replace")[:1000])
                continue
            text = stdout.decode("utf-8", errors="replace").strip()
            if text:
                results.append(text)
        return results[: self.config.mfs_max_results]
