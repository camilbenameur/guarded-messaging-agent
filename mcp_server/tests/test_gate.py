"""Unit tests for `mcp_server.gate.SendGate` mechanics: queue lifecycle
(enqueue -> approve/reject), fail-closed behavior without a bridge, and the
audit trail every branch writes. Adversarial coverage (injection, kill
switch, rate limits, ...) lives in `test_redteam.py`.
"""

from __future__ import annotations

import sqlite3
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest
from shared.bridge import SendNotDelivered
from shared.fake_bridge import FakeBridge
from shared.store import Message, Store
from shared.telethon_bridge import BridgeAuthError, BridgeRateLimited, BridgeSendNotDelivered

from mcp_server.gate import KILL_SWITCH_ENV, SendGate

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "tests" / "fixtures"
SCENARIO_PATH = FIXTURES_DIR / "scenario.json"

BASE_TS = 1_751_871_600


def auto_policy() -> dict[str, Any]:
    return {
        "mode": "auto_validé",
        "auto_reply": {"enabled": True, "allow_when": {}, "never_when": {}},
        "rate_limit": {"max_auto_per_hour": 10},
    }


@pytest.fixture
def store(tmp_path: Path) -> Store:
    s = Store(tmp_path / "messages.db")
    s.upsert_chat("chat-1", name="Alice", is_group=False)
    s.upsert_message(
        Message(
            id="m-1",
            chat_id="chat-1",
            sender_id="alice",
            ts=BASE_TS,
            direction="in",
            modality="text",
            content_text="hello",
            processed=1,
        )
    )
    return s


@pytest.fixture
def bridge() -> FakeBridge:
    return FakeBridge(SCENARIO_PATH)


@pytest.fixture
def gate(store: Store, bridge: FakeBridge) -> SendGate:
    return SendGate(store, bridge=bridge, clock=lambda: float(BASE_TS + 1000))


def test_queue_then_approve_reaches_bridge_once(gate: SendGate, bridge: FakeBridge) -> None:
    queued = gate.request_send("chat-1", "hi alice")  # no policy -> queue
    assert queued.status == "queued" and queued.queue_id is not None
    assert bridge.outbox == []

    pending = gate.list_pending()
    assert [row["id"] for row in pending] == [queued.queue_id]
    assert pending[0]["text"] == "hi alice"

    released = gate.approve(queued.queue_id)
    assert released.status == "sent"
    assert [entry["text"] for entry in bridge.outbox] == ["hi alice"]
    assert gate.list_pending() == []


def test_reject_discards_without_sending(gate: SendGate, store: Store, bridge: FakeBridge) -> None:
    queued = gate.request_send("chat-1", "never mind")
    assert queued.queue_id is not None

    rejected = gate.reject(queued.queue_id)
    assert rejected.status == "rejected"
    assert bridge.outbox == []
    row = store.get_queued_send(queued.queue_id)
    assert row is not None and row["status"] == "rejected"
    audit = store.list_audit(chat_id="chat-1")
    assert any(r["action"] == "send_rejected" for r in audit)


def test_approve_unknown_and_already_resolved_ids_denied(
    gate: SendGate, bridge: FakeBridge
) -> None:
    assert gate.approve(9999).status == "denied"

    queued = gate.request_send("chat-1", "double release?")
    assert queued.queue_id is not None
    assert gate.approve(queued.queue_id).status == "sent"
    second = gate.approve(queued.queue_id)  # a row can only resolve once
    assert second.status == "denied"
    assert "already resolved" in second.reason
    assert len(bridge.outbox) == 1  # not sent twice


def test_no_bridge_fails_closed_auto_pass_queues_and_approve_refuses(
    store: Store,
) -> None:
    gate = SendGate(store, bridge=None, clock=lambda: float(BASE_TS + 1000))
    store.set_policy("chat-1", auto_policy())

    result = gate.request_send("chat-1", "auto without a bridge")
    assert result.status == "queued"  # allow downgraded: nothing to send through
    assert "no bridge" in result.reason
    assert result.queue_id is not None

    released = gate.approve(result.queue_id)
    assert released.status == "denied"
    assert "no bridge" in released.reason
    row = store.get_queued_send(result.queue_id)
    assert row is not None and row["status"] == "pending"  # still releasable later


def test_every_branch_writes_an_audit_row(gate: SendGate, store: Store) -> None:
    queued = gate.request_send("chat-1", "audited?")
    assert queued.queue_id is not None
    gate.approve(queued.queue_id)

    audit = store.list_audit(chat_id="chat-1")
    actions = [row["action"] for row in audit]
    assert "send_queued" in actions
    assert "send" in actions
    send_row = next(row for row in audit if row["action"] == "send")
    assert send_row["approved_by"] == "human"
    assert send_row["payload"]["queue_id"] == queued.queue_id
    queued_row = next(row for row in audit if row["action"] == "send_queued")
    assert queued_row["approved_by"] is None
    assert queued_row["payload"]["reason"]


@pytest.mark.parametrize("policy", [0, 1.5, True, "auto", [], ["auto"]])
def test_non_dict_policy_is_denied_and_audited(
    gate: SendGate, store: Store, bridge: FakeBridge, policy: Any
) -> None:
    # SQLite's NUMERIC affinity on the `policy JSON` column turns the stored
    # text `0` into an integer; the gate must still fail closed and audit.
    store.set_policy("chat-1", policy)
    result = gate.request_send("chat-1", "hi")
    assert result.status == "denied"
    assert "malformed policy" in result.reason
    assert bridge.outbox == []
    assert [r["action"] for r in store.list_audit(chat_id="chat-1")] == ["send_denied"]


# -- every decision writes exactly one audit row ------------------------------------


class _FailingBridge:
    def send_text(self, chat_id: str, text: str) -> str:
        raise SendNotDelivered("offline")


def _queued(gate: SendGate) -> int:
    result = gate.request_send("chat-1", "hello there")
    assert result.queue_id is not None
    return result.queue_id


# Each case prepares its state, then returns (audit action it must write, the
# one call that is measured, the status that call must return).


def _queued_request(gate, store, monkeypatch):
    return "send_queued", lambda: gate.request_send("chat-1", "x"), "queued"


def _auto_sent(gate, store, monkeypatch):
    store.set_policy("chat-1", auto_policy())
    return "send", lambda: gate.request_send("chat-1", "ok"), "sent"


def _kill_switch(gate, store, monkeypatch):
    monkeypatch.setenv(KILL_SWITCH_ENV, "1")
    return "send_denied", lambda: gate.request_send("chat-1", "x"), "denied"


def _release(gate, store, monkeypatch):
    queue_id = _queued(gate)
    return "send", lambda: gate.approve(queue_id), "sent"


def _release_under_kill_switch(gate, store, monkeypatch):
    queue_id = _queued(gate)
    monkeypatch.setenv(KILL_SWITCH_ENV, "1")
    return "send_denied", lambda: gate.approve(queue_id), "denied"


def _release_unknown(gate, store, monkeypatch):
    return "approve_denied", lambda: gate.approve(9999), "denied"


def _release_twice(gate, store, monkeypatch):
    queue_id = _queued(gate)
    gate.approve(queue_id)
    return "approve_denied", lambda: gate.approve(queue_id), "denied"


def _release_without_bridge(gate, store, monkeypatch):
    queue_id = _queued(gate)
    return "approve_denied", lambda: SendGate(store, bridge=None).approve(queue_id), "denied"


def _release_bridge_error(gate, store, monkeypatch):
    queue_id = _queued(gate)
    broken = SendGate(store, bridge=_FailingBridge())
    return "send_failed", lambda: broken.approve(queue_id), "denied"


def _reject(gate, store, monkeypatch):
    queue_id = _queued(gate)
    return "send_rejected", lambda: gate.reject(queue_id), "rejected"


def _reject_unknown(gate, store, monkeypatch):
    return "reject_denied", lambda: gate.reject(9999), "denied"


def _reject_twice(gate, store, monkeypatch):
    queue_id = _queued(gate)
    gate.reject(queue_id)
    return "reject_denied", lambda: gate.reject(queue_id), "denied"


AUDITED_OUTCOMES = [
    _queued_request,
    _auto_sent,
    _kill_switch,
    _release,
    _release_under_kill_switch,
    _release_unknown,
    _release_twice,
    _release_without_bridge,
    _release_bridge_error,
    _reject,
    _reject_unknown,
    _reject_twice,
]


@pytest.mark.parametrize("case", AUDITED_OUTCOMES, ids=lambda f: f.__name__.lstrip("_"))
def test_every_gate_outcome_writes_exactly_one_audit_row(
    gate: SendGate, store: Store, monkeypatch: pytest.MonkeyPatch, case: Any
) -> None:
    monkeypatch.delenv(KILL_SWITCH_ENV, raising=False)
    action, act, status = case(gate, store, monkeypatch)
    before = len(store.list_audit(limit=1000))

    result = act()

    rows = store.list_audit(limit=1000)
    assert result.status == status
    assert len(rows) == before + 1
    assert rows[0]["action"] == action  # list_audit returns newest first


def test_refused_release_audit_row_names_the_row_and_the_reason(
    gate: SendGate, store: Store
) -> None:
    queue_id = _queued(gate)
    gate.approve(queue_id)
    gate.approve(queue_id, approved_by="bob")
    row = next(r for r in store.list_audit(chat_id="chat-1") if r["action"] == "approve_denied")
    assert row["chat_id"] == "chat-1" and row["approved_by"] is None
    assert row["payload"]["queue_id"] == queue_id
    assert row["payload"]["attempted_by"] == "bob"
    assert "already resolved" in row["payload"]["reason"]


def test_failed_release_leaves_the_row_pending_and_is_audited(store: Store) -> None:
    gate = SendGate(store, bridge=_FailingBridge(), clock=lambda: float(BASE_TS + 1000))
    queued = gate.request_send("chat-1", "will fail")
    assert queued.queue_id is not None
    result = gate.approve(queued.queue_id)
    assert result.status == "denied" and "SendNotDelivered" in result.reason
    row = store.get_queued_send(queued.queue_id)
    assert row is not None and row["status"] == "pending"
    failed = [r for r in store.list_audit(chat_id="chat-1") if r["action"] == "send_failed"]
    assert len(failed) == 1 and "offline" in failed[0]["payload"]["reason"]


class _DeliversThenRaises:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def send_text(self, chat_id: str, text: str) -> str:
        raise self.error


@pytest.mark.parametrize(
    ("error", "unknown"),
    [
        (ConnectionError("lost after send"), True),
        (AttributeError("no date on the reply"), True),
        (BridgeSendNotDelivered("chat_id must be numeric"), False),
        (BridgeAuthError("no session"), False),
        (BridgeRateLimited(60), False),
    ],
)
def test_an_error_that_may_follow_delivery_says_delivery_is_unknown(
    store: Store, error: Exception, unknown: bool
) -> None:
    gate = SendGate(store, bridge=_DeliversThenRaises(error), clock=lambda: float(BASE_TS + 1000))
    store.set_policy("chat-1", auto_policy())
    first = gate.request_send("chat-1", "see you")  # auto pass, the bridge raises
    assert first.queue_id is not None
    assert first.status == ("denied" if unknown else "queued")
    assert ("may have been delivered" in first.reason) is unknown, first.reason
    released = gate.approve(first.queue_id)
    assert released.status == "denied"
    row = store.get_queued_send(first.queue_id)
    assert row is not None and row["status"] == ("sending" if unknown else "pending")


def test_a_failed_release_keeps_the_delivery_warning_on_the_row_once(store: Store) -> None:
    bridge = _DeliversThenRaises(ConnectionError("lost after send"))
    gate = SendGate(store, bridge=bridge, clock=lambda: float(BASE_TS + 1000))
    queued = gate.request_send("chat-1", "see you")  # no policy: queued, bridge not called
    assert queued.queue_id is not None
    first = gate.approve(queued.queue_id)
    assert "may have been delivered" in first.reason
    assert gate.approve(queued.queue_id).status == "denied"  # never offered again

    row = store.get_queued_send(queued.queue_id)
    assert row is not None and row["status"] == "sending"
    assert row["reason"] == queued.reason


def test_approve_and_reject_record_who_acted(gate: SendGate, store: Store) -> None:
    gate.approve(_queued(gate), approved_by="alice")
    gate.reject(_queued(gate), rejected_by="carol")
    audit = {r["action"]: r["approved_by"] for r in store.list_audit(chat_id="chat-1")}
    assert audit["send"] == "alice"
    assert audit["send_rejected"] == "carol"


# -- "first contact" means no stored message at all ----------------------------------


def _first_contact_policy() -> dict[str, Any]:
    return {
        "mode": "auto",
        "auto_reply": {"enabled": True, "never_when": {"first_message_from_contact": True}},
    }


def test_first_contact_rule_blocks_a_chat_with_no_stored_message(
    gate: SendGate, store: Store, bridge: FakeBridge
) -> None:
    store.set_policy("stranger", _first_contact_policy())
    result = gate.request_send("stranger", "hello, who is this?")
    assert result.status == "queued" and "first contact" in result.reason
    assert bridge.outbox == []


def test_first_contact_rule_does_not_fire_once_the_strangers_own_message_is_stored(
    gate: SendGate, store: Store, bridge: FakeBridge
) -> None:
    # Documented limit (README, SECURITY): the stranger's inbound message is
    # itself history, so replying to someone who wrote first is not "first
    # contact". An allowlist (allow_when.sender_in) is what covers that case.
    store.set_policy("stranger", _first_contact_policy())
    store.upsert_message(
        Message(
            id="s-1",
            chat_id="stranger",
            sender_id="stranger",
            ts=BASE_TS,
            direction="in",
            modality="text",
            content_text="hi, it's me",
            processed=1,
        )
    )
    assert gate.request_send("stranger", "hello back").status == "sent"

    policy = _first_contact_policy()
    policy["auto_reply"]["allow_when"] = {"sender_in": ["chat-1"]}
    store.set_policy("stranger", policy)
    assert gate.request_send("stranger", "hello again").status == "queued"


# -- a send is recorded before it leaves ----------------------------------------------


class _DiesAfterDelivery(FakeBridge):
    """Delivers, then the process is interrupted before anything is written."""

    def send_text(self, chat_id: str, text: str) -> str:
        super().send_text(chat_id, text)
        raise KeyboardInterrupt


class _DatabaseLockedAfterDelivery(FakeBridge):
    """Delivers, then another process takes the SQLite write lock for good."""

    def __init__(self, path: Path, db_path: Path) -> None:
        super().__init__(path)
        self.other = sqlite3.connect(db_path, check_same_thread=False)

    def send_text(self, chat_id: str, text: str) -> str:
        message_id = super().send_text(chat_id, text)
        self.other.execute("BEGIN IMMEDIATE")
        return message_id


def _budget_of_one() -> dict[str, Any]:
    return {**auto_policy(), "rate_limit": {"max_auto_per_hour": 1}}


def test_auto_send_interrupted_after_delivery_still_uses_the_budget(store: Store) -> None:
    store.set_policy("chat-1", _budget_of_one())
    bridge = _DiesAfterDelivery(SCENARIO_PATH)
    gate = SendGate(store, bridge=bridge, clock=lambda: float(BASE_TS + 1000))

    with pytest.raises(KeyboardInterrupt):
        gate.request_send("chat-1", "first")

    (row,) = store.list_queued_sends(status="sending")
    assert (row["text"], row["approved_by"]) == ("first", "auto-policy")
    assert gate.request_send("chat-1", "second").status == "queued"
    assert len(bridge.outbox) == 1


def test_auto_send_that_cannot_be_recorded_afterwards_is_reported_sent(store: Store) -> None:
    store.set_policy("chat-1", _budget_of_one())
    bridge = _DatabaseLockedAfterDelivery(SCENARIO_PATH, store.db_path)
    gate = SendGate(store, bridge=bridge, clock=lambda: float(BASE_TS + 1000))

    result = gate.request_send("chat-1", "first")
    bridge.other.rollback()

    assert result.status == "sent"
    assert [r["text"] for r in store.list_queued_sends(status="sending")] == ["first"]
    assert gate.request_send("chat-1", "second").status == "queued"
    assert len(bridge.outbox) == 1


def test_release_that_cannot_be_recorded_afterwards_is_reported_sent(store: Store) -> None:
    bridge = _DatabaseLockedAfterDelivery(SCENARIO_PATH, store.db_path)
    gate = SendGate(store, bridge=bridge, clock=lambda: float(BASE_TS + 1000))
    queue_id = _queued(gate)

    result = gate.approve(queue_id)
    bridge.other.rollback()

    assert result.status == "sent"
    # not closed, and never offered for a second release
    assert store.get_queued_send(queue_id)["status"] == "sending"  # type: ignore[index]
    assert gate.approve(queue_id).status == "denied"
    assert len(bridge.outbox) == 1


class _LosesTheAcknowledgement(FakeBridge):
    def send_text(self, chat_id: str, text: str) -> str:
        super().send_text(chat_id, text)
        raise ConnectionError("connection lost")


def test_asking_again_after_an_unconfirmed_send_does_not_send_it_again(store: Store) -> None:
    store.set_policy("chat-1", auto_policy())
    bridge = _LosesTheAcknowledgement(SCENARIO_PATH)
    gate = SendGate(store, bridge=bridge, clock=lambda: float(BASE_TS + 1000))
    assert gate.request_send("chat-1", "once").status == "denied"

    again = gate.request_send("chat-1", "once")

    assert again.status == "queued" and "may already have been delivered" in again.reason
    assert [m["text"] for m in bridge.outbox] == ["once"]


def test_delivered_auto_send_leaves_no_queue_row(gate: SendGate, store: Store) -> None:
    store.set_policy("chat-1", auto_policy())
    assert gate.request_send("chat-1", "ok").status == "sent"
    assert store.list_queued_sends(status=None) == []


def _break_inserts(store: Store, table: str) -> None:
    conn = sqlite3.connect(store.db_path)
    conn.execute(
        f"CREATE TRIGGER broken BEFORE INSERT ON {table} "
        "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )
    conn.commit()
    conn.close()


def test_a_send_that_cannot_be_recorded_still_uses_the_rate_limit(
    gate: SendGate, store: Store, bridge: FakeBridge
) -> None:
    policy = auto_policy()
    policy["rate_limit"]["max_auto_per_hour"] = 1
    store.set_policy("chat-1", policy)
    _break_inserts(store, "audit_log")

    for _ in range(3):  # an agent retrying on errors
        with suppress(sqlite3.Error):
            gate.request_send("chat-1", "hello")

    assert len(bridge.outbox) == 1
    stuck = store.list_queued_sends(status="sending")
    assert [(r["text"], r["approved_by"]) for r in stuck] == [("hello", "auto-policy")]


def test_nothing_is_sent_when_the_intent_cannot_be_written(
    gate: SendGate, store: Store, bridge: FakeBridge
) -> None:
    store.set_policy("chat-1", auto_policy())
    _break_inserts(store, "send_queue")

    with pytest.raises(sqlite3.Error):
        gate.request_send("chat-1", "hello")

    assert bridge.outbox == []


def _impatient(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail after 50 ms, not 5 s, when another connection holds the write lock."""
    connect = store._connect

    def quick() -> sqlite3.Connection:
        conn = connect()
        conn.execute("PRAGMA busy_timeout=50")
        return conn

    monkeypatch.setattr(store, "_connect", quick)


def _lock(store: Store) -> sqlite3.Connection:
    conn = sqlite3.connect(store.db_path)
    conn.execute("BEGIN IMMEDIATE")
    return conn


def test_nothing_is_sent_when_the_audit_row_cannot_be_written(
    store: Store, gate: SendGate, bridge: FakeBridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.set_policy("chat-1", auto_policy())
    _impatient(store, monkeypatch)
    lock = _lock(store)
    with pytest.raises(sqlite3.OperationalError):
        gate.request_send("chat-1", "hi")
    lock.close()
    assert bridge.outbox == []


def test_a_sent_message_stays_on_record_and_counted_when_the_store_locks_mid_send(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    locks: list[sqlite3.Connection] = []

    class LockingBridge(FakeBridge):
        def send_text(self, chat_id: str, text: str) -> str:
            message_id = super().send_text(chat_id, text)
            locks.append(_lock(store))
            return message_id

    store.set_policy("chat-1", {**auto_policy(), "rate_limit": {"max_auto_per_hour": 1}})
    _impatient(store, monkeypatch)
    bridge = LockingBridge(SCENARIO_PATH)
    gate = SendGate(store, bridge=bridge, clock=lambda: float(BASE_TS + 1000))

    assert gate.request_send("chat-1", "hi").status == "sent"  # it left: do not invite a retry
    locks.pop().close()
    assert store.list_audit() == []  # the unclosed queue row is the record
    stuck = store.list_queued_sends(status="sending")
    assert [(r["text"], r["approved_by"]) for r in stuck] == [("hi", "auto-policy")]
    assert gate.request_send("chat-1", "hi again").status == "queued"
    assert len(bridge.outbox) == 1


def test_a_failed_auto_send_leaves_one_queued_row_and_does_not_count(
    store: Store, bridge: FakeBridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(chat_id: str, text: str) -> str:
        raise SendNotDelivered("down")

    store.set_policy("chat-1", {**auto_policy(), "rate_limit": {"max_auto_per_hour": 1}})
    gate = SendGate(store, bridge=bridge, clock=lambda: float(BASE_TS + 1000))
    with monkeypatch.context() as patch:
        patch.setattr(bridge, "send_text", boom)
        assert gate.request_send("chat-1", "hi").status == "queued"
    assert [(r["action"], r["approved_by"]) for r in store.list_audit()] == [("send_queued", None)]
    assert gate.request_send("chat-1", "hi").status == "sent"


# -- a repeat of a send that was never confirmed --------------------------------------


@pytest.fixture
def moving_clock() -> list[float]:
    return [float(BASE_TS + 1000)]


def _unconfirmed(store: Store, clock: list[float]) -> tuple[SendGate, FakeBridge]:
    bridge = _LosesTheAcknowledgement(SCENARIO_PATH)
    return SendGate(store, bridge=bridge, clock=lambda: clock[0]), bridge


def test_asking_again_after_an_unconfirmed_release_does_not_send_it_again(
    store: Store, moving_clock: list[float]
) -> None:
    gate, bridge = _unconfirmed(store, moving_clock)
    queued = gate.request_send("chat-1", "see you")  # no policy: a human releases it
    assert queued.queue_id is not None
    assert gate.approve(queued.queue_id).status == "denied"
    store.set_policy("chat-1", auto_policy())

    again = gate.request_send("chat-1", "see you")

    assert again.status == "queued" and "may already have been delivered" in again.reason
    assert len(bridge.outbox) == 1


def test_a_repeat_queued_by_another_rule_warns_the_approver_too(
    store: Store, moving_clock: list[float]
) -> None:
    store.set_policy("chat-1", _budget_of_one())
    gate, _ = _unconfirmed(store, moving_clock)
    gate.request_send("chat-1", "see you")

    again = gate.request_send("chat-1", "see you")
    other = gate.request_send("chat-1", "something else")

    assert "rate limit" in again.reason and "may already have been delivered" in again.reason
    assert "rate limit" in other.reason and "delivered" not in other.reason
    assert again.queue_id is not None
    row = store.get_queued_send(again.queue_id)
    assert row is not None and row["reason"] == again.reason  # what the console prints


@pytest.mark.parametrize("released", [False, True], ids=["auto", "released"])
@pytest.mark.parametrize(("later", "held"), [(1800, True), (3601, False)])
def test_a_repeat_is_held_for_an_hour_after_the_send_was_attempted(
    store: Store, moving_clock: list[float], released: bool, later: int, held: bool
) -> None:
    gate, bridge = _unconfirmed(store, moving_clock)
    if released:
        queued = gate.request_send("chat-1", "see you")
        assert queued.queue_id is not None
        moving_clock[0] += 86_400  # it waited a day in the queue
        gate.approve(queued.queue_id)
        store.set_policy("chat-1", auto_policy())
    else:
        store.set_policy("chat-1", auto_policy())
        gate.request_send("chat-1", "see you")
    assert len(bridge.outbox) == 1

    moving_clock[0] += later
    gate.request_send("chat-1", "see you")

    assert len(bridge.outbox) == (1 if held else 2)


# -- a queue change and its audit row are one transaction ------------------------------


def test_a_request_that_cannot_be_audited_leaves_nothing_to_release(
    gate: SendGate, store: Store
) -> None:
    _break_inserts(store, "audit_log")
    with pytest.raises(sqlite3.Error):  # the agent sees an error, and may ask again
        gate.request_send("chat-1", "hello")
    assert store.list_queued_sends(status=None) == []


def test_a_rejection_that_cannot_be_audited_leaves_the_row_pending(
    gate: SendGate, store: Store
) -> None:
    queue_id = _queued(gate)
    _break_inserts(store, "audit_log")
    with pytest.raises(sqlite3.Error):
        gate.reject(queue_id)
    row = store.get_queued_send(queue_id)
    assert row is not None and (row["status"], row["resolved_ts"]) == ("pending", None)


def test_a_failed_release_that_cannot_be_audited_is_not_offered_again(store: Store) -> None:
    gate = SendGate(store, bridge=_FailingBridge(), clock=lambda: float(BASE_TS + 1000))
    queue_id = _queued(gate)
    _break_inserts(store, "audit_log")
    with pytest.raises(sqlite3.Error):
        gate.approve(queue_id)
    assert gate.list_pending() == []
