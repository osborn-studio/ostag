from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from copy import copy
from dataclasses import dataclass, field
from typing import Any

from ostag.backends.base import Backend, BackendError, ReplyStream
from ostag.backends.factory import create_backend
from ostag.briefs.service import BriefService, is_brief_command
from ostag.config import Settings
from ostag.core.ambient import is_ambient_status_request
from ostag.core.channel_brain import (
    ChannelBrainStore,
    extract_remember_fact,
    format_channel_brain,
    is_brain_status_request,
)
from ostag.core.context import trim_context
from ostag.core.event import ChatReply, NormalizedEvent
from ostag.core.logging import write_audit_log
from ostag.connectors.apply import build_apply_executors
from ostag.core.approvals import ApprovalService
from ostag.core.budget import BudgetService, utc_today
from ostag.core.followups import FollowUpService
from ostag.core.prompt import ChatHistory, PromptContext, build_chat_prompt
from ostag.core.receipts import parse_receipt_command, render_receipt_text
from ostag.core.run_ledger import RunLedger
from ostag.core.ledger_factory import configured_ledger
from ostag.core.safety import check_message_length, sanitize_user_text
from ostag.core.schemas import ContextPacket, LedgerEvent, Run, SchemaError, new_id, utc_now_iso
from ostag.mfs.client import MFSClient
from ostag.workflows.auto_base import AutoBaseWorkflow
from ostag.workflows.github_vercel_release import GitHubVercelReleaseWorkflow
from ostag.work_monitor.service import WorkMonitorService, parse_monitor_command
from ostag.work_monitor.transport import TransportError


@dataclass
class _Request:
    event: NormalizedEvent
    strict: bool
    stream: ReplyStream | None = None
    read_history: Callable[[NormalizedEvent], Awaitable[ChatHistory]] | None = None
    task: asyncio.Task[ChatReply] | None = None
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    write_started: bool = False

    async def execute(self, work: Coroutine[Any, Any, ChatReply], timeout: int | None) -> ChatReply:
        self.task = asyncio.create_task(work)
        stop = asyncio.create_task(self.stop.wait())
        try:
            await asyncio.wait((self.task, stop), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if self.task.done() and not self.stop.is_set():
                return self.task.result()
        finally:
            stop.cancel()
            if not self.task.done():
                if not self.task.cancelling():
                    self.task.cancel()
                # Allow CLI cleanup, but a backend suppressing cancellation
                # cannot keep the request open or publish its late result.
                await asyncio.wait((self.task,), timeout=2)
            if not self.task.done():
                self.write_started = True  # Execution could still be in flight.
                self.task.add_done_callback(_observe_task)
            else:
                _observe_task(self.task)
        return self.interrupted("cancelled" if self.stop.is_set() else "timeout")

    def interrupted(self, reason: str) -> ChatReply:
        if self.write_started:
            return ChatReply.unknown(reason)
        if self.stop.is_set() or reason == "cancelled":
            return ChatReply("已停止。", "cancelled", reason)
        if reason == "timeout":
            return ChatReply("处理超时，请稍后再试。", "failed", reason)
        return ChatReply("处理失败，请稍后再试。", "failed", reason)


def _observe_task(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()


class OSTagRunner:
    def __init__(
        self,
        config: Settings,
        backend: Backend | None = None,
        mfs_client: MFSClient | None = None,
        auto_base_workflow: AutoBaseWorkflow | None = None,
        channel_brain_store: ChannelBrainStore | None = None,
        run_ledger: RunLedger | None = None,
        approvals: ApprovalService | None = None,
        work_monitor: WorkMonitorService | None = None,
        copilot_relay: Any | None = None,
        github_vercel_release_workflow: GitHubVercelReleaseWorkflow | None = None,
        brief_service: BriefService | None = None,
    ):
        self.config = config
        self.brief_service = brief_service
        self.backend = backend or create_backend(config)
        self.mfs = mfs_client or MFSClient(config)
        self.auto_base = auto_base_workflow or AutoBaseWorkflow(config)
        self.channel_brain = channel_brain_store or ChannelBrainStore(config)
        self.run_ledger = configured_ledger(config.run_ledger_path, managed_paths=config.managed_ledger_paths, existing=run_ledger)
        executors = (
            build_apply_executors(self.auto_base) if hasattr(self.auto_base, "requirements") else {}
        )
        self.approvals = approvals or ApprovalService(config, self.run_ledger, executors)
        if config.managed_ledger_paths:
            for component in (self.auto_base, self.approvals):
                candidate = getattr(component, 'run_ledger', getattr(component, 'ledger', None))
                if candidate is None:
                    raise ValueError('Managed ledger policy requires validated workflow and approval ledgers.')
                configured_ledger(config.run_ledger_path,
                    managed_paths=config.managed_ledger_paths, existing=candidate)
        self.budget = BudgetService(config, self.run_ledger)
        self.work_monitor = work_monitor
        if config.managed_ledger_paths and work_monitor is not None:
            configured_ledger(work_monitor.store.path.with_name('run_ledger.jsonl'),
                managed_paths=config.managed_ledger_paths, existing=work_monitor.ledger)
        self.copilot_relay = copilot_relay
        self.github_vercel_release = (
            github_vercel_release_workflow or GitHubVercelReleaseWorkflow(config)
        )
        # Run id of the most recent handled event; set by handle_event so CLI
        # callers can report which run their submission created.
        self.last_run_id = ""
        self._active: dict[str, _Request] = {}

    def _finish(self, run: Run, reply: ChatReply) -> None:
        self.run_ledger.record_status(run.run_id, reply.status, detail=reply.detail)
        if reply.status in ("succeeded", "failed"):
            self._mirror_completion_assessment(run, ok=reply.status == "succeeded")

    def _mirror_completion_assessment(self, run: Run, *, ok: bool) -> None:
        """Best-effort execution_compat completion assessment (monitor-disabled mode).

        Legacy behavior is untouched: `record_status` above remains the source
        of truth. This mirrors the same terminal outcome as an OpenTag-v0.7
        `execution_compat` assessment into a `completion_assessed` ledger
        event, with the same durability as the status write (baseline 6.5).
        """
        try:
            from ostag.core.completion import (
                CompletionContract,
                CompletionEvaluationInput,
                CompletionRunResult,
                MaterialActionGate,
            )
            from ostag.core.completion_evaluate import evaluate_completion

            now = utc_now_iso()
            contract = CompletionContract(
                id=f"contract_{run.run_id}",
                version=1,
                work_thread_id=run.run_id,
                cycle=1,
                mode="execution_compat",
                gates=(
                    MaterialActionGate(id="execution", action_family="executor.run"),
                ),
                max_automatic_retries=0,
                on_satisfied="report_only",
                created_at=now,
            )
            assessment = evaluate_completion(
                CompletionEvaluationInput(
                    contract=contract,
                    run_results=(
                        CompletionRunResult(
                            run_id=run.run_id,
                            conclusion="success" if ok else "failure",
                            recorded_at=now,
                        ),
                    ),
                    evaluated_at=now,
                )
            )
            self.run_ledger.append(
                LedgerEvent(
                    event_id=new_id("evt"),
                    run_id=run.run_id,
                    event_type="completion_assessed",
                    payload={"assessment": assessment.to_dict()},
                )
            )
        except Exception:  # noqa: BLE001 - mirror must never break the reply path
            pass

    def _build_context_packet(
        self, run: Run, event: NormalizedEvent, text: str, mfs_results: list[str]
    ) -> ContextPacket:
        """Record what context this run's workflow/backend was given."""
        brain = self.channel_brain.load(event.platform, event.chat_id)
        packet = ContextPacket(
            context_packet_id=new_id("ctx"),
            run_id=run.run_id,
            source_thread_summary=text[:500],
            linked_resources=tuple(result[:200] for result in mfs_results[:8]),
            channel_brain_facts=brain.facts[:20],
            connector_platforms=(event.platform,),
            policy_constraints={
                "backend": self.config.backend,
                "governed_writes": self.config.governed_writes,
                "apply_enabled": self.config.apply_enabled,
                "mfs_enabled": self.config.mfs_enabled,
            },
            citations=(f"{event.platform}://{event.chat_id}/{event.message_id}",),
        )
        self.run_ledger.append(
            LedgerEvent(
                event_id=new_id("evt"),
                run_id=run.run_id,
                event_type="context_packet_built",
                payload={
                    "context_packet": packet.to_dict(),
                    "hash": packet.content_hash(),
                },
            )
        )
        return packet

    def _stop(self, event: NormalizedEvent) -> str:
        matches = []
        quoted = []
        raw = event.raw or {}
        topic = raw.get("event", raw).get("message", {}).get("thread_id")
        for request in self._active.values():
            original = request.event
            if (
                not event.sender_id or original.sender_id != event.sender_id
                or original.platform != event.platform or original.chat_id != event.chat_id
                or original.destination_id != event.destination_id
                or original.chat_type != event.chat_type
                or request.task is None or request.task.done()
            ):
                continue
            if event.quote_message_id and event.quote_message_id == original.message_id:
                quoted.append(request)
            elif event.thread_id == original.thread_id and (
                not event.quote_message_id or (topic and topic == event.thread_id)
            ):
                # Topic replies have a parent even without an explicit quote.
                matches.append(request)
        matches = quoted or matches
        if not matches:
            return "当前会话没有可停止的请求。"
        if len(matches) > 1:
            return "有多条请求正在执行，请引用要停止的原消息并回复「停止」。"
        request = matches[0]
        if not request.stop.is_set():
            request.stop.set()
            assert request.task is not None
            request.task.cancel()
        return ""  # Only the original request publishes the terminal reply.

    async def _direct_reply(self, event: NormalizedEvent) -> str | None:
        # Recognized manual content never enters generic audit/MFS/ledger/backend,
        # even if disabled, malformed or not addressed to the bot.
        if is_brief_command(event.text):
            if not event.mention_bot:
                return ""
            if self.brief_service is None:
                return "brief: unavailable"
            return await self.brief_service.handle_event(event)
        if not event.mention_bot:
            reply = ""
            write_audit_log(
                self.config.audit_log,
                event=event,
                backend=self.config.backend,
                mfs_enabled=self.config.mfs_enabled,
                input_text=event.text,
                output_text=reply,
                status="ignored",
                env=self.config.env,
            )
            return reply

        # Monitor queries are deterministic and authorization-sensitive. Route
        # them before generic workflows/backends and use only normalized,
        # adapter-derived actor and destination fields.
        if self.work_monitor is not None and parse_monitor_command(event.text) is not None:
            return self.work_monitor.handle_event(event)

        if self.copilot_relay is not None and event.platform == "feishu":
            response = self.copilot_relay.handle_event(event)
            if response is not None:
                return response.text

        if (
            event.platform == "feishu" and self.config.feishu_chat_stop_enabled
            and event.text.strip() in {"停止", "/stop"}
        ):
            return self._stop(event)
        return None

    async def handle_event(
        self, event: NormalizedEvent, *,
        deliver: Callable[[ChatReply], Awaitable[None]] | None = None,
        on_start: Callable[[], None] | None = None,
        stream: ReplyStream | None = None,
        read_history: Callable[[NormalizedEvent], Awaitable[ChatHistory]] | None = None,
    ) -> str:
        direct = await self._direct_reply(event)
        if direct is not None:
            if deliver and direct:
                await deliver(ChatReply(direct))
            return direct

        run = self.run_ledger.open_run(event, executor_id=self.config.backend)
        self.last_run_id = run.run_id
        strict = event.platform == "feishu" and self.config.feishu_chat_stop_enabled
        request = _Request(event, strict, stream, read_history)
        try:
            self.run_ledger.record_status(run.run_id, "running")
            self._active[run.run_id] = request
            if on_start:
                on_start()
            # Receipt execution owns its deadline. Cutting off apply here can
            # strand an acknowledged operation in the applying state.
            timeout = None
            if request.strict and not parse_receipt_command(event.text):
                timeout = self.config.agent_timeout_seconds
            reply = await request.execute(self._execute(run, request), timeout)
        except asyncio.CancelledError:
            reply = request.interrupted("cancelled")
            self._finish(run, reply)
            raise
        except TimeoutError:
            reply = request.interrupted("timeout")
        except Exception as exc:
            reply = request.interrupted(type(exc).__name__)
        finally:
            self._active.pop(run.run_id, None)

        if deliver:
            try:
                async with asyncio.timeout(stream.delivery_timeout(reply.text) if stream else 45):
                    await deliver(reply)
            except (Exception, asyncio.CancelledError) as exc:
                # A lost acknowledgement may follow a successful send. Never
                # attempt a second reply or infer that an action can be replayed.
                failed = ChatReply.unknown("delivery_unconfirmed")
                if (isinstance(exc, TransportError) and 400 <= exc.status_code < 500
                        and reply.status != "unknown" and not request.write_started):
                    failed = ChatReply("回复投递失败。", "failed", "delivery_rejected")
                self._finish(run, failed)
                raise
        self._finish(run, reply)
        return reply.text

    async def _execute(self, run: Run, request: _Request) -> ChatReply:
        event = request.event

        text = sanitize_user_text(event.text)
        length = check_message_length(text, self.config.max_input_chars)
        if not length.ok:
            write_audit_log(
                self.config.audit_log,
                event=event,
                backend=self.config.backend,
                mfs_enabled=self.config.mfs_enabled,
                input_text=text,
                output_text=length.reason or "",
                status="rejected",
                env=self.config.env,
                error=length.reason,
            )
            return ChatReply(
                f"OS Tag 已拒绝处理：{length.reason}",
                "failed",
                detail=length.reason or "rejected",
            )

        receipt_command = parse_receipt_command(text)
        if receipt_command is not None:
            request.write_started = receipt_command.verb == "apply"
            result = await self.approvals.chat_reply(
                receipt_command,
                strict=request.strict,
                principal=event.principal,
                chat_id=event.chat_id,
            )
            request.write_started = request.write_started and result.status != "failed"
            write_audit_log(
                self.config.audit_log,
                event=event,
                backend="receipts",
                mfs_enabled=self.config.mfs_enabled,
                input_text=text,
                output_text=result.text,
                status="ok" if result.status == "succeeded" else result.status,
                env=self.config.env,
            )
            return result

        try:
            release_receipt = await self.github_vercel_release.prepare(event, run.run_id)
        except SchemaError as exc:
            reply = f"PR 发布未进入审批：{exc}。{exc.recovery_hint}"
            write_audit_log(
                self.config.audit_log,
                event=event,
                backend="github_vercel_release",
                mfs_enabled=self.config.mfs_enabled,
                input_text=text,
                output_text=reply,
                status="blocked",
                env=self.config.env,
                error=exc.code,
            )
            return ChatReply(reply, "failed", detail=exc.code)
        except Exception as exc:  # noqa: BLE001 - provider detail must not reach chat/audit
            detail = f"release_prepare_failed:{type(exc).__name__}"
            reply = "PR 发布证据读取失败，未生成审批，也未执行 GitHub/Vercel 写入。"
            write_audit_log(
                self.config.audit_log,
                event=event,
                backend="github_vercel_release",
                mfs_enabled=self.config.mfs_enabled,
                input_text=text,
                output_text=reply,
                status="error",
                env=self.config.env,
                error=detail,
            )
            return ChatReply(reply, "failed", detail=detail)
        if release_receipt is not None:
            self.approvals.propose(
                release_receipt,
                chat_id=event.chat_id,
                platform=event.platform,
                proposer_id=event.sender_id,
            )
            if self.config.followup_enabled:
                FollowUpService(self.config, self.run_ledger).schedule_receipt_follow_up(
                    release_receipt,
                    chat_id=event.chat_id,
                    platform=event.platform,
                )
            pending = self.run_ledger.list_receipts(
                chat_id=event.chat_id,
                states=("proposed", "needs_approval", "ready_to_apply"),
            )
            index = next(
                (
                    position
                    for position, item in enumerate(pending, start=1)
                    if item.action_id == release_receipt.action_id
                ),
                None,
            )
            self._build_context_packet(run, event, text, [])
            reply = (
                "已生成 GitHub/Vercel Production 待审批操作：\n"
                + render_receipt_text(release_receipt, index=index)
            )
            write_audit_log(
                self.config.audit_log,
                event=event,
                backend="github_vercel_release",
                mfs_enabled=self.config.mfs_enabled,
                input_text=text,
                output_text=reply,
                status="ok",
                env=self.config.env,
            )
            return ChatReply(reply)

        remember_fact = extract_remember_fact(text)
        if remember_fact is not None:
            brain = self.channel_brain.remember_fact(event.platform, event.chat_id, remember_fact)
            reply = f"已记住这个群的新事实：{remember_fact}"
            write_audit_log(
                self.config.audit_log,
                event=event,
                backend="channel_brain",
                mfs_enabled=self.config.mfs_enabled,
                input_text=text,
                output_text=reply,
                status="ok",
                env=self.config.env,
            )
            return ChatReply(reply)

        if is_brain_status_request(text):
            brain = self.channel_brain.load(event.platform, event.chat_id)
            reply = format_channel_brain(brain)
            write_audit_log(
                self.config.audit_log,
                event=event,
                backend="channel_brain",
                mfs_enabled=self.config.mfs_enabled,
                input_text=text,
                output_text=reply,
                status="ok",
                env=self.config.env,
            )
            return ChatReply(reply)

        if is_ambient_status_request(text):
            brain = self.channel_brain.load(event.platform, event.chat_id)
            mode = "已开启" if brain.policy.ambient_enabled else "未开启"
            scheduler = "已开启" if self.config.ambient_enabled else "未开启"
            digest = (
                f"每日提醒：{self.config.ambient_morning_digest_hour:02d}:00 / "
                f"{self.config.ambient_evening_digest_hour:02d}:00。"
                f"管理者：{len(self.config.ambient_manager_open_ids)} 人。"
                if self.config.ambient_daily_digest_enabled
                else "每日提醒未开启。"
            )
            reply = (
                f"Ambient 主动模式{mode}。后台调度{scheduler}。"
                f"巡检间隔：{self.config.ambient_interval_seconds} 秒。"
                f"{digest}"
                "当前只会提出提醒建议，不会自动写表或创建任务。"
            )
            write_audit_log(
                self.config.audit_log,
                event=event,
                backend="ambient",
                mfs_enabled=self.config.mfs_enabled,
                input_text=text,
                output_text=reply,
                status="ok",
                env=self.config.env,
            )
            return ChatReply(reply)

        mfs_results = await self.mfs.search(text)
        context_text = trim_context(mfs_results, self.config)
        self._build_context_packet(run, event, text, mfs_results)
        # Keep concurrent requests' receipt IDs and write boundaries independent.
        workflow = copy(self.auto_base)
        workflow.current_run_id = run.run_id
        workflow.write_started = False
        try:
            workflow_reply = await workflow.handle(event)
        except Exception as exc:
            if request.strict:
                raise
            workflow_reply = f"自动入表未完成：{type(exc).__name__}: {exc}"
        finally:
            request.write_started = workflow.write_started
        if workflow_reply is not None:
            workflow_ok = not workflow_reply.startswith(
                ("自动入表未完成", "需求运营未完成", "需求周报未完成")
            )
            if request.strict and not workflow_ok and request.write_started:
                return ChatReply.unknown("workflow_write_unconfirmed")
            write_audit_log(
                self.config.audit_log,
                event=event,
                backend="auto_base",
                mfs_enabled=self.config.mfs_enabled,
                input_text=text,
                output_text=workflow_reply,
                status="ok" if workflow_ok else "error",
                env=self.config.env,
                error=None if workflow_ok else workflow_reply,
            )
            if not workflow_ok:
                return ChatReply(workflow_reply, "failed", "workflow_failed")
            return ChatReply(workflow_reply)

        cost = self.config.run_cost_credits
        if cost > 0:
            policy = self.channel_brain.load(event.platform, event.chat_id).policy
            today = utc_today()
            try:
                self.budget.check(event.chat_id, policy, cost, date=today)
            except SchemaError as exc:
                reply = f"OS Tag 已暂停这个群今天的付费问答：{exc}。{exc.recovery_hint}"
                write_audit_log(
                    self.config.audit_log,
                    event=event,
                    backend=self.config.backend,
                    mfs_enabled=self.config.mfs_enabled,
                    input_text=text,
                    output_text=reply,
                    status="blocked",
                    env=self.config.env,
                    error=exc.code,
                )
                if not request.strict:
                    return ChatReply(reply, "blocked", str(exc))
                return ChatReply(reply, "failed", exc.code)

        # Never fetch other members' text for an executor that can act on it.
        writable_backend = (
            self.config.backend == "kimi_cli"
            or (self.config.backend == "claude_cli" and self.config.claude_unsafe_mode)
            or (self.config.backend == "codex_cli" and self.config.codex_unsafe_mode)
        )
        history = None
        if (event.platform == "feishu" and self.config.feishu_chat_history_enabled
                and event.chat_type == "group"
                and event.chat_id in self.config.feishu_chat_history_group_ids):
            history = ChatHistory()
            if not writable_backend and request.read_history:
                history = await request.read_history(event)
        prompt = build_chat_prompt(PromptContext(
            event=event, user_text=text, mfs_context=context_text,
            history=history.text if history else "",
        ))
        request.write_started = writable_backend
        try:
            stream = request.stream
            if stream and hasattr(self.backend, "run_stream"):
                reply = await self.backend.run_stream(prompt, stream)
            elif request.strict or stream:
                reply = await getattr(self.backend, "run_raw", self.backend.run)(prompt)
                if stream and reply.strip():
                    await stream.text(reply)
            else:
                reply = await self.backend.run(prompt)
            if (stream or request.strict) and not reply.strip():
                raise BackendError("Empty backend response")
            if history:
                reply = f"{reply}\n\n{history.notice}"
            status = "ok"
            error = None
        except BackendError as exc:
            reply = "OS Tag 当前通用问答后端暂时不可用；自动入表等内置工作流仍可继续使用。"
            status = "error"
            error = str(exc)
        except Exception as exc:  # noqa: BLE001
            reply = "OS Tag 当前处理失败，我已经记录错误，请稍后再试。"
            status = "error"
            error = f"{type(exc).__name__}: {exc}"
        finally:
            if cost > 0:
                # The backend was invoked, so the cost is incurred regardless of
                # whether it returned an answer or an error.
                self.budget.charge(
                    run.run_id,
                    event.chat_id,
                    event.platform,
                    self.config.backend,
                    cost,
                    date=today,
                )

        write_audit_log(
            self.config.audit_log,
            event=event,
            backend=self.config.backend,
            mfs_enabled=self.config.mfs_enabled,
            input_text=text,
            output_text=reply,
            status=status,
            env=self.config.env,
            error=error,
        )
        if request.strict and status == "error" and request.write_started:
            return ChatReply.unknown("executor_write_unconfirmed")
        return ChatReply(reply, "succeeded" if status == "ok" else "failed", error or "")
