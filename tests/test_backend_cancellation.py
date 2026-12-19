"""Cancellation must reap the directly owned CLI child before it returns."""

from __future__ import annotations

import asyncio
import fcntl
import os
import signal
import sys
from pathlib import Path

import pytest

from ostag.backends import claude_cli, codex_cli
from ostag.backends.executor_runtime import ExecutorManifest, ExecutorProfile, ExecutorRuntime
from ostag.backends.process import owned_cli
from ostag.config import load_settings


def _backend(kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str):
    argv = [sys.executable, "-c", script]
    config = load_settings(None, audit_log=tmp_path / "audit.log", agent_timeout_seconds=30)
    if kind == "claude":
        monkeypatch.setattr(claude_cli, "build_claude_command", lambda config: argv)
        return claude_cli.ClaudeCLIBackend(config)
    if kind == "codex":
        monkeypatch.setattr(codex_cli, "build_codex_command", lambda config, prompt: argv)
        return codex_cli.CodexCLIBackend(config)
    manifest = ExecutorManifest(
        executor_id="test_cli", backend="test_cli", command=sys.executable,
        prompt_transport="stdin", resume_mode="none", artifact_mode="stdout",
        timeout_seconds=30, risk_mode="sandboxed", enabled=True, osstack_registered=False,
    )
    return ExecutorRuntime(
        ExecutorProfile(manifest, lambda prompt, resume: argv), max_output_bytes=4096
    )


@pytest.mark.parametrize("kind", ["claude", "codex", "runtime"])
async def test_cancellation_reaps_child_and_propagates(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    children = []
    real_spawn = asyncio.create_subprocess_exec

    async def capture_child(*args, **kwargs):
        proc = await real_spawn(*args, **kwargs)
        children.append(proc)
        started.set()
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture_child)
    backend = _backend(kind, tmp_path, monkeypatch, "import time; time.sleep(30)")
    task = asyncio.create_task(backend.run("hello"))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert children[0].returncode is not None, "cancelled CLI child is still running"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        for proc in children:
            if proc.returncode is None:
                proc.kill()
            await proc.communicate()


@pytest.mark.parametrize("kind", ["claude", "codex", "runtime"])
async def test_successful_child_output_is_preserved(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _backend(kind, tmp_path, monkeypatch, "print('completed normally')")
    assert await backend.run("hello") == "completed normally"


@pytest.mark.parametrize("kind", ["claude", "codex", "runtime"])
async def test_empty_output_is_preserved_for_the_caller(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _backend(kind, tmp_path, monkeypatch, "pass")
    assert await backend.run_raw("hello") == ""
    assert (await backend.run("hello")).endswith("finished without output.")


async def test_cancel_during_timeout_cleanup_wins(tmp_path: Path) -> None:
    ready, term = tmp_path / "ready", tmp_path / "term"
    script = f"""
import signal, time
from pathlib import Path
signal.signal(signal.SIGTERM, lambda *_: Path({str(term)!r}).touch())
Path({str(ready)!r}).touch()
time.sleep(15)
"""

    async def expire():
        async with owned_cli(sys.executable, "-c", script) as child:
            children.append(child)
            while not ready.exists():
                await asyncio.sleep(.01)
            raise TimeoutError

    children = []
    task = asyncio.create_task(expire())
    try:
        async with asyncio.timeout(5):
            while not term.exists():
                await asyncio.sleep(.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        assert children[0].returncode == -signal.SIGKILL
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("kind", ["claude", "codex", "runtime"])
async def test_stop_signals_group_then_kills_stubborn_descendant(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The leader exits on TERM. Its child closes the streams and refuses to
    # exit, so neither the leader's wait nor EOF proves the group is gone.
    ready = tmp_path / "ready"
    terminated = tmp_path / "term"
    lock = tmp_path / "lock"
    descendant = f"""
import fcntl, os, signal, time
from pathlib import Path
handle = open({str(lock)!r}, 'w')
fcntl.flock(handle, fcntl.LOCK_EX)
signal.signal(signal.SIGTERM, lambda *_: Path({str(terminated)!r}).touch())
Path({str(ready)!r}).write_text(str(os.getpid()))
time.sleep(15)
"""
    script = f"""
import subprocess, sys, time
subprocess.Popen([sys.executable, '-c', {descendant!r}], stdout=subprocess.DEVNULL,
                 stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
time.sleep(15)
"""
    backend = _backend(kind, tmp_path, monkeypatch, script)
    task = asyncio.create_task(backend.run("hello"))
    try:
        async with asyncio.timeout(5):
            while not ready.exists() or not ready.read_text():
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert terminated.exists()
        with lock.open() as handle:
            async with asyncio.timeout(1):
                while True:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if ready.exists() and ready.read_text() and lock.exists():
            try:
                with lock.open() as handle:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                try:
                    os.kill(int(ready.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass
