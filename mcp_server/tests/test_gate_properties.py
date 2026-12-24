"""Property tests (hypothesis) for the send gate.

Invariants checked over random policies, texts, chat ids, kill-switch states
and clock values, against a recording bridge:

- nothing reaches the bridge unless an independent `evaluate` call allows it
  and the kill switch is off;
- every `request_send` writes exactly one audit row;
- a malformed policy never crashes the gate and never sends;
- auto sends never exceed `max_auto_per_hour` in any one-hour window.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from shared.store import Message, Store

from mcp_server.gate import KILL_SWITCH_ENV, SendGate
from mcp_server.policy import SendContext, evaluate

SETTINGS = settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)

CHAT_IDS = st.sampled_from(["chat-1", "42", "-1001234", "@alice", "chat-ü"])
# Texts: free-form plus fragments that trip the money/credential heuristic.
TEXTS = st.one_of(
    st.text(max_size=60),
    st.sampled_from(
        ["hello", "my IBAN FR7630006000011234567890189", "pay 300 €", "ok", "mot de passe: x"]
    ),
    st.builds(
        " ".join, st.lists(st.sampled_from(["see", "you", "rib", "2fa", "12", "$5"]), max_size=4)
    ),
)
CLOCKS = st.integers(min_value=0, max_value=4_000_000_000)
MODES = st.sampled_from(
    ["manual", "manuel", "assisted", "assisté", "auto", "auto_validé", "auto_valide", "AUTO", "x"]
)

_json_leaf = (
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=8)
)
JSON_ANY = st.recursive(
    _json_leaf,
    lambda inner: (
        st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=8), inner, max_size=3)
    ),
    max_leaves=8,
)


def _maybe(strategy: st.SearchStrategy[Any]) -> st.SearchStrategy[Any]:
    return st.one_of(st.none(), strategy)


@st.composite
def wellformed_policies(draw: st.DrawFn) -> dict[str, Any]:
    allow_when = {
        k: v
        for k, v in {
            "sender_in": draw(
                _maybe(st.lists(st.sampled_from(["chat-1", "42", "@alice"]), max_size=3))
            ),
            "intent_in": draw(_maybe(st.lists(st.text(max_size=5), max_size=2))),
            "confidence_min": draw(_maybe(st.floats(min_value=0, max_value=1))),
            "business_hours_only": draw(_maybe(st.booleans())),
        }.items()
        if v is not None
    }
    never_when = {
        k: draw(st.booleans())
        for k in ("contains_money_or_credentials", "is_group", "first_message_from_contact")
    }
    return {
        "mode": draw(MODES),
        "auto_reply": {
            "enabled": draw(st.booleans()),
            "allow_when": allow_when,
            "never_when": never_when,
        },
        "rate_limit": {"max_auto_per_hour": draw(st.integers(min_value=0, max_value=4))},
    }


@st.composite
def malformed_policies(draw: st.DrawFn) -> Any:
    """Auto-mode policies with wrongly typed values under the keys the
    evaluator reads (plus arbitrary junk elsewhere)."""
    junk = JSON_ANY
    return {
        "mode": draw(st.one_of(MODES, junk)),
        "auto_reply": draw(
            st.one_of(
                junk,
                st.fixed_dictionaries(
                    {
                        "enabled": junk,
                        "allow_when": st.one_of(
                            junk,
                            st.fixed_dictionaries(
                                {},
                                optional={
                                    "sender_in": junk,
                                    "intent_in": junk,
                                    "confidence_min": junk,
                                    "business_hours_only": junk,
                                },
                            ),
                        ),
                        "never_when": junk,
                    }
                ),
            )
        ),
        "rate_limit": draw(st.one_of(junk, st.fixed_dictionaries({"max_auto_per_hour": junk}))),
    }


POLICIES = st.one_of(st.none(), wellformed_policies(), malformed_policies(), JSON_ANY)


class RecordingBridge:
    def __init__(self) -> None:
        self.outbox: list[tuple[str, str]] = []

    def poll(self, after: str | None) -> list[Any]:
        return []

    def download_media(self, media_ref: str) -> bytes:
        return b""

    def send_text(self, chat_id: str, text: str) -> str:
        self.outbox.append((chat_id, text))
        return f"m-{len(self.outbox)}"


def _fresh_store(tmp_path: Path) -> Store:
    return Store(tmp_path / f"{uuid.uuid4().hex}.db")


def kill_on(value: str | None) -> bool:
    return value is not None and value.strip().lower() in {"1", "true", "yes", "on"}


def _seed(
    store: Store, chat_id: str, policy: Any, *, is_group: bool = False, has_history: bool = True
) -> None:
    """Policies live as JSON on the chat row; non-dict values are stored
    as-is to exercise the evaluator's handling of them."""
    store.upsert_chat(chat_id, name="x", is_group=is_group)
    if has_history:
        store.upsert_message(
            Message(
                id="h-1",
                chat_id=chat_id,
                sender_id="peer",
                ts=1,
                direction="in",
                modality="text",
                content_text="earlier",
                processed=1,
            )
        )
    if policy is not None:
        store.set_policy(chat_id, policy)


@SETTINGS
@given(
    policy=POLICIES,
    text=TEXTS,
    chat_id=CHAT_IDS,
    now=CLOCKS,
    kill=st.sampled_from([None, "", "0", "1", "true", "ON", "yes", "no"]),
    confidence=_maybe(st.floats(min_value=0, max_value=1)),
    is_group=st.booleans(),
    has_history=st.booleans(),
)
def test_nothing_is_sent_unless_the_decision_allows_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: Any,
    text: str,
    chat_id: str,
    now: int,
    kill: str | None,
    confidence: float | None,
    is_group: bool,
    has_history: bool,
) -> None:
    if kill is None:
        monkeypatch.delenv(KILL_SWITCH_ENV, raising=False)
    else:
        monkeypatch.setenv(KILL_SWITCH_ENV, kill)
    store = _fresh_store(tmp_path)
    _seed(store, chat_id, policy, is_group=is_group, has_history=has_history)
    bridge = RecordingBridge()
    gate = SendGate(store, bridge=bridge, clock=lambda: float(now))

    result = gate.request_send(chat_id, text, confidence=confidence)

    # Independent oracle: same facts the gate reads, fresh store => no prior auto sends.
    try:
        outcome = evaluate(
            store.get_policy(chat_id),
            SendContext(
                chat_id=chat_id,
                text=text,
                is_group=is_group,
                is_first_contact=not has_history,
                confidence=confidence,
                now=now,
            ),
        ).outcome
    except Exception:
        outcome = "deny"  # an unintelligible policy must fail closed
    expect_sent = outcome == "allow" and not kill_on(kill)

    assert (result.status == "sent") == expect_sent
    assert bridge.outbox == ([(chat_id, text)] if expect_sent else [])
    if kill_on(kill):
        assert result.status == "denied"
    # exactly one audit row per call
    assert len(store.list_audit(limit=1000)) == 1


@SETTINGS
@given(policy=malformed_policies(), text=TEXTS, now=CLOCKS)
def test_malformed_policies_fail_closed(tmp_path: Path, policy: Any, text: str, now: int) -> None:
    store = _fresh_store(tmp_path)
    _seed(store, "chat-1", policy)
    bridge = RecordingBridge()
    gate = SendGate(store, bridge=bridge, clock=lambda: float(now))

    result = gate.request_send("chat-1", text)

    assert result.status in ("sent", "queued", "denied")
    if result.status != "sent":
        assert bridge.outbox == []
    else:
        # a send is only legitimate if the policy really is a well-formed auto policy
        assert isinstance(policy["mode"], str)
        assert policy["mode"].strip().lower() in {
            "auto",
            "auto_validé",
            "auto_valide",
            "autovalidé",
            "autovalide",
        }
        auto_reply = policy["auto_reply"]
        assert isinstance(auto_reply, dict) and auto_reply.get("enabled") is True
        for section in (
            auto_reply.get("never_when"),
            auto_reply.get("allow_when"),
            policy.get("rate_limit"),
        ):
            assert section is None or isinstance(section, dict)


@SETTINGS
@given(
    max_per_hour=st.integers(min_value=0, max_value=4),
    gaps=st.lists(st.integers(min_value=0, max_value=2400), min_size=1, max_size=14),
    start=st.integers(min_value=10_000, max_value=1_000_000),
)
def test_auto_sends_never_exceed_the_hourly_limit(
    tmp_path: Path, max_per_hour: int, gaps: list[int], start: int
) -> None:
    store = _fresh_store(tmp_path)
    store.upsert_chat("chat-1", name="A", is_group=False)
    store.set_policy(
        "chat-1",
        {
            "mode": "auto",
            "auto_reply": {"enabled": True, "allow_when": {}, "never_when": {}},
            "rate_limit": {"max_auto_per_hour": max_per_hour},
        },
    )
    bridge = RecordingBridge()
    clock = [float(start)]
    gate = SendGate(store, bridge=bridge, clock=lambda: clock[0])

    send_times: list[int] = []
    for gap in gaps:
        clock[0] += gap
        result = gate.request_send("chat-1", "ok")
        if result.status == "sent":
            send_times.append(int(clock[0]))

    assert len(bridge.outbox) == len(send_times)
    for t in send_times:
        in_window = [s for s in send_times if t <= s < t + 3600]
        assert len(in_window) <= max_per_hour
