"""Cancellation must reap the directly owned CLI child before it returns."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from ostag.backends import claude_cli, codex_cli
from ostag.backends.executor_runtime import ExecutorManifest, ExecutorProfile, ExecutorRuntime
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
