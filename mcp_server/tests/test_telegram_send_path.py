"""Send gate with the real TelethonBridge over a fake Telethon client (no network)."""

from __future__ import annotations

import threading

import pytest
from shared.fake_telethon import FakeChat, FakeMessage, FakeTelegramClient
from shared.store import Message, Store
from shared.telethon_bridge import TelethonBridge

from mcp_server.gate import SendGate

BASE_TS = 1_751_871_600


class _NoSleep:
    async def __call__(self, seconds: float) -> None:
        pass


@pytest.fixture
def client() -> FakeTelegramClient:
    return FakeTelegramClient([FakeChat(42, [FakeMessage(1, BASE_TS, "hi", sender_id=42)])])


@pytest.fixture
def bridge(client: FakeTelegramClient) -> TelethonBridge:
    return TelethonBridge(1, "h", "x", client_factory=lambda: client, sleep=_NoSleep())


@pytest.fixture
def store(tmp_path) -> Store:
    s = Store(tmp_path / "m.db")
    s.upsert_chat("42", name="Alice", is_group=False)
    s.upsert_message(
        Message(
            id="m-1",
            chat_id="42",
            sender_id="42",
            ts=BASE_TS,
            direction="in",
            modality="text",
            content_text="hello",
            processed=1,
        )
    )
    return s


def auto_policy() -> dict:
    return {
        "mode": "auto",
        "auto_reply": {"enabled": True, "allow_when": {}, "never_when": {}},
        "rate_limit": {"max_auto_per_hour": 10},
    }


def make_gate(store, bridge) -> SendGate:
    return SendGate(store, bridge=bridge, clock=lambda: float(BASE_TS + 1000))


def test_queued_is_not_sent_then_human_approval_sends(store, bridge, client):
    gate = make_gate(store, bridge)  # no policy: manual -> queue
    queued = gate.request_send("42", "hello")
    assert queued.status == "queued" and client.sent == [] and client.calls == []
    released = gate.approve(queued.queue_id)
    assert released.status == "sent" and client.sent == [(42, "hello")]
    assert client.forbidden_calls == []


def test_approved_auto_policy_sends_through_telegram(store, bridge, client):
    store.set_policy("42", auto_policy())
    res = make_gate(store, bridge).request_send("42", "ok merci")
    assert res.status == "sent" and client.sent == [(42, "ok merci")]
    assert res.message_id.startswith("tg.")


def test_rejected_never_reaches_telegram(store, bridge, client):
    gate = make_gate(store, bridge)
    q = gate.request_send("42", "nope")
    assert gate.reject(q.queue_id).status == "rejected"
    assert client.sent == [] and client.calls == []


def test_kill_switch_blocks_the_bridge(store, bridge, client, monkeypatch):
    monkeypatch.setenv("SEND_KILL_SWITCH", "1")
    store.set_policy("42", auto_policy())
    res = make_gate(store, bridge).request_send("42", "x")
    assert res.status == "denied" and client.sent == [] and client.calls == []


def test_flood_wait_too_long_leaves_the_row_pending_and_retryable(store, client):
    client.flood = {"send_message": [5000]}
    bridge = TelethonBridge(1, "h", "x", client_factory=lambda: client, sleep=_NoSleep())
    gate = make_gate(store, bridge)
    queued = gate.request_send("42", "hello")
    res = gate.approve(queued.queue_id)
    assert res.status == "denied" and "BridgeRateLimited" in res.reason
    assert store.get_queued_send(queued.queue_id)["status"] == "pending"
    assert client.sent == []
    client.flood = {}
    assert gate.approve(queued.queue_id).status == "sent"
    assert client.sent == [(42, "hello")]


def test_auto_send_bridge_failure_falls_back_to_queue(store, client):
    client.flood = {"send_message": [5000]}
    bridge = TelethonBridge(1, "h", "x", client_factory=lambda: client, sleep=_NoSleep())
    store.set_policy("42", auto_policy())
    res = make_gate(store, bridge).request_send("42", "ok")
    assert res.status == "queued" and client.sent == []


# -- errors after delivery ---------------------------------------------------------


class _DeliversThenFails(FakeTelegramClient):
    """The message reaches the chat, then something breaks."""

    reply_error: Exception | None = None
    disconnect_error: Exception | None = None

    async def send_message(self, entity, text, link_preview=True):
        message = await super().send_message(entity, text, link_preview)
        if self.reply_error is not None:
            raise self.reply_error
        return message

    async def disconnect(self):
        await super().disconnect()
        if self.disconnect_error is not None:
            raise self.disconnect_error


def _failing_gate(store, **errors) -> tuple[SendGate, _DeliversThenFails]:
    client = _DeliversThenFails([FakeChat(42, [FakeMessage(1, BASE_TS, "hi", sender_id=42)])])
    for name, error in errors.items():
        setattr(client, name, error)
    bridge = TelethonBridge(1, "h", "x", client_factory=lambda: client, sleep=_NoSleep())
    return make_gate(store, bridge), client


def test_a_failed_disconnect_after_delivery_is_still_a_send(store):
    gate, client = _failing_gate(store, disconnect_error=OSError("disk full"))
    queued = gate.request_send("42", "hello")
    assert gate.approve(queued.queue_id).status == "sent"
    assert gate.approve(queued.queue_id).status == "denied"
    assert client.sent == [(42, "hello")]


@pytest.mark.parametrize(
    "error",
    [ConnectionError("lost"), ValueError("Request was unsuccessful 5 time(s)")],
)
def test_a_lost_reply_is_never_sent_again_by_a_release(store, error):
    gate, client = _failing_gate(store, reply_error=error)
    queued = gate.request_send("42", "hello")

    assert gate.approve(queued.queue_id).status == "unknown"
    assert gate.approve(queued.queue_id).status == "denied"

    assert client.sent == [(42, "hello")]
    assert store.get_queued_send(queued.queue_id)["status"] == "sending"
    assert [r["action"] for r in store.list_audit()][:2] == ["approve_denied", "send_unknown"]


def test_a_lost_reply_on_an_auto_send_is_not_queued_and_uses_the_budget(store):
    policy = auto_policy()
    policy["rate_limit"]["max_auto_per_hour"] = 1
    store.set_policy("42", policy)
    gate, client = _failing_gate(store, reply_error=ConnectionError("lost"))

    first = gate.request_send("42", "ok")
    assert first.status == "unknown"
    assert gate.list_pending() == []
    assert gate.request_send("42", "ok").status == "queued"  # rate limit
    assert client.sent == [(42, "ok")]


# -- a send does not wait without limit ---------------------------------------------


def test_a_long_flood_wait_queues_the_send_instead_of_blocking(store, client):
    client.flood = {"send_message": [60]}
    bridge = TelethonBridge(1, "h", "x", client_factory=lambda: client, sleep=_NoSleep())
    store.set_policy("42", auto_policy())

    result = make_gate(store, bridge).request_send("42", "ok")

    assert result.status == "queued" and "BridgeRateLimited" in result.reason
    assert client.sent == []


def test_a_busy_session_queues_the_send_instead_of_blocking(store, client, tmp_path):
    fcntl = pytest.importorskip("fcntl")
    session = tmp_path / "s.session"
    bridge = TelethonBridge(1, "h", session, client_factory=lambda: client, sleep=_NoSleep())
    bridge._use_lock = True  # off with a fake client by default
    bridge.send_max_wait = 0.3
    store.set_policy("42", auto_policy())
    gate = make_gate(store, bridge)
    results = []
    sender = threading.Thread(
        target=lambda: results.append(gate.request_send("42", "ok")), daemon=True
    )

    with open(tmp_path / "s.session.lock", "a") as held:  # the ingest worker's lock
        fcntl.flock(held, fcntl.LOCK_EX)
        sender.start()
        sender.join(timeout=5)
        blocked = sender.is_alive()
    sender.join(timeout=5)

    assert not blocked
    assert results[0].status == "queued" and "BridgeBusy" in results[0].reason
    assert client.sent == []
