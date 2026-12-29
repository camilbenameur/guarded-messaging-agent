"""The send gate: the single choke point every `send_message` flows through.

Every send request passes through this gate:

    request -> kill switch -> policy evaluation (mode + never_when/allow_when
    allowlist) -> rate limit -> human approval queue | bridge.send_text
    -> audit_log entry (approved_by = 'auto-policy' | 'human' | None)

Outcomes of `SendGate.request_send`:
- ``sent``   — auto-policy pass: the per-chat policy is in auto mode and every
  condition held; the message went to `bridge.send_text` and the audit row
  carries `approved_by='auto-policy'`.
- ``queued`` — everything else that isn't a hard refusal: parked in the
  `send_queue` table (see `shared.store`) until a human
  releases it with `SendGate.approve` / `python -m mcp_server.approve <id>`.
  Released sends audit `approved_by='human'`.
- ``denied`` — hard refusal: global kill switch (`SEND_KILL_SWITCH` env, the
  global circuit breaker — refuses ALL sends, auto and pre-approved alike),
  a malformed policy (fail closed), or a request the caller knows could never
  be sent (`SendGate.refuse_request`).

Durability: a send is written to `send_queue` as ``sending`` before the bridge
is called, and closed with its audit row in one transaction. If that fails, or
the process dies, the row stays ``sending``: never sent again, and an auto send
still counts against the rate limit. For an hour after such a send, automatic or
released by a human, a new request with the same text for the same chat is queued
instead of going out on its own, and its reason warns the approver.

Concurrency: `approve` claims a queue row with a compare-and-set
(`pending` -> `sending`) before calling the bridge, so two approvers can never
both send it; a bridge error releases the claim only if it is a
`SendNotDelivered`, since any other error may follow a delivery. An auto
send holds `Store.send_lock` from the rate-limit count to the audit row, so
concurrent ones in one process cannot overshoot `max_auto_per_hour`; a request
that is refused or queued does not take it.

This module is the only place in the codebase allowed to call
`Bridge.send_text`. Every decision writes exactly one audit row, so nothing
happens silently: ``send`` (sent), ``send_queued``, ``send_denied`` (kill
switch, malformed policy), ``send_rejected``, and for a release or rejection
that did not happen ``approve_denied`` / ``reject_denied`` (unknown id, already
resolved or claimed, no bridge) and ``send_failed`` (the bridge raised; the row
goes back to pending if nothing left, else stays ``sending``). The row's
`chat_id` is None when the queue id is unknown.

Determinism for tests: the clock is injected (`clock=`), rate limiting counts
auto-sends off the audit log's timestamps (written with that same clock), and
the kill switch is re-read from the process environment on every call.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from shared.bridge import Bridge, SendNotDelivered
from shared.store import Store

from mcp_server.policy import Decision, SendContext, evaluate

logger = logging.getLogger(__name__)

#: Global circuit breaker ("global circuit breaker"). Documented in
#: `.env.example`. Truthy values refuse every send — auto-policy passes AND
#: human-approved releases — regardless of any per-chat policy.
KILL_SWITCH_ENV = "SEND_KILL_SWITCH"
_TRUTHY = frozenset({"1", "true", "yes", "on"})

QUEUE_STATUS_REJECTED = "rejected"

#: How long an unclosed send keeps the same text from leaving on its own.
UNCLOSED_WINDOW_S = 3600


def kill_switch_on() -> bool:
    """Read `SEND_KILL_SWITCH` fresh from this process's environment on every
    call (never cached), so changing `os.environ` takes effect on the very next
    send attempt. A running container's environment is fixed when it is created:
    to trip the switch on a live stack, set it in `.env` and recreate the
    container (`docker compose up -d --force-recreate mcp`).
    """
    return os.environ.get(KILL_SWITCH_ENV, "").strip().lower() in _TRUTHY


def _delivery_unknown(exc: Exception, queue_id: int) -> str:
    return (
        f"bridge failed ({type(exc).__name__}: {exc}) and the message may have been delivered; "
        f"not retried, queued send {queue_id} stays 'sending'. Check the chat before sending again"
    )


@dataclass(frozen=True)
class GateResult:
    """Outcome of one gate operation. `reason` is always populated and is the
    same text written to the audit log / queue row.
    """

    status: Literal["sent", "queued", "denied", "rejected"]
    reason: str
    queue_id: int | None = None
    message_id: str | None = None


class SendGate:
    """Policy + approval-queue + rate-limit + audit gate over `bridge.send_text`.

    `bridge=None` (no transport wired yet) is fully supported and fails
    closed: auto-policy passes are downgraded to the queue, and approvals are
    refused until a bridge exists. Nothing can leave the system without a
    bridge *and* a gate pass.
    """

    def __init__(
        self,
        store: Store,
        bridge: Bridge | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._bridge = bridge
        self._clock = clock

    # -- request path ---------------------------------------------------------

    def request_send(
        self,
        chat_id: str,
        text: str,
        intent: str | None = None,
        confidence: float | None = None,
    ) -> GateResult:
        """Gate one send request. See the module docstring for the flow;
        every branch writes exactly one audit row.
        """
        # A refusal or a queued request must not wait behind a send in progress.
        now = int(self._clock())
        outcome = self._evaluate(chat_id, text, intent, confidence, now)
        if isinstance(outcome, GateResult):
            return outcome
        # The rate-limit count, the send and its audit row must be one unit:
        # otherwise concurrent requests all read the same count and all send.
        with self._store.send_lock:
            # Read again: kill switch, policy and budget may have changed while waiting.
            now = int(self._clock())
            outcome = self._evaluate(chat_id, text, intent, confidence, now)
            if isinstance(outcome, GateResult):
                return outcome
            return self._auto_send(chat_id, text, outcome, now)

    def refuse_request(self, chat_id: str, text: str, reason: str) -> GateResult:
        """Deny a request no transport could carry out, so it never reaches the
        queue, where approving it would only fail. Audited like any denial.
        """
        return self._deny(chat_id, text, reason, int(self._clock()))

    def _evaluate(
        self,
        chat_id: str,
        text: str,
        intent: str | None,
        confidence: float | None,
        now: int,
    ) -> GateResult | Decision:
        """Refuse or queue the request, or return the decision that lets it leave."""
        if kill_switch_on():
            return self._deny(chat_id, text, "kill switch active (SEND_KILL_SWITCH)", now)

        policy = self._store.get_policy(chat_id)
        context = self._build_context(chat_id, text, intent, confidence, now)
        decision: Decision = evaluate(policy, context)

        if decision.outcome == "deny":
            return self._deny(chat_id, text, decision.reason, now)
        if decision.outcome == "queue":
            return self._enqueue(chat_id, text, decision.reason, now)
        return decision

    def _auto_send(self, chat_id: str, text: str, decision: Decision, now: int) -> GateResult:
        # decision.outcome == "allow" — auto-policy pass.
        if self._bridge is None:
            return self._enqueue(
                chat_id,
                text,
                decision.reason + " — but no bridge configured; queued for manual release",
                now,
            )
        # Held under `send_lock`, so an unclosed row is not an auto send of ours in
        # flight: it may have been delivered, and a caller told so may just ask again.
        if self._find_unclosed(chat_id, text, now) is not None:
            return self._enqueue(chat_id, text, decision.reason, now)
        # Recorded before the call: a send that leaves is never unaccounted for.
        queue_id = self._store.begin_auto_send(chat_id, text, decision.reason, now)
        try:
            message_id = self._bridge.send_text(chat_id, text)
        except SendNotDelivered as exc:  # transport failure: park for a human
            logger.warning("gate.bridge_error", extra={"chat_id": chat_id, "error": str(exc)})
            reason = f"{decision.reason} — but the bridge failed ({type(exc).__name__}); queued"
            payload = {"text": text, "reason": reason, "queue_id": queue_id}
            self._store.requeue_auto_send(queue_id, chat_id, payload, now)
            return GateResult(status="queued", reason=reason, queue_id=queue_id)
        except Exception as exc:  # it may have left: never offer it for another send
            logger.error("gate.delivery_unknown", extra={"queue_id": queue_id, "error": str(exc)})
            reason = _delivery_unknown(exc, queue_id)
            self._store.append_audit(
                "send_failed",
                chat_id,
                {"text": text, "reason": reason, "queue_id": queue_id},
                approved_by=None,
                ts=now,
            )
            return GateResult(status="denied", reason=reason, queue_id=queue_id)
        try:
            self._store.finish_auto_send(
                queue_id,
                chat_id,
                {"text": text, "reason": decision.reason, "message_id": message_id},
                now,
            )
        except sqlite3.Error as exc:  # it did leave: say so, the row stays `sending`
            logger.error(
                "gate.sent_not_recorded", extra={"queue_id": queue_id, "error": str(exc)}
            )
        logger.info("gate.sent_auto", extra={"chat_id": chat_id, "message_id": message_id})
        return GateResult(status="sent", reason=decision.reason, message_id=message_id)

    # -- approval path (console/tests — `python -m mcp_server.approve`) --------

    def approve(self, queue_id: int, approved_by: str = "human") -> GateResult:
        """Release one pending queued send through the bridge. Still subject
        to the kill switch — approval is not a bypass; the row stays pending
        so it can be released once the incident is over.
        """
        now = int(self._clock())
        row = self._store.get_queued_send(queue_id)
        if row is None:
            return self._refuse(
                "approve_denied",
                queue_id,
                None,
                f"no queued send with id {queue_id}",
                now,
                approved_by,
            )
        if row["status"] != "pending":
            return self._refuse(
                "approve_denied",
                queue_id,
                row,
                f"queued send {queue_id} already resolved ({row['status']})",
                now,
                approved_by,
            )
        if kill_switch_on():
            return self._deny(
                row["chat_id"],
                row["text"],
                "kill switch active (SEND_KILL_SWITCH) — approved release refused",
                now,
                queue_id=queue_id,
            )
        if self._bridge is None:
            return self._refuse(
                "approve_denied",
                queue_id,
                row,
                "no bridge configured — cannot release queued sends yet",
                now,
                approved_by,
            )

        # Compare-and-set claim: only one approver can move the row out of
        # `pending`, so only one of them ever reaches the bridge.
        if not self._store.claim_queued_send(queue_id, now):
            return self._refuse(
                "approve_denied",
                queue_id,
                row,
                f"queued send {queue_id} already resolved or being sent",
                now,
                approved_by,
            )
        try:
            message_id = self._bridge.send_text(row["chat_id"], row["text"])
        except SendNotDelivered as exc:  # the row goes back to pending; retry later
            self._store.release_queued_send(queue_id)
            logger.warning("gate.bridge_error", extra={"queue_id": queue_id, "error": str(exc)})
            return self._refuse(
                "send_failed",
                queue_id,
                row,
                f"bridge failed ({type(exc).__name__}: {exc}); row stays pending",
                now,
                approved_by,
            )
        except Exception as exc:  # it may have left: the row stays `sending`
            logger.error("gate.delivery_unknown", extra={"queue_id": queue_id, "error": str(exc)})
            return self._refuse(
                "send_failed",
                queue_id,
                row,
                _delivery_unknown(exc, queue_id),
                now,
                approved_by,
            )
        try:
            self._store.finish_released_send(
                queue_id,
                row["chat_id"],
                {"text": row["text"], "queue_id": queue_id, "message_id": message_id},
                approved_by,
                now,
            )
        except sqlite3.Error as exc:  # it did leave: say so, the row stays `sending`
            logger.error(
                "gate.sent_not_recorded", extra={"queue_id": queue_id, "error": str(exc)}
            )
        logger.info(
            "gate.sent_released",
            extra={"chat_id": row["chat_id"], "queue_id": queue_id, "message_id": message_id},
        )
        return GateResult(
            status="sent",
            reason=f"released from queue by {approved_by}",
            queue_id=queue_id,
            message_id=message_id,
        )

    def reject(self, queue_id: int, rejected_by: str = "human") -> GateResult:
        """Discard one pending queued send. Nothing reaches the bridge."""
        now = int(self._clock())
        row = self._store.get_queued_send(queue_id)
        if row is None:
            return self._refuse(
                "reject_denied",
                queue_id,
                None,
                f"no queued send with id {queue_id}",
                now,
                rejected_by,
            )
        if not self._store.resolve_queued_send(
            queue_id, QUEUE_STATUS_REJECTED, approved_by=rejected_by, ts=now
        ):
            return self._refuse(
                "reject_denied",
                queue_id,
                row,
                f"queued send {queue_id} already resolved ({row['status']})",
                now,
                rejected_by,
            )
        self._store.append_audit(
            "send_rejected",
            row["chat_id"],
            {"text": row["text"], "queue_id": queue_id},
            approved_by=rejected_by,
            ts=now,
        )
        return GateResult(status="rejected", reason=f"rejected by {rejected_by}", queue_id=queue_id)

    def list_pending(self) -> list[dict[str, Any]]:
        """Pending queue rows, oldest first (console `--list` view)."""
        return self._store.list_queued_sends(status="pending")

    # -- internals --------------------------------------------------------------

    def _build_context(
        self, chat_id: str, text: str, intent: str | None, confidence: float | None, now: int
    ) -> SendContext:
        chat = self._store.get_chat(chat_id)
        is_group = bool(chat["is_group"]) if chat and chat.get("is_group") is not None else False
        # "Brand-new contact" = zero message history with this chat (an
        # unknown chat row included). A first contact can never clear a
        # `never_when.first_message_from_contact` policy.
        is_first_contact = len(self._store.list_messages(chat_id, limit=1)) == 0
        auto_sends_last_hour = self._store.count_audit(
            "send", chat_id=chat_id, approved_by="auto-policy", since_ts=now - 3600
        ) + self._store.count_auto_sends_in_flight(chat_id, now - 3600)
        return SendContext(
            chat_id=chat_id,
            text=text,
            is_group=is_group,
            is_first_contact=is_first_contact,
            intent=intent,
            confidence=confidence,
            now=now,
            auto_sends_last_hour=auto_sends_last_hour,
        )

    def _find_unclosed(self, chat_id: str, text: str, now: int) -> int | None:
        return self._store.find_unclosed_send(chat_id, text, now - UNCLOSED_WINDOW_S)

    def _enqueue(self, chat_id: str, text: str, reason: str, now: int) -> GateResult:
        # Whatever rule queues it, the approver must know that it may be a repeat.
        unclosed = self._find_unclosed(chat_id, text, now)
        if unclosed is not None:
            reason += (
                f" — but queued send {unclosed} has the same text and may already have been "
                "delivered; check the chat before releasing"
            )
        queue_id = self._store.enqueue_send(chat_id, text, reason=reason, ts=now)
        self._store.append_audit(
            "send_queued",
            chat_id,
            {"text": text, "reason": reason, "queue_id": queue_id},
            approved_by=None,
            ts=now,
        )
        logger.info("gate.queued", extra={"chat_id": chat_id, "queue_id": queue_id})
        return GateResult(status="queued", reason=reason, queue_id=queue_id)

    def _refuse(
        self,
        action: str,
        queue_id: int,
        row: dict[str, Any] | None,
        reason: str,
        now: int,
        actor: str,
    ) -> GateResult:
        """A release or rejection that did not happen: audit it, return `denied`.
        The text is left out of the payload (the queue row holds it); `row` is
        None when the id is unknown.
        """
        self._store.append_audit(
            action,
            row["chat_id"] if row is not None else None,
            {"queue_id": queue_id, "reason": reason, "attempted_by": actor},
            approved_by=None,
            ts=now,
        )
        logger.warning("gate.refused", extra={"queue_id": queue_id, "reason": reason})
        return GateResult(status="denied", reason=reason, queue_id=queue_id)

    def _deny(
        self, chat_id: str, text: str, reason: str, now: int, queue_id: int | None = None
    ) -> GateResult:
        payload: dict[str, Any] = {"text": text, "reason": reason}
        if queue_id is not None:
            payload["queue_id"] = queue_id
        self._store.append_audit("send_denied", chat_id, payload, approved_by=None, ts=now)
        logger.warning("gate.denied", extra={"chat_id": chat_id, "reason": reason})
        return GateResult(status="denied", reason=reason, queue_id=queue_id)
