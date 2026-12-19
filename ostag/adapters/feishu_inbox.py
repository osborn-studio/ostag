"""Durable admission for the synchronous Feishu WebSocket callback."""

import json
import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path


class FeishuInbox:
    def __init__(self, path: Path, app_id: str):
        self.path = path
        self.app_id = app_id
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Only pending rows contain message content. Never share their DB.
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.getuid() or info.st_mode & 0o077):
                raise PermissionError("Feishu inbox must be a private file")
        finally:
            os.close(fd)
        with self._transaction() as db:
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

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=0.35)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db

    def accept(self, raw: dict) -> int | None:
        header = raw["header"]
        event = raw["event"]
        if header.get("app_id", self.app_id) != self.app_id:
            raise ValueError("Unexpected Feishu application")
        tenant = header["tenant_key"]
        event_id = header["event_id"]
        message_id = event["message"]["message_id"]
        if not all(isinstance(v, str) and v for v in (tenant, event_id, message_id)):
            raise ValueError("Missing Feishu event identity")
        # In particular, do not persist the event verification token.
        payload = json.dumps({
            "header": {k: header[k] for k in (
                "app_id", "event_id", "event_type", "tenant_key", "create_time"
            ) if k in header},
            "event": {"message": event["message"], "sender": event["sender"]},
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
