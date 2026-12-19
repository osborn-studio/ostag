"""Approval service: receipt verbs from chat and CLI, end to end.

Wires together command parsing, actor permissions, the receipt state machine,
apply executors, and the run ledger. Every state change, approval decision,
and permission denial leaves ledger evidence.

Apply is disabled by default (``OSTAG_APPLY_ENABLED=false``) and additionally
requires an executor registered for the receipt's ``target_system`` — safe by
default, twice.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol, runtime_checkable

from ostag.core.frozen_custody import deny_retired
from ostag.core.effects import PendingEffect
from ostag.core.event import ChatReply

from ostag.config import Settings
from ostag.core.channel_brain import ChannelBrainStore, ChannelPolicy
from ostag.core.followups import FollowUpService
from ostag.core.identity import Principal
from ostag.core.permissions import (
    effective_flag,
    ensure_verb_allowed,
    resolve_permission,
    resolve_principal_permission,
)
from ostag.core.receipts import (
    ReceiptCommand,
    is_stale,
    mark_applied,
    mark_stale,
    render_receipt_text,
    transition_receipt,
)
from ostag.core.run_ledger import RunLedger
from ostag.core.schemas import (
    ActionReceipt,
    ApprovalDecision,
    SchemaError,
    new_id,
)

logger = logging.getLogger(__name__)

PENDING_STATES = ("proposed", "needs_approval", "ready_to_apply")


@runtime_checkable
class ApplyExecutor(Protocol):
    async def apply(self, receipt: ActionReceipt) -> str | PendingEffect:
        """Execute the mutation described by the receipt; return evidence text."""


class ApprovalService:
    def __init__(
        self,
        config: Settings,
        ledger: RunLedger,
        executors: dict[str, ApplyExecutor] | None = None,
    ) -> None:
        self.config = config
        self.ledger = ledger
        self.executors = executors or {}
        self.channel_brain = ChannelBrainStore(config)

    def _channel_policy(self, platform: str, chat_id: str | None) -> ChannelPolicy | None:
        if not platform or not chat_id:
            return None
        return self.channel_brain.load(platform, chat_id).policy

    def propose(
        self,
        receipt: ActionReceipt,
        *,
        chat_id: str = "",
        platform: str = "",
        proposer_id: str = "",
    ) -> ActionReceipt:
        """Record a new proposed receipt in the ledger."""
        if receipt.state not in ("proposed", "needs_approval"):
            raise SchemaError(
                code="invalid_proposal_state",
                message=f"New receipts must start in proposed/needs_approval, got {receipt.state!r}",
                recovery_hint="Create the receipt with state 'proposed' or 'needs_approval'.",
            )
        self.ledger.record_receipt(
            receipt, chat_id=chat_id, platform=platform, proposer_id=proposer_id
        )
        return receipt

    def propose_once(self, receipt: ActionReceipt, *, chat_id: str,
                     platform: str, proposer_id: str, proposal_scope: str | None = None,
                     replaces: str | None = None) -> ActionReceipt:
        """Create a frozen proposal without resetting a previous approval.

        This has the same proposal-only authority as propose(); the existing
        approval verbs and apply gates still own all business authorization.
        """
        return self.ledger.record_receipt_once(receipt, chat_id=chat_id,
            platform=platform, proposer_id=proposer_id, proposal_scope=proposal_scope, replaces=replaces)

    def _resolve_receipt(
        self,
        reference: str,
        chat_id: str | None,
        platform: str | None,
    ) -> ActionReceipt:
        if reference.isdigit():
            pending = self.ledger.list_receipts(
                chat_id=chat_id,
                platform=platform,
                states=PENDING_STATES,
            )
            index = int(reference)
            if index < 1 or index > len(pending):
                raise SchemaError(
                    code="index_out_of_range",
                    message=f"No pending receipt at index {index} (pending: {len(pending)})",
                    recovery_hint="List pending receipts and use a valid index or the action_id.",
                )
            return pending[index - 1]
        if reference.startswith("action_"):
            return self.ledger.get_receipt(
                reference,
                chat_id=chat_id,
                platform=platform,
            )
        raise SchemaError(
            code="invalid_reference",
            message=f"{reference!r} does not identify an action receipt",
            recovery_hint="Use a pending index (e.g. 1) or an action_... id.",
        )

    def _check_four_eyes(
        self, receipt: ActionReceipt, actor_id: str, policy: ChannelPolicy | None
    ) -> None:
        """When the four-eyes rule is on, the proposer may not approve their own action."""
        enabled = effective_flag(
            policy.four_eyes if policy else None, self.config.four_eyes_enabled
        )
        if not enabled:
            return
        proposer = self.ledger.receipt_proposer(receipt.action_id)
        if proposer and proposer == actor_id:
            self.ledger.record_security_event(
                receipt.run_id,
                f"four_eyes_violation: proposer {actor_id} tried to approve "
                f"{receipt.action_id}",
            )
            raise SchemaError(
                code="four_eyes_violation",
                message=(
                    f"Actor {actor_id!r} proposed {receipt.action_id} and cannot "
                    "approve it (four-eyes rule)"
                ),
                recovery_hint=(
                    "Ask another write-level actor to approve, or reject it yourself "
                    f"with: reject {receipt.action_id}"
                ),
            )

    def _required_quorum(self, receipt: ActionReceipt, policy: ChannelPolicy | None) -> int:
        """High-risk receipts may require several distinct approvers; others need one."""
        if receipt.risk != "high":
            return 1
        if policy is not None and policy.approval_quorum_high_risk is not None:
            return max(1, policy.approval_quorum_high_risk)
        return max(1, self.config.approval_quorum_high_risk)

    def _check_stale(self, receipt: ActionReceipt, actor_id: str) -> None:
        if receipt.state in PENDING_STATES and is_stale(
            receipt, ttl_seconds=self.config.receipt_ttl_seconds
        ):
            stale = mark_stale(receipt)
            self.ledger.record_receipt_state(
                stale, previous_state=receipt.state, actor_id=actor_id, detail="ttl_expired"
            )
            raise SchemaError(
                code="stale_receipt",
                message=f"Action {receipt.action_id} expired after "
                f"{self.config.receipt_ttl_seconds}s and is now stale",
                recovery_hint="Ask OS Tag to re-propose the action to get a fresh receipt.",
            )

    async def execute(
        self,
        command: ReceiptCommand,
        *,
        principal: Principal | None = None,
        actor_id: str = "",
        chat_id: str | None = None,
        platform: str = "",
    ) -> dict[str, Any]:
        """Execute a receipt verb. Raises SchemaError on any violation."""
        if principal is not None:
            actor_id = principal.actor_id
            platform = principal.platform
        policy = self._channel_policy(platform, chat_id)
        if principal is not None:
            level = resolve_principal_permission(
                self.config, principal, channel_grants=policy.actor_permissions if policy else ()
            )
        else:
            # Compatibility for the local CLI; adapter-driven production paths pass Principal.
            level = resolve_permission(
                self.config, actor_id, channel_grants=policy.actor_permissions if policy else ()
            )
        try:
            ensure_verb_allowed(actor_id, level, command.verb)
        except SchemaError as exc:
            if exc.code == "permission_denied":
                run_id = (
                    command.reference if command.reference.startswith("run_") else "run_unknown"
                )
                try:
                    self.ledger.record_security_event(
                        run_id, f"permission_denied: {actor_id} tried {command.verb}"
                    )
                except (OSError, SchemaError):
                    # The denial remains authoritative even when its audit sink
                    # fails. Emit a stable operational signal without raw details.
                    logger.error("security_audit_write_failed")
            raise

        if command.verb == "status":
            if command.reference.startswith("run_"):
                return {"run": self.ledger.run_status(command.reference)}
            receipt = self._resolve_receipt(command.reference, chat_id, platform or None)
            return {"action": receipt.to_dict()}

        if command.verb == "continue":
            run_id = command.reference
            if not run_id.startswith("run_"):
                receipt = self._resolve_receipt(command.reference, chat_id, platform or None)
                run_id = receipt.run_id
            snapshot = self.ledger.run_status(run_id)
            followups = FollowUpService(self.config, self.ledger)
            continuation_id = followups.schedule_run_follow_up(
                run_id, chat_id=chat_id or "", platform=platform
            )
            due = self.ledger.list_continuations(pending_only=True)
            due_at = next(
                (
                    entry.get("due_at", "")
                    for entry in due
                    if entry.get("continuation_id") == continuation_id
                ),
                "",
            )
            return {
                "run": snapshot,
                "continuation_id": continuation_id,
                "note": f"follow-up scheduled at {due_at}",
            }

        receipt = self._resolve_receipt(command.reference, chat_id, platform or None)
        deny_retired(receipt)
        self._check_stale(receipt, actor_id)

        if command.verb == "approve":
            self._check_four_eyes(receipt, actor_id, policy)
            quorum = self._required_quorum(receipt, policy)
            if receipt.state not in ("proposed", "needs_approval"):
                # let the state machine produce its usual invalid-transition error
                transition_receipt(receipt, "approve")
            self.ledger.record_approval(
                ApprovalDecision(
                    decision_id=new_id("dec"),
                    action_id=receipt.action_id,
                    run_id=receipt.run_id,
                    actor_id=actor_id,
                    decision="approve",
                )
            )
            approvers = self.ledger.list_approvers(receipt.action_id)
            quorum_info = {
                "required": quorum,
                "approved": len(approvers),
                "approvers": list(approvers),
            }
            if len(approvers) < quorum:
                return {"action": receipt.to_dict(), "quorum": quorum_info}
            updated = transition_receipt(receipt, "approve")
            self.ledger.record_receipt_state(
                updated, previous_state=receipt.state, actor_id=actor_id
            )
            return {"action": updated.to_dict(), "quorum": quorum_info}

        if command.verb == "reject":
            updated = transition_receipt(receipt, "reject")
            self.ledger.record_receipt_state(
                updated, previous_state=receipt.state, actor_id=actor_id
            )
            self.ledger.record_approval(
                ApprovalDecision(
                    decision_id=new_id("dec"),
                    action_id=receipt.action_id,
                    run_id=receipt.run_id,
                    actor_id=actor_id,
                    decision="reject",
                )
            )
            return {"action": updated.to_dict()}

        if command.verb == "apply":
            apply_allowed = effective_flag(
                policy.apply_enabled if policy else None, self.config.apply_enabled
            )
            if not apply_allowed:
                raise SchemaError(
                    code="apply_disabled",
                    message="Apply is disabled by policy (global OSTAG_APPLY_ENABLED "
                    "or this channel's apply_enabled override)",
                    recovery_hint=(
                        "An admin can enable applies globally (OSTAG_APPLY_ENABLED=true) or "
                        "per channel (ostag channel policy set ... --apply-enabled true); "
                        "the approval itself has been kept."
                    ),
                )
            applying = transition_receipt(receipt, "apply")
            self.ledger.record_receipt_state(
                applying, previous_state=receipt.state, actor_id=actor_id
            )
            executor = self.executors.get(receipt.target_system)
            if executor is None:
                failed = applying.with_state("failed")
                self.ledger.record_receipt_state(
                    failed,
                    previous_state=applying.state,
                    actor_id=actor_id,
                    detail=f"no apply executor for {receipt.target_system}",
                )
                raise SchemaError(
                    code="no_apply_executor",
                    message=f"No apply executor registered for {receipt.target_system!r}",
                    recovery_hint=(
                        "Register an executor for this target system or apply the "
                        "change manually and record it."
                    ),
                )
            try:
                if applying.target_system == "brief_field_change":
                    from ostag.core.effects import _authorized_apply_invocation
                    with _authorized_apply_invocation(self.ledger, applying) as invocation:
                        observation = await executor.apply(applying)
                        if (type(observation) is not PendingEffect
                                or observation.action_id != applying.action_id
                                or observation.attempt_id != invocation.attempt_id):
                            raise SchemaError("effect_verification_required",
                                "An external observation is not verified execution evidence.",
                                "Reconcile the journal and independent readback before completion.")
                        return {"action": applying.to_dict(), "pending_effect": observation.to_dict()}
                else:
                    evidence = await executor.apply(applying)
            except Exception as exc:  # noqa: BLE001
                failed = applying.with_state("failed")
                if applying.target_system == "brief_field_change":
                    # Provider bodies and storage exceptions can contain private
                    # field values. Only fixed diagnostics cross this boundary.
                    # Failed state is not proof of provider absence; the effect
                    # journal and JSONL retain custody even if this write fails.
                    try:
                        self.ledger.record_receipt_state(
                            failed, previous_state=applying.state, actor_id=actor_id,
                            detail="effect_verification_required",
                        )
                    except Exception:
                        pass
                    raise SchemaError(
                        code="apply_failed",
                        message="External effect remains unverified.",
                        recovery_hint="Reconcile retained evidence before any further attempt.",
                    ) from None
                self.ledger.record_receipt_state(
                    failed,
                    previous_state=applying.state,
                    actor_id=actor_id,
                    detail=f"{type(exc).__name__}: {exc}",
                )
                raise SchemaError(
                    code="apply_failed",
                    message=f"Apply failed: {type(exc).__name__}: {exc}",
                    recovery_hint=(
                        f"Inspect the ledger with: ostag ledger export --run {receipt.run_id}"
                    ),
                ) from exc
            applied = mark_applied(applying)
            self.ledger.record_receipt_state(
                applied, previous_state=applying.state, actor_id=actor_id, detail=evidence[:500]
            )
            return {"action": applied.to_dict(), "evidence": evidence}

        raise AssertionError(command.verb)

    async def handle_text_command(
        self,
        command: ReceiptCommand,
        *,
        principal: Principal | None = None,
        actor_id: str = "",
        chat_id: str,
        platform: str = "",
    ) -> str:
        """Chat-facing wrapper: always returns a reply string."""
        reply = await self.chat_reply(
            command, principal=principal, actor_id=actor_id, chat_id=chat_id, platform=platform
        )
        return reply.text

    async def chat_reply(
        self, command: ReceiptCommand, *, strict: bool = False, **identity: Any,
    ) -> ChatReply:
        try:
            result = await self.execute(command, **identity)
        except SchemaError as exc:
            if strict and exc.code == "apply_failed":
                return ChatReply.unknown(exc.code)
            return ChatReply(
                f"OS Tag 无法执行 {command.verb}：{exc}。{exc.recovery_hint}", "failed", exc.code
            )
        if "pending_effect" in result:
            receipt = ActionReceipt.from_dict(result["action"])
            return ChatReply(
                f"操作结果待核验，尚未确认执行完成。请勿重复执行 {receipt.action_id}。",
                "unknown", "pending_effect",
            )
        return ChatReply(self._render_result(command, result))

    @staticmethod
    def _render_result(command: ReceiptCommand, result: dict[str, Any]) -> str:
        if "run" in result:
            run = result["run"]
            note = result.get("note", "")
            reply = (
                f"运行 {run.get('run_id')} 状态：{run.get('status')}，"
                f"事件数：{run.get('event_count')}。"
            )
            return f"{reply}{note and '（' + note + '）'}"
        receipt = ActionReceipt.from_dict(result["action"])
        quorum = result.get("quorum")
        if (
            command.verb == "approve"
            and quorum
            and quorum["approved"] < quorum["required"]
        ):
            remaining = quorum["required"] - quorum["approved"]
            return (
                f"已记录你的批准（{quorum['approved']}/{quorum['required']}）。"
                f"这是高风险操作，还需 {remaining} 位其他审批人回复 "
                f"approve {receipt.action_id}。\n{render_receipt_text(receipt)}"
            )
        verb_labels = {"approve": "已批准", "reject": "已拒绝", "apply": "已执行"}
        prefix = verb_labels.get(command.verb, command.verb)
        return f"{prefix} {receipt.action_id}。\n{render_receipt_text(receipt)}"
