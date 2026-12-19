"""One serialized CardKit writer per reply. Never replay an ambiguous IM send."""

import asyncio
import json
import logging
import urllib.request
from urllib.parse import quote

from ostag.adapters.feishu import FeishuAdapter, _urlopen_json
from ostag.work_monitor.transport import TransportError

PAGE = 3500
INTERVAL = 0.35


class FeishuCardStream:
    def __init__(self, adapter: FeishuAdapter, message_id: str):
        self.adapter = adapter
        self.reply_path = f"im/v1/messages/{quote(message_id, safe='')}/reply"
        self.token = ""
        self.card = ""
        self.sequence = 0
        self.buffer = ""
        self.sent = ""
        self.closed = False
        self.disabled = False
        self.sending = False
        self.wake = asyncio.Event()
        self.writer: asyncio.Task[None] | None = None

    async def text(self, delta: str) -> None:
        if self.closed or self.disabled or not delta or len(self.buffer) >= PAGE:
            return
        self.buffer += delta[:PAGE - len(self.buffer)]
        if not self.writer or self.writer.done():
            self.writer = asyncio.create_task(self._publish())
            if not self.card:
                await asyncio.shield(self.writer)

    async def flush(self) -> None:
        if self.writer and not self.writer.done():
            self.wake.set()
            await asyncio.shield(self.writer)

    async def _publish(self) -> None:
        try:
            while not self.closed and self.sent != self.buffer:
                if self.card:
                    try:
                        await asyncio.wait_for(self.wake.wait(), INTERVAL)
                    except TimeoutError:
                        pass
                    self.wake.clear()
                    if self.closed:
                        return
                    await self._update(self.buffer)
                else:
                    await self._send(self.buffer, streaming=True)
        except Exception:
            # A card entity alone is invisible. Only in that case is a plain
            # text reply safe. A failed preview update can still be finalized.
            self.disabled = True
            logging.getLogger(__name__).warning("Feishu card preview unavailable")

    def delivery_timeout(self, answer: str) -> float:
        # Each additional page has two independently bounded five-second calls.
        return 45 + 10 * (max(0, len(answer) - 1) // PAGE) if self.card else 45

    async def finish(self, text: str) -> bool:
        if self.closed:
            return False
        self.closed = True
        await self.flush()
        if not self.card:
            return False
        # Only the first page streams. Tool calls may replace provisional text,
        # so split the authoritative answer, never an intermediate draft.
        try:
            if self.sent != text[:PAGE] or self.disabled:
                await self._update(text[:PAGE])
        finally:
            self.sequence += 1
            await self._api("PATCH", self.card + "/settings", {
                "settings": json.dumps({"config": {"streaming_mode": False}}),
                "sequence": self.sequence,
            })
        if self.sending:
            # The original reply may be visible. Seal it by ID, but never
            # claim successful delivery or send additional pages without an ACK.
            raise TransportError("Card reply unconfirmed")
        for start in range(PAGE, len(text), PAGE):
            await self._send(text[start:start + PAGE], streaming=False)
        return True

    async def close(self) -> None:
        if not self.closed:
            try:
                await self.finish("请求中断，结果未确认。")
            except Exception:
                logging.getLogger(__name__).warning("Feishu card cleanup unconfirmed")

    async def _send(self, text: str, *, streaming: bool) -> None:
        document = {
            "schema": "2.0",
            "config": {"streaming_mode": streaming, "update_multi": True},
            "body": {"elements": [{"tag": "markdown", "element_id": "answer", "content": text}]},
        }
        created = await self._api("POST", "cardkit/v1/cards", {
            "type": "card_json", "data": json.dumps(document, ensure_ascii=False),
        })
        card_id = created.get("card_id")
        if not isinstance(card_id, str) or not card_id:
            raise TransportError("Card ID missing")
        self.card = "cardkit/v1/cards/" + quote(card_id, safe="")
        self.sending = True
        reply = await self._api("POST", self.reply_path, {
            "msg_type": "interactive",
            "content": json.dumps({"type": "card", "data": {"card_id": card_id}}),
        })
        if not reply.get("message_id"):
            raise TransportError("Card message ID missing")
        self.sending = False
        self.sent = text

    async def _update(self, text: str) -> None:
        self.sequence += 1
        await self._api("PUT", self.card + "/elements/answer/content", {
            "content": text, "sequence": self.sequence,
        })
        self.sent = text

    async def _api(self, method: str, path: str, body: dict) -> dict:
        async with asyncio.timeout(5):
            if not self.token:
                self.token = await self.adapter._tenant_access_token()
            req = urllib.request.Request(
                f"{self.adapter.api_base_url}/open-apis/{path}",
                method=method, data=json.dumps(body, ensure_ascii=False).encode(),
                headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            )
            result = await asyncio.to_thread(_urlopen_json, req, timeout=4)
        if type(result.get("code")) is not int or result["code"] != 0:
            raise TransportError("Card operation rejected")
        return result.get("data") or {}
