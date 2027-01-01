"""#452 B5 — the Telegram interface keeps the event loop running while another
connection holds the SQLite write lock, and chat bindings survive use from threads.

Real orchestrator, real file-backed ``MeshDB``, real handlers, a fake bot. No
backend/CLI and nothing contacts Telegram.
"""

import asyncio
import shutil
import threading
import time
import types

import httpx
import pytest

import src.services.session_store as session_store_module
from config import config
from src.control import control_api
from src.control import turn_admission as ta
from src.core.interfaces import SessionStatus as SS
from tests.test_agent_inbox_delivery import _add_session, _env, _rows
from tests.test_case_ops_offloop import _loop_calls
from tests.test_turn_queue_4b import _wire
from tests.test_turn_queue_producer1 import _managed_rows, _no_cli_spawn  # noqa: F401
from tests.test_wake_dispatcher_offloop import MAX_GAP_SEC, _run_under_write_lock

CHAT: int = 100


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ta, "ALLOWANCE", ta.SharedWaitingAllowance())
    monkeypatch.setattr(session_store_module, "_BINDINGS_FILE", tmp_path / "active_bindings.json")


class _Bot:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_message(self, chat_id, text, **_kw):
        self.sent.append(text)

    async def get_file(self, _file_id):
        async def download_to_drive(custom_path):
            custom_path.write_bytes(b"x")

        return types.SimpleNamespace(download_to_drive=download_to_drive)


class _Message:
    def __init__(self) -> None:
        self.replies: list[str] = []
        self.caption = ""
        self.photo = None
        self.document = types.SimpleNamespace(file_id="f1", file_name="a.txt", file_size=1)

    async def reply_text(self, text, **_kw):
        self.replies.append(text)


class _Query:
    def __init__(self, data: str, replies: list[str]) -> None:
        self.data = data
        self.replies = replies

    async def answer(self):
        return None

    async def edit_message_text(self, text, **_kw):
        self.replies.append(text)


class _Update:
    def __init__(self, data: str = "") -> None:
        self.effective_user = types.SimpleNamespace(id=1)
        self.effective_chat = types.SimpleNamespace(id=CHAT)
        self.message = _Message()
        self.callback_query = _Query(data, self.message.replies)


def _context(*args):
    return types.SimpleNamespace(args=list(args), bot=_Bot())


def _bot(tmp_path, monkeypatch):
    """``sess-1`` managed, ``old`` unmanaged (the legacy cancel branch), ``done``
    closed; the chat is bound to ``sess-1``."""
    from src.telegram.interface import TelegramInterface

    db, o = _env(tmp_path, monkeypatch)
    _wire(o)
    _add_session(db, "old")
    db.unenroll_session_drained("old")
    _add_session(db, "done", status=SS.CLOSED)
    with db._write() as conn:
        conn.execute("UPDATE sessions SET last_task_id='t-old' WHERE session_id='old'")
        conn.execute("UPDATE sessions SET backend_session_id='b-1' WHERE session_id='sess-1'")
    o._task_cancel_events = {"t-old": asyncio.Event()}
    o.running = False
    o.component_status = {"claude_available": True}
    o.worker_tasks = []
    o.task_results = {}
    o.llama_mediator = types.SimpleNamespace(get_status=lambda probe: {})
    o.telegram_interface = None
    monkeypatch.setattr(config.mesh, "enabled", True)

    bot = TelegramInterface("", o, allowed_users=[1])
    bot.session_store = o.session_store
    bot.app = types.SimpleNamespace(bot=_Bot())
    bot.is_running = True

    async def inspect(*_a, **_kw):
        return {"dirs": [], "success": True}

    monkeypatch.setattr(bot, "_inspect", inspect)
    monkeypatch.setattr(
        bot,
        "_path_resolver",
        lambda: types.SimpleNamespace(
            base_cwd=str(tmp_path),
            allowed_root=str(tmp_path),
            resolve_session_path=lambda _p: types.SimpleNamespace(
                ok=True, resolved_path=str(tmp_path)
            ),
        ),
    )
    (tmp_path / "repo-a").mkdir(exist_ok=True)
    o.session_store.bind(CHAT, "sess-1")
    return db, o, bot


def _session_ids(db) -> set[str]:
    return {r["session_id"] for r in _rows(db, "SELECT session_id FROM sessions")}


def _row(db, session_id: str) -> dict:
    return _rows(db, "SELECT * FROM sessions WHERE session_id = ?", session_id)[0]


# --- the loop keeps running --------------------------------------------------


def _stall(db, handler) -> tuple[float, list[str]]:
    update = _Update()
    gap = _run_under_write_lock(db, lambda: handler(update))
    return gap, update.message.replies


def test_wizard_create_button_keeps_the_loop_running(tmp_path, monkeypatch):
    db, _o, bot = _bot(tmp_path, monkeypatch)
    before = _session_ids(db)
    update = _Update("session_new_repo:claude:__local__:0")
    gap = _run_under_write_lock(db, lambda: bot._handle_session_new_callback(update, _context()))
    assert gap < MAX_GAP_SEC
    assert len(_session_ids(db) - before) == 1


def test_session_new_keeps_the_loop_running(tmp_path, monkeypatch):
    db, _o, bot = _bot(tmp_path, monkeypatch)
    before = _session_ids(db)
    gap, replies = _stall(db, lambda u: bot._handle_session_new(u, _context("claude", "x")))
    assert gap < MAX_GAP_SEC
    (new,) = _session_ids(db) - before
    assert bot.session_store.bound_session_id(CHAT) == new
    assert "Session created" in replies[-1]


def test_model_keeps_the_loop_running(tmp_path, monkeypatch):
    db, _o, bot = _bot(tmp_path, monkeypatch)
    gap, replies = _stall(db, lambda u: bot._handle_model_command(u, _context("sonnet")))
    assert gap < MAX_GAP_SEC
    assert _row(db, "sess-1")["model"]
    assert "Model set to" in replies[-1]


def test_session_cancel_keeps_the_loop_running(tmp_path, monkeypatch):
    db, _o, bot = _bot(tmp_path, monkeypatch)
    gap, replies = _stall(db, lambda u: bot._handle_session_cancel(u, _context("old")))
    assert gap < MAX_GAP_SEC
    assert _row(db, "old")["status"] == SS.CANCELLED.value
    assert "Cancellation requested for `t-old`" in replies[-1]


def test_session_restore_keeps_the_loop_running(tmp_path, monkeypatch):
    db, _o, bot = _bot(tmp_path, monkeypatch)
    gap, replies = _stall(db, lambda u: bot._handle_session_restore(u, _context("done")))
    assert gap < MAX_GAP_SEC
    assert _row(db, "done")["status"] == SS.IDLE.value
    assert bot.session_store.bound_session_id(CHAT) == "done"
    assert "Switched to this session" in replies[-1]


def test_buffered_message_keeps_the_loop_running_while_the_store_is_slow(tmp_path, monkeypatch):
    """The interface only reads here (admission writes, and was already threaded),
    and a WAL read does not wait for the write lock: a slow read stands in."""
    db, o, bot = _bot(tmp_path, monkeypatch)
    real = o.session_store.get
    slowed: list[bool] = []

    def slow(session_id, **kw):
        if not slowed:
            slowed.append(True)
            time.sleep(1.5)
        return real(session_id, **kw)

    monkeypatch.setattr(o.session_store, "get", slow)
    gap = _run_under_write_lock(
        db,
        lambda: bot._submit_buffered_instruction(
            chat_id=CHAT, user_id=1, message_text="please do it"
        ),
    )
    assert gap < MAX_GAP_SEC
    assert [r["session_id"] for r in _managed_rows(db)] == ["sess-1"]


# --- no handler does database work on the loop -------------------------------


def _doc(bot, u):
    return bot._handle_document(u, _context())


def _doc_caption(bot, u):
    u.message.caption = "read this file"
    return bot._handle_document(u, _context())


HANDLERS = {
    "buffered": lambda b, u: b._submit_buffered_instruction(
        chat_id=CHAT, user_id=1, message_text="please do it"
    ),
    "task": lambda b, u: b._queue_instruction(u, "please do it", b.session_store_session),
    "run": lambda b, u: b._handle_run_command(u, _context("please", "do")),
    "say": lambda b, u: b._handle_say_command(u, _context("please", "do")),
    "document": _doc,
    "document_caption": _doc_caption,
    "compact": lambda b, u: b._handle_compact(u, _context()),
    "jobs": lambda b, u: b._handle_jobs_command(u, _context()),
    "nodes": lambda b, u: b._handle_nodes_command(u, _context()),
    "node": lambda b, u: b._handle_node_detail_command(u, _context("worker-a")),
    "status": lambda b, u: b._handle_status_command(u, _context()),
    "model": lambda b, u: b._handle_model_command(u, _context()),
    "model_set": lambda b, u: b._handle_model_set_callback(u, _context()),
    "cancel_managed": lambda b, u: b._handle_cancel_command(u, _context()),
    "cancel_task": lambda b, u: b._handle_cancel_command(u, _context("t-unknown")),
    "session_cancel": lambda b, u: b._handle_session_cancel(u, _context()),
    "session_cancel_legacy": lambda b, u: b._handle_session_cancel(u, _context("old")),
    "session_close": lambda b, u: b._handle_session_close(u, _context()),
    "session_closed": lambda b, u: b._handle_session_closed(u, _context()),
    "session_dirs": lambda b, u: b._handle_session_dirs(u, _context()),
    "session_dirs_path": lambda b, u: b._handle_session_dirs(u, _context("repo-a")),
    "session_list": lambda b, u: b._handle_session_list(u, _context()),
    "session_new": lambda b, u: b._handle_session_new(u, _context("claude", "x")),
    "session_new_node": lambda b, u: b._handle_session_new(
        u, _context("claude", "worker-a", "nope")
    ),
    "session_new_legacy": lambda b, u: b._handle_session_new_legacy(u, _context("claude", "x")),
    "session_status": lambda b, u: b._handle_session_status(u, _context()),
    "session_resume": lambda b, u: b._handle_session_resume(u, _context()),
    "session_use": lambda b, u: b._handle_session_use(u, _context("sess-1")),
    "session_use_list": lambda b, u: b._handle_session_use(u, _context()),
    "session_use_legacy": lambda b, u: b._handle_session_use_legacy(u, _context("sess-1")),
    "picker": lambda b, u: b._handle_session_picker_callback(u, _context()),
    "wizard_backend": lambda b, u: b._handle_session_new_callback(u, _context()),
    "wizard_node": lambda b, u: b._handle_session_new_callback(u, _context()),
    "wizard_back": lambda b, u: b._handle_session_new_callback(u, _context()),
    "wizard_repo": lambda b, u: b._handle_session_new_callback(u, _context()),
    "restore": lambda b, u: b._handle_session_restore(u, _context("done")),
    "restore_list": lambda b, u: b._handle_session_restore(u, _context()),
    "restore_button": lambda b, u: b._handle_session_restore_callback(u, _context()),
    "git_status": lambda b, u: b._handle_git_status(u, _context()),
    "commit": lambda b, u: b._handle_git_commit(u, _context()),
    "commit_all": lambda b, u: b._handle_git_commit_all(u, _context()),
    "progress": lambda b, u: b._handle_progress_command(u, _context()),
    "notify": lambda b, u: b.notify_completion("t-old", "done", chat_id=CHAT),
}

CALLBACK_DATA = {
    "model_set": "model_set:sess-1:__default__",
    "picker": "session_use:sess-1",
    "wizard_backend": "session_new_backend:claude",
    "wizard_node": "session_new_node:claude:worker-a",
    "wizard_back": "session_new_back:node:claude",
    "wizard_repo": "session_new_repo:claude:__local__:0",
    "restore_button": "session_restore:done",
}


@pytest.mark.parametrize("name", sorted(HANDLERS))
def test_handler_leaves_no_database_work_on_the_loop(tmp_path, monkeypatch, name):
    db, _o, bot = _bot(tmp_path, monkeypatch)
    bot.session_store_session = bot.session_store.get("sess-1")
    update = _Update(CALLBACK_DATA.get(name, ""))
    try:
        assert _loop_calls(db, monkeypatch, lambda: HANDLERS[name](bot, update)) == []
    finally:
        shutil.rmtree(tmp_path / "uploads", ignore_errors=True)
    # A handler that failed early would pass the check above for nothing.
    said = update.message.replies + bot.app.bot.sent
    assert said or name == "notify"
    assert not [text for text in said if "Failed to" in text or "Access denied" in text]


# --- bindings ----------------------------------------------------------------


def test_two_concurrent_binds_both_survive(tmp_path, monkeypatch):
    _db, o, _bot_ = _bot(tmp_path, monkeypatch)
    real = o.session_store._load_bindings

    def slow():
        bindings = real()
        time.sleep(0.2)
        return bindings

    monkeypatch.setattr(o.session_store, "_load_bindings", slow)
    threads = [
        threading.Thread(target=o.session_store.bind, args=(chat, "sess-1")) for chat in (7, 8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert set(real()) == {str(CHAT), "7", "8"}


def test_bind_during_the_cleanup_of_a_closed_session_survives(tmp_path, monkeypatch):
    _db, o, _bot_ = _bot(tmp_path, monkeypatch)
    store = o.session_store
    store.bind(CHAT, "done")
    real = store.get

    def get(session_id, **kw):
        session = real(session_id, **kw)
        if session_id == "done":
            store.bind(CHAT, "sess-1")
        return session

    monkeypatch.setattr(store, "get", get)
    active = store.get_active(CHAT)
    assert active is not None and active.session_id == "sess-1"
    assert store.bound_session_id(CHAT) == "sess-1"


def test_closed_binding_is_cleaned_up(tmp_path, monkeypatch):
    _db, o, _bot_ = _bot(tmp_path, monkeypatch)
    o.session_store.bind(CHAT, "done")
    assert o.session_store.get_active(CHAT) is None
    assert o.session_store.bound_session_id(CHAT) is None


# --- a flush in progress -------------------------------------------------------


def test_message_and_session_switch_during_a_flush(tmp_path, monkeypatch):
    """The first message goes where the chat pointed when its flush began; the one
    that arrives meanwhile goes to the new session. Each exactly once."""
    db, o, bot = _bot(tmp_path, monkeypatch)
    _add_session(db, "sess-2")
    monkeypatch.setattr(config.system, "telegram_message_buffer_sec", 0)
    entered, release = threading.Event(), threading.Event()
    real = o.session_store.open_binding

    def held(chat_id, session_id):
        if not entered.is_set():
            entered.set()
            release.wait(5)
        return real(chat_id, session_id)

    monkeypatch.setattr(o.session_store, "open_binding", held)

    async def run():
        first = asyncio.create_task(bot._buffer_message(_Update(), "first message"))
        await asyncio.to_thread(entered.wait, 5)
        o.session_store.bind(CHAT, "sess-2")
        await bot._buffer_message(_Update(), "second message")
        release.set()
        await first

    asyncio.run(run())
    turns = [(r["session_id"], r["prompt"]) for r in _managed_rows(db)]
    assert sorted(s for s, _ in turns) == ["sess-1", "sess-2"]
    for session_id, word in (("sess-1", "first message"), ("sess-2", "second message")):
        (prompt,) = [p for s, p in turns if s == session_id]
        assert word in prompt


# --- the session stop route ----------------------------------------------------


def test_stop_route_sets_the_cancel_event_on_the_loop_thread(tmp_path, monkeypatch):
    db, o, _bot_ = _bot(tmp_path, monkeypatch)
    seen: list[threading.Thread] = []

    class _Event(asyncio.Event):
        def set(self):
            seen.append(threading.current_thread())
            super().set()

    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "tok")
    monkeypatch.setattr(control_api, "_db", lambda: db)
    app = control_api.build_control_api(o)

    async def run():
        o._task_cancel_events = {"t-old": _Event()}
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            response = await client.post(
                "/api/sessions/old/stop", headers={"Authorization": "Bearer tok"}
            )
        return response, threading.current_thread()

    response, loop_thread = asyncio.run(run())
    assert response.json() == {"ok": True, "cancelled": True, "task_id": "t-old"}
    assert seen == [loop_thread]
    assert _row(db, "old")["status"] == SS.CANCELLED.value
