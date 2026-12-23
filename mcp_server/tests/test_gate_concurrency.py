"""Concurrency tests for `SendGate`: two approvers must never both send the
same queued row, and concurrent auto-sends must never exceed
`max_auto_per_hour`. The bridge is slowed down on purpose so a
check-then-send implementation loses the race every time instead of
occasionally.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from shared.bridge import SendNotDelivered
from shared.store import Message, Store

from mcp_server.gate import GateResult, SendGate

NOW = 1_751_871_600
THREADS = 8


class SlowBridge:
    """Records every send; sleeps inside `send_text` to widen race windows."""

    def __init__(self, delay: float = 0.05, fail_first: int = 0) -> None:
        self.outbox: list[dict[str, str]] = []
        self._delay = delay
        self._fail_first = fail_first
        self._lock = threading.Lock()

    def poll(self, after: str | None) -> list[Any]:
        return []

    def download_media(self, media_ref: str) -> bytes:
        return b""

    def send_text(self, chat_id: str, text: str) -> str:
        time.sleep(self._delay)
        with self._lock:
            if self._fail_first > 0:
                self._fail_first -= 1
                raise SendNotDelivered("transport down")
            message_id = f"sent-{len(self.outbox) + 1}"
            self.outbox.append({"id": message_id, "chat_id": chat_id, "text": text})
            return message_id


def auto_policy(max_per_hour: int) -> dict[str, Any]:
    return {
        "mode": "auto_validé",
        "auto_reply": {"enabled": True, "allow_when": {}, "never_when": {}},
        "rate_limit": {"max_auto_per_hour": max_per_hour},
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
            ts=NOW - 5000,
            direction="in",
            modality="text",
            content_text="hello",
            processed=1,
        )
    )
    return s


def run_concurrently(n: int, fn: Callable[[int], GateResult]) -> list[GateResult]:
    barrier = threading.Barrier(n)
    results: list[GateResult | None] = [None] * n

    def worker(i: int) -> None:
        barrier.wait()
        results[i] = fn(i)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert all(r is not None for r in results), "a worker did not finish"
    return [r for r in results if r is not None]


def test_concurrent_approvers_send_exactly_once(store: Store) -> None:
    bridge = SlowBridge()
    gate = SendGate(store, bridge=bridge, clock=lambda: float(NOW))
    queued = gate.request_send("chat-1", "hello there")
    assert queued.status == "queued" and queued.queue_id is not None

    results = run_concurrently(THREADS, lambda i: gate.approve(queued.queue_id, f"human-{i}"))

    assert [r.status for r in results].count("sent") == 1
    assert len(bridge.outbox) == 1
    sends = [a for a in store.list_audit(limit=100) if a["action"] == "send"]
    assert len(sends) == 1
    row = store.get_queued_send(queued.queue_id)
    assert row is not None and row["status"] == "approved"
    assert row["sent_message_id"] == bridge.outbox[0]["id"]


def test_approvers_on_separate_gates_and_stores_send_once(store: Store) -> None:
    """The approval CLI is a separate process with its own `Store`: the claim
    must hold in the database, not in a per-object lock."""
    bridge = SlowBridge()
    queued = SendGate(store, bridge=bridge, clock=lambda: float(NOW)).request_send("chat-1", "hi")
    assert queued.queue_id is not None
    gates = [
        SendGate(Store(store.db_path), bridge=bridge, clock=lambda: float(NOW))
        for _ in range(THREADS)
    ]

    results = run_concurrently(THREADS, lambda i: gates[i].approve(queued.queue_id))

    assert [r.status for r in results].count("sent") == 1
    assert len(bridge.outbox) == 1


def test_bridge_failure_releases_the_claim_for_a_retry(store: Store) -> None:
    bridge = SlowBridge(delay=0, fail_first=1)
    gate = SendGate(store, bridge=bridge, clock=lambda: float(NOW))
    queued = gate.request_send("chat-1", "hi")
    assert queued.queue_id is not None

    first = gate.approve(queued.queue_id)
    assert first.status == "denied" and "row stays pending" in first.reason
    row = store.get_queued_send(queued.queue_id)
    assert row is not None and row["status"] == "pending"
    assert bridge.outbox == []

    second = gate.approve(queued.queue_id)
    assert second.status == "sent"
    assert len(bridge.outbox) == 1
    third = gate.approve(queued.queue_id)
    assert third.status == "denied" and "already resolved" in third.reason
    assert len(bridge.outbox) == 1


def test_reject_cannot_steal_a_row_being_sent(store: Store) -> None:
    bridge = SlowBridge(delay=0.3)
    gate = SendGate(store, bridge=bridge, clock=lambda: float(NOW))
    queued = gate.request_send("chat-1", "hi")
    assert queued.queue_id is not None
    approver = threading.Thread(target=gate.approve, args=(queued.queue_id,))
    approver.start()
    time.sleep(0.1)  # approver is now inside send_text

    rejected = gate.reject(queued.queue_id)
    approver.join(timeout=10)

    assert rejected.status == "denied"
    assert len(bridge.outbox) == 1
    row = store.get_queued_send(queued.queue_id)
    assert row is not None and row["status"] == "approved"


def test_concurrent_auto_sends_respect_rate_limit(store: Store) -> None:
    store.set_policy("chat-1", auto_policy(max_per_hour=2))
    bridge = SlowBridge()
    gate = SendGate(store, bridge=bridge, clock=lambda: float(NOW))

    results = run_concurrently(THREADS, lambda i: gate.request_send("chat-1", f"msg {i}"))

    assert len(bridge.outbox) == 2
    assert [r.status for r in results].count("sent") == 2
    assert [r.status for r in results].count("queued") == THREADS - 2
    assert store.count_audit("send", chat_id="chat-1", approved_by="auto-policy") == 2
    # exactly one audit row per decision
    assert len(store.list_audit(limit=100)) == THREADS
