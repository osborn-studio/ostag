from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ostag.adapters.feishu_history import FeishuHistory
from ostag.adapters.feishu_inbox import FeishuInbox, InvalidFeishuEvent
from ostag.config import Settings
from ostag.core.event import ChatReply, NormalizedEvent
from ostag.work_monitor.transport import TransportError

AT_TAG_RE = re.compile(r"<at[^>]*>.*?</at>")


class FeishuAdapter:
    platform = "feishu"

    def __init__(self, config: Settings, *, runner: Any | None = None,
                 brief_controller: Any | None = None, brief_card_service: Any | None = None):
        self.config = config
        self.runner = runner
        self._brief_controller = brief_controller
        self._brief_card_service = brief_card_service
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client: Any | None = None
        self._inflight: set[Any] = set()
        self._inbox: FeishuInbox | None = None
        self._history: FeishuHistory | None = None
        self._ws_stop = threading.Event()
        self._sdk_loop: asyncio.AbstractEventLoop | None = None
        self._bridge_ready = threading.Event()
        self._stop_requested = threading.Event()
        self._handling: set[tuple[str, str]] = set()
        self._recent: dict[tuple[str, str], None] = {}
        self._bot_open_id = ""
        self._cached_token = ""
        self._token_deadline = 0.0
        self._reaction_tasks: set[asyncio.Task[None]] = set()

    def prepare_brief_preview(self, scope, job_id: str, revision_id: str, *, page: int = 0):
        """Opt-in local preparation only; never send/reply via legacy transports.

        Initial card delivery uses the separate opt-in deliver_brief_card entry.
        This separately authorized preview does not replace U01's frozen TEXT.
        """
        from ostag.briefs.callbacks import BriefCallbackController, CallbackError

        if type(self._brief_controller) is not BriefCallbackController:
            raise CallbackError('brief preview unavailable')
        return self._brief_controller.prepare_preview(scope, job_id, revision_id, page=page)

    async def deliver_brief_card(self, scope, job_id: str, revision_id: str):
        """Explicit card-v1 first delivery; no legacy send/reply or scheduler."""
        from ostag.briefs.card_delivery import CardDeliveryService, CardDeliveryError

        if type(self._brief_card_service) is not CardDeliveryService:
            raise CardDeliveryError('brief card unavailable')
        return await self._brief_card_service.deliver(scope, job_id, revision_id)

    async def recover_brief_card(self, scope, delivery_id, *, expected_epoch, message_id,
                                 destination, tenant_id, app_id, page=0, ttl=300):
        """Opt-in local recovery; all identity arguments require trusted infrastructure.

        Never obtain them from button values. This returns a prepared replacement
        for the original ACK message without sending or claiming a client update.
        """
        from ostag.briefs.card_delivery import CardDeliveryService, CardDeliveryError

        if type(self._brief_card_service) is not CardDeliveryService:
            raise CardDeliveryError('brief card unavailable')
        return await self._brief_card_service.recover_preview(
            scope, delivery_id, expected_epoch=expected_epoch, message_id=message_id,
            destination=destination, tenant_id=tenant_id, app_id=app_id, page=page, ttl=ttl)

    async def dry_run(self, event_path: Path, runner: Any) -> str:
        raw = json.loads(event_path.read_text(encoding="utf-8"))
        event = await self.normalize_event(raw)
        reply = await runner.handle_event(event)
        await self.reply(event, reply)
        return reply

    @property
    def app_id(self) -> str:
        return self.config.feishu_app_id

    @property
    def app_secret(self) -> str:
        return self.config.feishu_app_secret

    @property
    def verification_token(self) -> str:
        return self.config.feishu_verification_token

    @property
    def api_base_url(self) -> str:
        return self.config.feishu_api_base_url

    async def start(self, runner: Any) -> None:
        if not self.app_id or not self.app_secret:
            raise RuntimeError(f"{self.platform.upper()}_APP_ID and APP_SECRET are required.")

        self.runner = runner
        self._loop = asyncio.get_running_loop()
        self._bridge_ready.clear()
        self._stop_requested.clear()
        await asyncio.to_thread(self._start_blocking, runner)

    async def run(self, stop: asyncio.Event) -> None:
        """Run one supervised WS bridge with one event loop and no per-event threads."""
        if self.runner is None:
            raise RuntimeError("FeishuAdapter.run requires a bound runner")
        if not self.app_id or not self.app_secret:
            raise RuntimeError(f"{self.platform.upper()}_APP_ID and APP_SECRET are required.")
        self._loop = asyncio.get_running_loop()
        failure: list[BaseException] = []

        def bridge() -> None:
            try:
                self._start_blocking(self.runner)
            except BaseException as exc:
                failure.append(exc)

        thread = threading.Thread(target=bridge, name="ostag-feishu-ws-bridge", daemon=False)
        thread.start()
        while thread.is_alive() and not self._bridge_ready.is_set() and not stop.is_set():
            await asyncio.sleep(0.01)
        while thread.is_alive() and not stop.is_set():
            await asyncio.sleep(0.05)
        if stop.is_set():
            await self.stop()
        await asyncio.to_thread(thread.join, 5)
        if thread.is_alive():
            raise RuntimeError("Feishu WebSocket bridge did not stop")
        if failure and not stop.is_set():
            raise failure[0]

    def _start_blocking(self, runner: Any) -> None:
        try:
            import lark_oapi as lark
        except ImportError as exc:
            raise RuntimeError(
                f"{self.platform} live mode requires `uv sync --extra feishu` and valid app credentials."
            ) from exc

        builder = (
            lark.EventDispatcherHandler.builder("", self.verification_token)
            .register_p2_im_message_receive_v1(
                lambda data: self._run_live_event_handler(data, runner)
            )
        )
        history = None
        if (self.platform == "feishu" and self.config.feishu_use_websocket
                and not self.config.dry_run and self.config.feishu_chat_history_enabled
                and self.config.feishu_chat_history_group_ids):
            history = FeishuHistory(self)

            def membership(data: Any) -> None:
                history.observe(_live_payload(data))

            builder.register_p2_im_chat_member_user_added_v1(membership)
            builder.register_p2_im_chat_member_user_deleted_v1(membership)
            builder.register_p2_im_chat_member_user_withdrawn_v1(membership)
            builder.register_p2_im_chat_member_bot_added_v1(membership)
            builder.register_p2_im_chat_member_bot_deleted_v1(membership)
        event_handler = builder.build()
        log_level = getattr(lark.LogLevel, "ERROR", None)
        if log_level is None:
            raise RuntimeError(
                "Feishu SDK must provide ERROR log level; refusing ticket-bearing logs"
            )
        try:
            from lark_oapi.ws.client import loop as sdk_loop
        except ImportError:
            sdk_loop = None
        durable = (self.platform == "feishu" and self.config.feishu_use_websocket
                   and self.config.feishu_ws_inbox_enabled and not self.config.dry_run)
        if durable and sdk_loop is not None:
            if sdk_loop is self._loop or sdk_loop.is_running() or sdk_loop.is_closed():
                raise RuntimeError("Feishu requires a dedicated SDK bridge loop")
            asyncio.set_event_loop(sdk_loop)
            existing = asyncio.all_tasks(sdk_loop)
        cli = lark.ws.Client(
            self.app_id,
            self.app_secret,
            event_handler=event_handler,
            # INFO logs include the short-lived WebSocket endpoint ticket.
            log_level=log_level,
            domain=self.api_base_url,
            auto_reconnect=True,
        )
        self._client = cli
        self._ws_stop.clear()
        self._sdk_loop = sdk_loop
        self._bridge_ready.set()
        try:
            if self._stop_requested.is_set():
                return
            if durable:
                inbox = FeishuInbox(
                    self.config.run_ledger_path.with_name("feishu-inbox.sqlite3"), self.app_id,
                )
                self._inbox = inbox

                def recover() -> None:
                    self._schedule(self._recover(inbox, runner))

                cli.on_reconnected = recover
                recover()
            if history and hasattr(cli, "on_reconnecting") and hasattr(cli, "on_reconnected"):
                self._history = history
                cli.on_reconnecting = history.disconnect

                def reconnected() -> None:
                    history.connect()
                    if durable:
                        recover()

                cli.on_reconnected = reconnected
                history.connect()
            cli.start()
        finally:
            if history:
                history.disconnect()
                self._history = None
            # The SDK leaves receive/reconnect, ping and cache tasks on its
            # module loop. They must not resume when the supervisor restarts.
            if durable and sdk_loop is not None:
                pending = asyncio.all_tasks(sdk_loop) - existing
                for task in pending:
                    task.cancel()
                if pending:
                    sdk_loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))

    def _run_live_event_handler(self, data: Any, runner: Any) -> None:
        if self._loop is None or self._loop.is_closed():
            raise RuntimeError("Feishu event loop is not running")
        if self._inbox is not None:
            # The SDK emits a success frame as soon as this callback returns.
            # Propagate admission failure without leaking message content into SDK logs.
            try:
                key = self._inbox.accept(_live_payload(data))
            except InvalidFeishuEvent as exc:
                logging.getLogger(__name__).warning("Ignoring invalid Feishu event (%s)", exc)
                return
            except json.JSONDecodeError:
                logging.getLogger(__name__).warning("Ignoring invalid Feishu event (JSON)")
                return
            except Exception:
                raise RuntimeError("Feishu inbox commit failed") from None
            if key is not None:
                self._schedule(self._consume(self._inbox, key, runner))
            return
        self._schedule(self._handle_live_event(data, runner))

    def _schedule(self, work) -> None:
        assert self._loop is not None
        future = asyncio.run_coroutine_threadsafe(work, self._loop)
        self._inflight.add(future)
        future.add_done_callback(self._inflight.discard)

    async def _read_inbox(self, operation, *args):
        # Only recovery and claim may wait. Admission failures must reach the SDK.
        while not self._stop_requested.is_set():
            try:
                return await asyncio.to_thread(operation, *args)
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                    raise
                await asyncio.sleep(0.2)
        return None

    async def _recover(self, inbox: FeishuInbox, runner: Any) -> None:
        try:
            keys = await self._read_inbox(inbox.pending)
            for key in keys or ():
                self._schedule(self._consume(inbox, key, runner))
        except sqlite3.Error:
            logging.getLogger(__name__).error("Feishu inbox recovery failed")

    async def _consume(self, inbox: FeishuInbox, key: int, runner: Any) -> None:
        try:
            raw = await self._read_inbox(inbox.claim, key)
            if raw is not None:
                await self._handle_live_event(raw, runner)
                await asyncio.to_thread(inbox.handled, key)
        except Exception:
            logging.getLogger(__name__).error("Feishu inbox dispatch interrupted")

    async def stop(self) -> None:
        self._ws_stop.set()
        self._stop_requested.set()
        if self._history:
            self._history.disconnect()
        client = self._client
        if client is not None:
            closer = getattr(client, "stop", None) or getattr(client, "close", None)
            if callable(closer):
                result = closer()
                if asyncio.iscoroutine(result):
                    await result
            elif self._sdk_loop is not None and self._sdk_loop.is_running():
                disconnect = getattr(client, "_disconnect", None)

                async def shutdown_sdk() -> None:
                    try:
                        if callable(disconnect):
                            await disconnect()
                    finally:
                        self._sdk_loop.stop()

                self._sdk_loop.call_soon_threadsafe(
                    lambda: self._sdk_loop.create_task(shutdown_sdk())
                )
        if self._inflight:
            await asyncio.gather(
                *(asyncio.wrap_future(item) for item in tuple(self._inflight)),
                return_exceptions=True,
            )
        if self._reaction_tasks:
            # One shared grace period, even if many requests are cleaning up.
            await asyncio.wait(tuple(self._reaction_tasks), timeout=0.5)

    async def _handle_live_event(self, data: Any, runner: Any) -> None:
        event = await self.normalize_event(_live_payload(data))
        if await self._handle_monitor_card(event, runner):
            return
        if await self._handle_copilot(event, runner):
            return
        from ostag.core.runner import OSTagRunner

        if self._chat_delivery and isinstance(runner, OSTagRunner):
            await self._handle_chat(event, runner)
            return
        if self._history and isinstance(runner, OSTagRunner):
            reply = await runner.handle_event(event, read_history=self._history.read)
        else:
            reply = await runner.handle_event(event)
        if reply:
            await self.reply(event, reply)

    @property
    def _chat_delivery(self) -> bool:
        return self.platform == "feishu" and (
            self.config.feishu_chat_stop_enabled or self.config.feishu_chat_reactions_enabled
            or self.config.feishu_chat_stream_enabled
        )

    async def _handle_chat(self, event: NormalizedEvent, runner: Any) -> None:
        # Suppress in-flight and recent redeliveries on this adapter's loop.
        # This bounded cache does not survive a restart.
        key = (event.chat_id, event.message_id or event.event_id)
        if key[1] and (key in self._handling or key in self._recent):
            return
        self._handling.add(key)
        reactions = _ChatReactions(self, event)
        stream = None
        if self.config.feishu_chat_stream_enabled and not self.config.dry_run and event.message_id:
            from ostag.adapters.feishu_stream import FeishuCardStream

            stream = FeishuCardStream(self, event.message_id)
        try:
            async def deliver(reply: ChatReply) -> None:
                if not stream or not await stream.finish(reply.text):
                    await self.reply(event, reply.text)
                reactions.succeeded = reply.status == "succeeded"

            await runner.handle_event(
                event, deliver=deliver, on_start=reactions.start, stream=stream,
                read_history=self._history.read if self._history else None,
            )
        finally:
            self._handling.discard(key)
            if key[1]:
                self._recent[key] = None
                if len(self._recent) > 2048:
                    self._recent.pop(next(iter(self._recent)))
            try:
                if stream:
                    await stream.close()
            finally:
                await reactions.finish()

    async def _handle_monitor_card(self, event: NormalizedEvent, runner: Any) -> bool:
        service = getattr(runner, "work_monitor", None)
        if service is None:
            return False
        from ostag.core.identity import Principal
        from ostag.work_monitor.feishu_cards import render_feishu_card
        from ostag.work_monitor.feishu_routes import issue_feishu_callback
        from ostag.work_monitor.identity import Destination
        from ostag.work_monitor.rendering import TaskDetailView
        from ostag.work_monitor.service import parse_monitor_command

        command = parse_monitor_command(event.text)
        if command is None or command.name not in {"board", "task", "instances"}:
            return False
        principal = Principal("feishu", event.sender_id)
        destination = Destination("feishu", event.destination_id, event.chat_type)
        try:
            if command.name == "board":
                view = service.board(principal, destination, page=int(command.argument or "1"))
                fallback = view.to_text()
                card = render_feishu_card(view)
            elif command.name == "task":
                view = service.task(principal, destination, command.argument)
                if destination.chat_type != "private" and "cancel" in view.capabilities:
                    view = TaskDetailView(
                        task=view.task,
                        capabilities=tuple(
                            action for action in view.capabilities if action != "cancel"
                        ),
                    )
                fallback = view.to_text()
                factory = None
                if service.identities.allows(principal, destination, "write"):
                    def factory(action: str, task_id: str) -> str:
                        return issue_feishu_callback(
                            service, principal, destination, action=action, task_id=task_id
                        )
                card = render_feishu_card(view, callback_factory=factory)
            else:
                instances = service.instances(principal, destination)
                fallback = "实例\n" + "\n".join(
                    str(item.get("instance_id", "")) for item in instances
                )
                card = {"config": {"wide_screen_mode": False}, "header": {
                    "template": "indigo", "title": {"tag": "plain_text", "content": "OStag 实例"}},
                    "elements": [{"tag": "div", "text": {"tag": "plain_text",
                        "content": str(item.get("instance_id", ""))[:80]}} for item in instances[:10]]}
        except Exception:  # service owns stable, localized error rendering
            try:
                fallback = service.handle_event(event)
            except (PermissionError, ValueError):
                fallback = "没有权限或请求无效。"
            if fallback:
                await self.reply(event, fallback)
            return True
        recipient_id = event.sender_id if event.chat_type == "private" else event.destination_id
        await self.send_card(
            recipient_id, card, fallback, chat_type=event.chat_type,
            delivery_id=f"monitor-{event.event_id or event.message_id}",
        )
        return True

    async def _handle_copilot(self, event: NormalizedEvent, runner: Any) -> bool:
        controller = getattr(runner, "copilot_relay", None)
        if controller is None:
            return False
        response = controller.handle_event(event)
        if response is None:
            return False
        if response.card is not None:
            recipient_id = event.sender_id if event.chat_type == "private" else event.destination_id
            platform_message_id = await self.send_card(
                recipient_id,
                response.card,
                response.text,
                chat_type=event.chat_type,
                delivery_id=f"copilot-{event.event_id or event.message_id}",
            )
            if platform_message_id and response.relay_message_id:
                from ostag.core.identity import Principal
                from ostag.work_monitor.identity import Destination

                controller.record_delivery(
                    platform_message_id=platform_message_id,
                    relay_message_id=response.relay_message_id,
                    principal=Principal("feishu", event.sender_id),
                    destination=Destination("feishu", event.destination_id, event.chat_type),
                )
        elif response.text:
            await self.reply(event, response.text)
        return True

    async def normalize_event(self, raw_event: dict[str, Any]) -> NormalizedEvent:
        event = raw_event.get("event", raw_event)
        header = raw_event.get("header", {})
        message = event.get("message", {})
        sender = event.get("sender", {})
        content = _parse_content(message.get("content"))
        text = _content_text(content) or message.get("text") or event.get("text") or ""
        mentions = message.get("mentions") or content.get("mentions") or []
        chat_id = message.get("chat_id") or event.get("chat_id", "")
        raw_chat_type = str(message.get("chat_type") or event.get("chat_type") or "")
        chat_type = "private" if raw_chat_type in {"p2p", "private"} else "group"
        mention_bot = chat_type == "private" or bool(mentions) or _mentions_bot(
            text, self.config.bot_name
        )
        cleaned_text = strip_mentions(text, self.config.bot_name)

        return NormalizedEvent(
            platform="feishu",
            event_id=header.get("event_id")
            or event.get("event_id")
            or message.get("message_id", ""),
            chat_id=chat_id,
            message_id=message.get("message_id") or event.get("message_id", ""),
            sender_id=(
                sender.get("sender_id", {}).get("open_id")
                or sender.get("sender_id", {}).get("user_id")
                or sender.get("open_id")
                or event.get("sender_id", "")
            ),
            text=cleaned_text,
            mention_bot=mention_bot,
            chat_type=chat_type,
            destination_id=chat_id,
            thread_id=message.get("thread_id") or message.get("root_id"),
            quote_message_id=message.get("parent_id") or event.get("parent_id"),
            raw=raw_event,
        )

    async def reply(self, event: NormalizedEvent, text: str) -> None:
        if not text:
            return
        if self.config.dry_run:
            print(text)
            return
        token = await self._tenant_access_token()
        payload = json.dumps(
            {
                "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            }
        ).encode()
        url = f"{self.api_base_url}/open-apis/im/v1/messages/{event.message_id}/reply"
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=utf-8",
            },
        )
        response = await self._authorized_json(req, token)
        code = response.get("code", None if self._chat_delivery else 0)
        if type(code) is not int:
            raise TransportError("Feishu reply acknowledgement missing")
        if code != 0:
            raise TransportError(
                f"Feishu rejected message: code={code}",
                status_code=400,
                transient=code in {99991663, 99991664},
            )
        if self._chat_delivery and not (response.get("data") or {}).get("message_id"):
            raise TransportError("Feishu reply message ID missing")

    async def send_message(
        self, chat_id: str, text: str, *, delivery_id: str, chat_type: str = "group"
    ) -> None:
        if not delivery_id:
            raise ValueError("stable delivery_id is required for proactive messages")
        if not text:
            return
        if self.config.dry_run:
            print(text)
            return
        token = await self._tenant_access_token()
        receive_id_type = "open_id" if chat_type == "private" else "chat_id"
        payload = json.dumps(
            {
                "receive_id": chat_id,
                "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            }
        ).encode()
        url = (
            f"{self.api_base_url}/open-apis/im/v1/messages?receive_id_type={receive_id_type}"
            f"&uuid={delivery_id}"
        )
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=utf-8",
            },
        )
        response = await self._authorized_json(req, token)
        if response.get("code", 0) != 0:
            code = int(response.get("code", -1))
            raise TransportError(
                f"Feishu rejected message: code={code}",
                status_code=400,
                transient=code in {99991663, 99991664},
            )

    async def send_card(
        self,
        destination_id: str,
        card: dict[str, Any],
        fallback_text: str,
        *,
        chat_type: str = "group",
        delivery_id: str,
    ) -> str | None:
        """Proactively deliver an interactive card, falling back to plain text."""
        if self.config.dry_run:
            print(fallback_text)
            return None
        receive_id_type = "open_id" if chat_type == "private" else "chat_id"
        token = await self._tenant_access_token()
        payload = json.dumps(
            {
                "receive_id": destination_id,
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
            }
        ).encode()
        if not delivery_id:
            raise ValueError("stable delivery_id is required for proactive cards")
        req = urllib.request.Request(
            f"{self.api_base_url}/open-apis/im/v1/messages?receive_id_type={receive_id_type}"
            f"&uuid={delivery_id}",
            data=payload,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=utf-8",
            },
        )
        try:
            response = await self._authorized_json(req, token)
            if response.get("code", 0) != 0:
                raise RuntimeError("Feishu rejected interactive card")
            data = response.get("data") or {}
            return str(data.get("message_id") or "") or None
        except (RuntimeError, TimeoutError):
            await self.send_message(
                destination_id, fallback_text, chat_type=chat_type, delivery_id=delivery_id
            )
            return None

    async def _authorized_json(
        self, req: urllib.request.Request, token: str, *, timeout: float | None = None,
    ) -> dict[str, Any]:
        options = {} if timeout is None else {"timeout": timeout}
        result = await asyncio.to_thread(_urlopen_json, req, **options)
        # A delayed rejection must not invalidate a newer token, nor replay a write.
        if result.get("code") == 99991663 and token == self._cached_token:
            self._cached_token = ""
            self._token_deadline = 0.0
        return result

    async def _tenant_access_token(self) -> str:
        cache = self.platform == "feishu" and self.config.feishu_chat_reactions_enabled
        now = asyncio.get_running_loop().time()
        if cache and self._cached_token and now < self._token_deadline:
            return self._cached_token
        body = json.dumps(
            {
                "app_id": self.app_id,
                "app_secret": self.app_secret,
            }
        ).encode()
        req = urllib.request.Request(
            f"{self.api_base_url}/open-apis/auth/v3/tenant_access_token/internal",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        data = await asyncio.to_thread(_urlopen_json, req)
        token = data.get("tenant_access_token")
        if not token:
            raise RuntimeError("Failed to get tenant_access_token")
        ttl = data.get("expires_in", data.get("expire"))
        if cache and type(ttl) is int and ttl > 60:
            self._cached_token = token
            self._token_deadline = now + ttl - 60
        return token

    async def _bot_identity(self, token: str) -> str:
        if not self._bot_open_id:
            req = urllib.request.Request(
                f"{self.api_base_url}/open-apis/bot/v3/info",
                headers={"Authorization": f"Bearer {token}"},
            )
            result = await self._authorized_json(req, token, timeout=2)
            identity = (result.get("bot") or {}).get("open_id")
            if (type(result.get("code")) is not int or result["code"] != 0
                    or not isinstance(identity, str) or not identity):
                raise TransportError("Feishu bot identity unavailable")
            self._bot_open_id = identity
        return self._bot_open_id


def _parse_content(content: Any) -> dict[str, Any]:
    if isinstance(content, dict):
        return content
    if isinstance(content, str) and content:
        try:
            parsed = json.loads(content)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {"text": content}
    return {}


def _content_text(content: dict[str, Any]) -> str:
    if content.get("text"):
        return str(content["text"])
    post_content = content.get("content")
    if isinstance(post_content, list):
        return _post_nodes_text(post_content)
    return ""


def _post_nodes_text(nodes: list[Any]) -> str:
    parts: list[str] = []
    for node in nodes:
        if isinstance(node, list):
            parts.append(_post_nodes_text(node))
        elif isinstance(node, dict):
            tag = node.get("tag")
            if tag == "a":
                parts.append(str(node.get("href") or node.get("text") or ""))
            elif tag == "at":
                name = node.get("user_name") or node.get("name") or ""
                parts.append(f"@{name}" if name else "<at>")
            else:
                parts.append(str(node.get("text") or node.get("href") or ""))
    return "".join(parts).strip()


def _live_payload(data: Any) -> dict:
    raw = data.raw if hasattr(data, "raw") else data
    if isinstance(raw, str):
        return json.loads(raw)
    return raw if isinstance(raw, dict) else _to_plain_data(raw)


def _to_plain_data(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [_to_plain_data(item) for item in value]
    if isinstance(value, tuple):
        return [_to_plain_data(item) for item in value]
    if isinstance(value, dict):
        return {key: _to_plain_data(item) for key, item in value.items() if item is not None}
    if hasattr(value, "__dict__"):
        return {
            key: _to_plain_data(item)
            for key, item in vars(value).items()
            if not key.startswith("_") and item is not None
        }
    return value


def _mentions_bot(text: str, bot_name: str) -> bool:
    return f"@{bot_name}" in text or "<at " in text or text.lstrip().startswith("@")


def strip_mentions(text: str, bot_name: str) -> str:
    stripped = AT_TAG_RE.sub("", text)
    stripped = re.sub(rf"@{re.escape(bot_name)}\b", "", stripped, flags=re.IGNORECASE).strip()
    stripped = re.sub(r"^@[A-Za-z0-9_. -]+\s+", "", stripped).strip()
    return stripped or "请根据当前上下文给出下一步建议。"


class _ChatReactions:
    """Serialize temporary reactions independently of execution and reply delivery."""

    def __init__(self, adapter: FeishuAdapter, event: NormalizedEvent):
        self.adapter = adapter
        self.event = event
        self.finished = asyncio.Event()
        self.succeeded = False
        self.task: asyncio.Task[None] | None = None

    def start(self) -> None:
        config = self.adapter.config
        if (not config.feishu_chat_reactions_enabled or config.dry_run
                or self.event.chat_type != "group" or not self.event.message_id):
            return
        raw = self.event.raw or {}
        message = raw.get("event", raw).get("message", {})
        mentions = message.get("mentions")
        if isinstance(mentions, list) and mentions:
            self.task = asyncio.create_task(self._run(mentions))
            self.adapter._reaction_tasks.add(self.task)
            self.task.add_done_callback(self.adapter._reaction_tasks.discard)

    async def finish(self) -> None:
        if self.task:
            self.finished.set()
            # Keep late cleanup alive without holding up the reply or shutdown.
            await asyncio.wait({self.task}, timeout=0.4)

    async def _run(self, mentions: list) -> None:
        try:
            async with asyncio.timeout(2):
                token = await self.adapter._tenant_access_token()
                identity = await self.adapter._bot_identity(token)
            if not any(
                isinstance(m, dict) and isinstance(m.get("id"), dict)
                and m["id"].get("open_id") == identity for m in mentions
            ):
                return
            # Even a late POST acknowledgement must be paired with its DELETE.
            for emoji in ("Get", "OnIt"):
                if self.finished.is_set():
                    break
                reaction_id = await self._change(token, emoji=emoji)
                try:
                    if emoji == "Get":
                        try:
                            await asyncio.wait_for(self.finished.wait(), 0.5)
                        except TimeoutError:
                            pass
                    else:
                        await self.finished.wait()
                finally:
                    # Only retry deletion of a known reaction owned by this request.
                    try:
                        await self._change(token, remove=reaction_id)
                    except (OSError, TransportError):
                        await asyncio.sleep(0.2)
                        await self._change(token, remove=reaction_id)
            if self.succeeded:
                await self._change(token, emoji="DONE")
        except Exception:
            # Never log the response body or retry a possibly accepted POST.
            logging.getLogger(__name__).warning("Feishu chat reaction unavailable")

    async def _change(self, token: str, *, emoji: str = "", remove: str = "") -> str:
        message_id = quote(self.event.message_id, safe="")
        url = f"{self.adapter.api_base_url}/open-apis/im/v1/messages/{message_id}/reactions"
        req = urllib.request.Request(
            url + ("/" + quote(remove, safe="") if remove else ""),
            method="DELETE" if remove else "POST",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            data=None if remove else json.dumps({"reaction_type": {"emoji_type": emoji}}).encode(),
        )
        async with asyncio.timeout(3):
            response = await self.adapter._authorized_json(req, token, timeout=2)
        if type(response.get("code")) is not int or response["code"] != 0:
            raise TransportError("Feishu reaction rejected")
        if remove:
            return ""
        reaction_id = (response.get("data") or {}).get("reaction_id")
        if not isinstance(reaction_id, str) or not reaction_id:
            raise TransportError("Feishu reaction ID missing")
        return reaction_id


def _urlopen_json(req: urllib.request.Request, *, timeout: float = 20) -> dict[str, Any]:
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:  # noqa: S310
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in {400, 401}:
            try:
                data = json.loads(exc.read(4096))
                if isinstance(data, dict) and data.get("code") == 99991663:
                    return {"code": 99991663}
            except (ValueError, OSError):
                pass
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        raise TransportError(
            f"Feishu API HTTP {exc.code}",
            status_code=exc.code,
            retry_after_seconds=float(retry_after) if retry_after else None,
            transient=exc.code == 429 or exc.code >= 500,
        ) from None
