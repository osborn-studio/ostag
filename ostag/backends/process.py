"""Own one POSIX process group for the lifetime of a CLI exchange."""

import asyncio
import os
import signal
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    # A leader may already have exited, leaving descendants holding pipes or
    # continuing work with their streams closed. Check the group, not the leader.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
        deadline = asyncio.get_running_loop().time() + 0.5
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.025)
            os.killpg(proc.pid, 0)
        os.killpg(proc.pid, signal.SIGKILL)

    # Release paused readers too. A detached descendant retaining a pipe must
    # not hold cancellation hostage. asyncio's child watcher reaps the leader.
    with suppress(TimeoutError, BrokenPipeError, ConnectionResetError):
        await asyncio.wait_for(proc.communicate(), timeout=1)


@asynccontextmanager
async def owned_cli(*argv: str, **options: Any) -> AsyncIterator[asyncio.subprocess.Process]:
    spawn = asyncio.create_task(
        asyncio.create_subprocess_exec(*argv, start_new_session=True, **options)
    )
    try:
        yield await asyncio.shield(spawn)
    except BaseException:
        # Cancellation can race with spawn, or arrive again during the grace
        # period. Never abandon the handle or let a second stop skip SIGKILL.
        async def cleanup() -> None:
            try:
                proc = await spawn
            except Exception:
                return  # Spawn failed. Preserve the original error.
            await _terminate(proc)

        pending = asyncio.create_task(cleanup())
        cancelled = None
        while not pending.done():
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError as exc:
                cancelled = exc
        pending.result()
        if cancelled is not None:
            raise cancelled
        raise
