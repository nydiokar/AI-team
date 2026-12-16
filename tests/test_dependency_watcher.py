"""Offline dependency contracts; no agent CLI or live service is started."""

import asyncio
from pathlib import Path

import pytest
from watchdog.observers.api import BaseObserver, EventEmitter

from src.services.file_watcher import FileWatcher, TaskFileHandler


@pytest.mark.parametrize("publication", ["existing", "create", "rename", "modify"])
async def test_linux_watcher_delivers_task_and_stops(
    tmp_path: Path,
    publication: str,
) -> None:
    """Exercise the real observer, thread handoff, debounce and cleanup."""
    target: Path = tmp_path / "example.task.md"
    if publication == "existing":
        target.write_text("task", encoding="utf-8")
    received: list[str] = []
    delivered: asyncio.Event = asyncio.Event()

    def callback(path: str) -> None:
        received.append(path)
        delivered.set()

    watcher: FileWatcher = FileWatcher(str(tmp_path))
    observer: BaseObserver | None = None
    emitters: tuple[EventEmitter, ...] = ()
    try:
        watcher.start(callback)
        assert isinstance(watcher.observer, BaseObserver)
        observer = watcher.observer
        emitters = tuple(observer.emitters)
        assert watcher.is_running()
        if publication == "rename":
            staging: Path = tmp_path / "upload.tmp"
            staging.write_text("task", encoding="utf-8")
            staging.rename(target)
        elif publication != "existing":
            target.write_text("task", encoding="utf-8")
            if publication == "modify":
                target.write_text("updated task", encoding="utf-8")
        (tmp_path / "ignored.md").write_text("not a task", encoding="utf-8")
        await asyncio.wait_for(delivered.wait(), timeout=5)
        # Existing code can schedule several callbacks from the initial burst.
        # Once settled, processed_files must suppress subsequent modifications.
        await asyncio.sleep(0.6)
        initial_count: int = len(received)
        assert set(received) == {str(target)}
        target.write_text("duplicate modification", encoding="utf-8")
        await asyncio.sleep(0.6)
        assert len(received) == initial_count
    finally:
        watcher.stop()
    assert not watcher.is_running()
    assert observer is not None
    assert not observer.is_alive()
    assert all(not emitter.is_alive() for emitter in emitters)


async def test_watcher_dispatches_coroutine_callback() -> None:
    loop = asyncio.get_running_loop()
    delivered: asyncio.Future[str] = loop.create_future()

    async def callback(path: str) -> None:
        await asyncio.sleep(0)
        delivered.set_result(path)

    handler = TaskFileHandler(callback, loop)
    handler._process_file("example.task.md")
    assert await asyncio.wait_for(delivered, timeout=1) == "example.task.md"


async def test_gateway_resolves_watched_path_off_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from types import SimpleNamespace

    import src.orchestrator as orchestrator

    event_loop_thread = threading.get_ident()
    calls: list[int] = []

    def resolve() -> str:
        calls.append(threading.get_ident())
        return "/normalized/task.md"

    monkeypatch.setattr(orchestrator, "Path", lambda _: SimpleNamespace(resolve=resolve))
    gateway = SimpleNamespace(_inflight_paths={"/normalized/task.md"})
    await orchestrator.TaskOrchestrator._handle_new_task_file(gateway, "task.md")
    assert len(calls) == 1
    assert calls[0] != event_loop_thread
