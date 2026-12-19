"""Short-lived membership evidence and bounded, read-only Feishu Q&A context."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
from urllib.parse import quote, urlencode

from ostag.core.event import NormalizedEvent
from ostag.core.prompt import ChatHistory
from ostag.core.safety import sanitize_user_text

if TYPE_CHECKING:
    from ostag.adapters.feishu import FeishuAdapter

WINDOW_MS = 30 * 60 * 1000
MAX_MESSAGES = 20
MAX_CHARS = 4000


def _now() -> int:
    return time.time_ns() // 1_000_000


class FeishuHistory:
    def __init__(self, adapter: FeishuAdapter):
        self.adapter = adapter
        self.groups = adapter.config.feishu_chat_history_group_ids
        # The SDK dispatches on a different thread from the runner.
        self._lock = threading.Lock()
        self._since: dict[str, int] = {}
        self._joins: dict[tuple[str, str, str], tuple[str, int] | None] = {}

    def connect(self) -> None:
        with self._lock:
            self._joins.clear()
            self._since = dict.fromkeys(self.groups, _now())

    def disconnect(self) -> None:
        with self._lock:
            self._since.clear()
            self._joins.clear()

    def _invalidate_group(self, chat: str) -> None:
        # Called under the SDK/runner lock. Reject delayed joins from before
        # the gap, including those in the same millisecond as the reset.
        self._since[chat] = _now() + 1
        self._joins = {key: value for key, value in self._joins.items() if key[1] != chat}

    def observe(self, raw: dict) -> None:
        """Accept only an unambiguous join observed on this SDK connection."""
        event = raw.get("event") if isinstance(raw, dict) else None
        chat = event.get("chat_id") if isinstance(event, dict) else None
        with self._lock:
            if not isinstance(chat, str) or chat not in self._since:
                return
            try:
                header = raw["header"]
                if header["app_id"] != self.adapter.app_id:
                    return
                tenant, kind, event_id = header["tenant_key"], header["event_type"], header["event_id"]
                if kind.startswith("im.chat.member.bot."):
                    self._invalidate_group(chat)
                    return
                now = _now()
                since = max(self._since[chat], now - WINDOW_MS)
                if event.get("external") is not False or not (tenant and event_id and event["users"]):
                    raise ValueError
                for user in event["users"]:
                    actor = user["user_id"]["open_id"]
                    if not actor or user["tenant_key"] != tenant:
                        raise ValueError
                    key = (tenant, chat, actor)
                    # A leave, revoked invitation or second join stays ambiguous
                    # until a new session. An exact redelivery is idempotent.
                    previous = self._joins.get(key)
                    if (kind != "im.chat.member.user.added_v1"
                            or not since <= int(header["create_time"]) <= now):
                        self._joins[key] = None
                    elif key not in self._joins:
                        self._joins[key] = (event_id, now)
                    elif previous and previous[0] != event_id:
                        self._joins[key] = None
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                self._invalidate_group(chat)

    async def read(self, event: NormalizedEvent) -> ChatHistory:
        if event.chat_id not in self.groups or event.chat_type != "group" or not event.raw:
            return ChatHistory()
        try:
            async with asyncio.timeout(4):
                return await self._read(event)
        except Exception:
            # Never log a token, untrusted content or a response body.
            logging.getLogger(__name__).warning("Feishu chat history unavailable")
            return ChatHistory()

    async def _get(self, token: str, path: str, **params) -> list[dict]:
        req = urllib.request.Request(
            f"{self.adapter.api_base_url}/open-apis/im/v1/{path}?{urlencode(params)}",
            headers={"Authorization": f"Bearer {token}"},
        )
        result = await self.adapter._authorized_json(req, token, timeout=2)
        if type(result.get("code")) is not int or result["code"] != 0:
            raise ValueError
        data = result["data"]
        if data.get("trigger_security_conf_limit") or not isinstance(data["items"], list):
            raise ValueError
        return data["items"][:params["page_size"]]

    async def _read(self, event: NormalizedEvent) -> ChatHistory:
        assert event.raw
        header, body = event.raw["header"], event.raw["event"]
        message, sender = body["message"], body["sender"]
        tenant = header["tenant_key"]
        if (header["app_id"] != self.adapter.app_id or header["event_type"] != "im.message.receive_v1"
                or message["chat_type"] != "group" or message["chat_id"] != event.chat_id
                or sender["sender_type"] != "user" or sender.get("tenant_key", tenant) != tenant
                or sender["sender_id"]["open_id"] != event.sender_id or not message.get("mentions")):
            return ChatHistory()
        key = (tenant, event.chat_id, event.sender_id)
        with self._lock:
            join = self._joins.get(key)
        now = _now()
        end = int(message["create_time"])
        if not join:
            return ChatHistory()
        start = max(join[1], now - WINDOW_MS)
        if not start < end <= now:
            return ChatHistory()
        token = await self.adapter._tenant_access_token()
        bot = await self.adapter._bot_identity(token)
        if not any(m["id"]["open_id"] == bot for m in message["mentions"]):
            return ChatHistory()
        members = await self._get(
            token, f"chats/{quote(event.chat_id, safe='')}/members",
            member_id_type="open_id", page_size=100,
        )
        with self._lock:
            if self._joins.get(key) is not join:
                return ChatHistory()
            if not any(m.get("member_id_type") == "open_id" and m.get("member_id") == event.sender_id
                       and m.get("tenant_key") == tenant for m in members):
                self._joins[key] = None
                return ChatHistory()

        # A root message ID is not a thread ID. Feishu ignores time ranges
        # for threads, so apply both bounds to both sources before decoding.
        thread = message.get("thread_id")
        params = dict(page_size=MAX_MESSAGES, sort_type="ByCreateTimeDesc")
        topic = []
        if thread:
            topic = await self._get(
                token, "messages", container_id_type="thread", container_id=thread, **params,
            )
            with self._lock:
                if self._joins.get(key) is not join:
                    return ChatHistory()
        first_second = (start + 999) // 1000
        recent = await self._get(
            token, "messages", container_id_type="chat", container_id=event.chat_id,
            start_time=first_second, end_time=max(first_second + 1, (end + 999) // 1000), **params,
        )
        history = _excerpts(event, start, end, thread, topic, recent, bot, self.adapter.app_id)
        with self._lock:
            return history if self._joins.get(key) is join else ChatHistory()


def _excerpts(event: NormalizedEvent, start: int, end: int, thread: str | None,
              topic: list[dict], recent: list[dict], bot: str, app: str) -> ChatHistory:
    rows = []
    seen = {event.message_id}
    speakers: dict[str, str] = {}
    remaining = MAX_CHARS
    for source, items in (("话题", topic), ("群聊", recent)):
        for item in items:
            if len(rows) >= MAX_MESSAGES or remaining < 64:
                break
            mid, created = item.get("message_id"), int(item.get("create_time") or 0)
            if (not mid or mid in seen or item.get("chat_id") != event.chat_id
                    or not start < created < end or item.get("msg_type") != "text"
                    or item.get("deleted") or item.get("updated")
                    or (source == "话题" and item.get("thread_id") != thread)
                    or (source == "群聊" and item.get("thread_id"))):
                continue
            sender = item["sender"]
            actor = sender["id"]
            if sender["sender_type"] == "user" and actor:
                speaker = "提问人" if actor == event.sender_id else speakers.setdefault(
                    actor, f"群成员{len(speakers) + 1}",
                )
            elif sender["sender_type"] == "app" and actor in (bot, app):
                speaker = "助手"
            else:
                continue
            text = sanitize_user_text(json.loads(item["body"]["content"])["text"])
            if not text:
                continue
            line = json.dumps([source, speaker, text[:min(1000, remaining - 32)]], ensure_ascii=False)
            if len(line) > remaining:
                continue
            remaining -= len(line) + 1
            rows.append((created, source, line))
            seen.add(mid)
    if not rows:
        return ChatHistory()
    rows.sort(key=lambda row: row[0])
    earliest = datetime.fromtimestamp(rows[0][0] / 1000, timezone(timedelta(hours=8)))
    count = sum(source == "话题" for _, source, _ in rows)
    return ChatHistory(
        "\n".join(line for _, _, line in rows),
        f"已参考话题 {count} 条、近期群聊 {len(rows) - count} 条，"
        f"最早至 {earliest:%Y-%m-%d %H:%M:%S}（北京时间）。",
    )
