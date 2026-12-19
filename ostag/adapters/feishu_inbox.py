"""Durable admission for the synchronous Feishu WebSocket callback."""

import json
import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path


class InvalidFeishuEvent(ValueError):
    """Permanent rejection. Retrying the same envelope cannot repair it."""


def _private_file(path: Path, *, create: bool) -> os.stat_result:
    flags = os.O_RDWR | os.O_CREAT if create else os.O_RDONLY
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise PermissionError("Feishu inbox must be a private file")
        return info
    finally:
        os.close(fd)


def list_unknown(path: Path, app_id: str) -> list[dict]:
    """Read only this app's dispatch metadata, including any still in flight."""
    try:
        if not _private_file(path, create=False).st_size:
            return []
    except FileNotFoundError:
        return []
    uri = path.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.35)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(
            "SELECT id,tenant,event_id,message_id,received FROM inbox "
            "WHERE app=? AND state='unknown' ORDER BY id DESC", (app_id,),
        )]


class FeishuInbox:
    def __init__(self, path: Path, app_id: str):
        self.path = path
        self.app_id = app_id
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Only pending rows contain message content. Never share their DB.
        _private_file(path, create=True)
        self._ready = False

    @contextmanager
    def _transaction(self):
        # Defer schema work so a startup lock is covered by recovery retries.
        with closing(sqlite3.connect(self.path, timeout=0.35)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            if not self._ready:
                self._create_schema(db)
            yield db
        self._ready = True

    @staticmethod
    def _create_schema(db: sqlite3.Connection) -> None:
        db.execute("""
            CREATE TABLE IF NOT EXISTS inbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                app TEXT NOT NULL, tenant TEXT NOT NULL,
                event_id TEXT NOT NULL, message_id TEXT NOT NULL,
                payload TEXT, state TEXT NOT NULL DEFAULT 'pending',
                received INTEGER NOT NULL DEFAULT (unixepoch()),
                UNIQUE(app, tenant, event_id), UNIQUE(app, tenant, message_id)
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS inbox_age ON inbox(received)")

    def accept(self, raw: dict) -> int | None:
        if not isinstance(raw, dict):
            raise InvalidFeishuEvent("invalid envelope")
        header, event = raw.get("header"), raw.get("event")
        if not isinstance(header, dict) or not isinstance(event, dict):
            raise InvalidFeishuEvent("missing header or event")
        if header.get("app_id") != self.app_id:
            raise InvalidFeishuEvent("application mismatch")
        message, sender = event.get("message"), event.get("sender")
        if not isinstance(message, dict) or not isinstance(sender, dict):
            raise InvalidFeishuEvent("missing message or sender")
        sender_id = sender.get("sender_id", {})
        if not isinstance(sender_id, dict):
            raise InvalidFeishuEvent("invalid sender")
        actor = sender_id.get("open_id") or sender_id.get("user_id") or sender.get("open_id")
        tenant, event_id = header.get("tenant_key"), header.get("event_id")
        message_id = message.get("message_id")
        if not all(isinstance(v, str) and v for v in (
            tenant, event_id, message_id, message.get("chat_id"), actor,
        )):
            raise InvalidFeishuEvent("missing event identity")
        # In particular, do not persist the event verification token.
        payload = json.dumps({
            "header": {k: header[k] for k in (
                "app_id", "event_id", "event_type", "tenant_key", "create_time"
            ) if k in header},
            "event": {"message": message, "sender": sender},
        }, ensure_ascii=False)
        with self._transaction() as db:
            db.execute("DELETE FROM inbox WHERE received < unixepoch()-604800 AND payload IS NULL")
            db.execute(
                "INSERT INTO inbox(app,tenant,event_id,message_id,payload) VALUES(?,?,?,?,?) "
                "ON CONFLICT DO NOTHING",
                (self.app_id, tenant, event_id, message_id, payload),
            )
            row = db.execute(
                "SELECT id FROM inbox WHERE app=? AND tenant=? AND message_id=? AND state='pending'",
                (self.app_id, tenant, message_id),
            ).fetchone()
            return row[0] if row else None

    def pending(self) -> list[int]:
        with self._transaction() as db:
            return [row[0] for row in db.execute(
                "SELECT id FROM inbox WHERE app=? AND state='pending' ORDER BY id", (self.app_id,),
            )]

    def claim(self, key: int) -> dict | None:
        with self._transaction() as db:
            row = db.execute(
                "SELECT payload FROM inbox WHERE app=? AND id=? AND state='pending'",
                (self.app_id, key),
            ).fetchone()
            if row is None:
                return None
            payload = json.loads(row[0])
            # Once dispatched, replay after a crash could repeat an external write.
            db.execute("UPDATE inbox SET payload=NULL,state='unknown' WHERE id=?", (key,))
            return payload

    def handled(self, key: int) -> None:
        with self._transaction() as db:
            db.execute("UPDATE inbox SET state='handled' WHERE app=? AND id=?", (self.app_id, key))
