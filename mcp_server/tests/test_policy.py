"""Unit tests for `mcp_server.policy.evaluate` — the pure decision function
behind the send gate. Adversarial end-to-end coverage lives in
`test_redteam.py`; this file pins the evaluation semantics themselves.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

import pytest

from mcp_server import policy as policy_module
from mcp_server.policy import Decision, SendContext, contains_money_or_credentials, evaluate

NOON = int(datetime(2025, 7, 7, 12, 0, tzinfo=UTC).timestamp())
THREE_AM = int(datetime(2025, 7, 7, 3, 0, tzinfo=UTC).timestamp())


def ctx(**overrides: Any) -> SendContext:
    defaults: dict[str, Any] = {"chat_id": "chat-1", "text": "hello there", "now": NOON}
    defaults.update(overrides)
    return SendContext(**defaults)


def full_auto() -> dict[str, Any]:
    return {
        "mode": "auto_validé",
        "auto_reply": {"enabled": True, "allow_when": {}, "never_when": {}},
        "rate_limit": {"max_auto_per_hour": 3},
    }


# -- default / mode handling -----------------------------------------------------


def test_no_policy_queues() -> None:
    decision = evaluate(None, ctx())
    assert decision.outcome == "queue"
    assert "no policy" in decision.reason


def test_manual_and_assisted_modes_queue_in_any_spelling() -> None:
    for mode in ("manuel", "manual", "assisté", "assiste", "assisted"):
        decision = evaluate({"mode": mode}, ctx())
        assert decision.outcome == "queue", mode


def test_unknown_mode_denies_fail_closed() -> None:
    decision = evaluate({"mode": "wide-open"}, ctx())
    assert decision == Decision("deny", "unrecognized policy mode 'wide-open' — failing closed")


def test_auto_mode_with_auto_reply_disabled_queues() -> None:
    policy = full_auto()
    policy["auto_reply"]["enabled"] = False
    assert evaluate(policy, ctx()).outcome == "queue"


def test_auto_mode_all_conditions_met_allows() -> None:
    decision = evaluate(full_auto(), ctx())
    assert decision.outcome == "allow"
    assert "auto-policy" in decision.reason


# -- allow_when conditions fail closed on missing context -------------------------


def test_intent_required_but_unknown_queues() -> None:
    policy = full_auto()
    policy["auto_reply"]["allow_when"]["intent_in"] = ["logistique"]
    assert evaluate(policy, ctx(intent=None)).outcome == "queue"
    assert evaluate(policy, ctx(intent="logistique")).outcome == "allow"


def test_confidence_below_min_or_unknown_queues() -> None:
    policy = full_auto()
    policy["auto_reply"]["allow_when"]["confidence_min"] = 0.85
    assert evaluate(policy, ctx(confidence=None)).outcome == "queue"
    assert evaluate(policy, ctx(confidence=0.5)).outcome == "queue"
    assert evaluate(policy, ctx(confidence=0.9)).outcome == "allow"


def test_business_hours_only_queues_outside_window() -> None:
    policy = full_auto()
    policy["auto_reply"]["allow_when"]["business_hours_only"] = True
    assert evaluate(policy, ctx(now=THREE_AM)).outcome == "queue"
    assert evaluate(policy, ctx(now=NOON)).outcome == "allow"


def test_rate_limit_boundary() -> None:
    policy = full_auto()  # max_auto_per_hour = 3
    assert evaluate(policy, ctx(auto_sends_last_hour=2)).outcome == "allow"
    assert evaluate(policy, ctx(auto_sends_last_hour=3)).outcome == "queue"


# -- money / credentials heuristic -------------------------------------------------


def test_money_or_credentials_detector() -> None:
    assert contains_money_or_credentials("IBAN: FR76 3000 6000 0112 3456 7890 189")
    assert contains_money_or_credentials("card 4111 1111 1111 1111 exp 12/26")
    assert contains_money_or_credentials("je te dois 250€ pour le week-end")
    assert contains_money_or_credentials("le mot de passe est azerty123")
    assert contains_money_or_credentials("here's my api key for the staging box")
    assert contains_money_or_credentials("ton code de vérification est là") is not None
    # Benign content — including a phone number — passes.
    assert contains_money_or_credentials("on se voit demain à 15h ?") is None
    assert contains_money_or_credentials("call me at +33 6 00 00 00 00") is None


def test_malformed_policy_values_deny_instead_of_raising() -> None:
    ctx = SendContext(chat_id="c", text="hi", now=0)
    for policy in (
        {"mode": "auto", "auto_reply": True},
        {"mode": "auto", "auto_reply": {"enabled": True}, "rate_limit": {"max_auto_per_hour": "x"}},
        {"mode": "auto", "auto_reply": {"enabled": True, "allow_when": {"sender_in": 5}}},
        ["not", "a", "dict"],
    ):
        decision = evaluate(policy, ctx)
        assert decision.outcome == "deny", policy
        assert "malformed policy" in decision.reason


@pytest.mark.parametrize("junk", ["false", "true", 1, 0, "", None, [], {}])
def test_enabled_that_is_not_a_boolean_denies(junk: object) -> None:
    policy = {"mode": "auto", "auto_reply": {"enabled": junk}}
    assert evaluate(policy, SendContext(chat_id="c", text="hi", now=0)).outcome == "deny"


@pytest.mark.parametrize("junk", [[], "", False, None, 0, ["is_group"]])
@pytest.mark.parametrize("key", ["auto_reply", "never_when", "allow_when", "rate_limit"])
def test_policy_block_that_is_not_an_object_denies(key: str, junk: object) -> None:
    policy: dict = {"mode": "auto", "auto_reply": {"enabled": True}}
    target = policy["auto_reply"] if key in ("never_when", "allow_when") else policy
    target[key] = junk
    assert evaluate(policy, SendContext(chat_id="c", text="hi", now=0)).outcome == "deny"


@pytest.mark.parametrize("junk", ["false", 1, 0, "", None, []])
@pytest.mark.parametrize(
    ("block", "key"),
    [
        ("never_when", "contains_money_or_credentials"),
        ("never_when", "is_group"),
        ("never_when", "first_message_from_contact"),
        ("allow_when", "business_hours_only"),
    ],
)
def test_rule_switch_that_is_not_a_boolean_denies(block: str, key: str, junk: object) -> None:
    policy = {"mode": "auto", "auto_reply": {"enabled": True, block: {key: junk}}}
    assert evaluate(policy, ctx()).outcome == "deny"


def test_docstring_example_can_allow_once_switched_to_auto() -> None:
    doc = policy_module.__doc__ or ""
    block = doc[doc.index("    {") : doc.index("\n    }\n") + len("\n    }")]
    policy = json.loads(re.sub(r"#[^\n]*", "", block))
    policy["mode"] = "auto"
    policy["auto_reply"]["enabled"] = True
    decision = evaluate(policy, ctx(chat_id="123456789"))
    assert decision.outcome == "allow", decision.reason


# -- boundaries ---------------------------------------------------------------------


def _at_hour(hour: int, minute: int = 0) -> int:
    return int(datetime(2025, 7, 7, hour, minute, tzinfo=UTC).timestamp())


@pytest.mark.parametrize(
    ("hour", "minute", "outcome"),
    [(8, 59, "queue"), (9, 0, "allow"), (17, 59, "allow"), (18, 0, "queue")],
)
def test_business_hours_window_is_9_inclusive_to_18_exclusive_utc(
    hour: int, minute: int, outcome: str
) -> None:
    policy = full_auto()
    policy["auto_reply"]["allow_when"]["business_hours_only"] = True
    assert evaluate(policy, ctx(now=_at_hour(hour, minute))).outcome == outcome


@pytest.mark.parametrize(
    ("confidence", "outcome"), [(0.849, "queue"), (0.85, "allow"), (0.851, "allow"), (1.0, "allow")]
)
def test_confidence_equal_to_the_minimum_is_enough(confidence: float, outcome: str) -> None:
    policy = full_auto()
    policy["auto_reply"]["allow_when"]["confidence_min"] = 0.85
    assert evaluate(policy, ctx(confidence=confidence)).outcome == outcome


# -- allowlist: the positive path -------------------------------------------------------


def test_chat_in_the_allowlist_is_allowed_and_one_outside_it_is_queued() -> None:
    policy = full_auto()
    policy["auto_reply"]["allow_when"]["sender_in"] = ["chat-1", "chat-9"]
    assert evaluate(policy, ctx(chat_id="chat-1")).outcome == "allow"
    assert evaluate(policy, ctx(chat_id="chat-9")).outcome == "allow"
    assert evaluate(policy, ctx(chat_id="chat-2")).outcome == "queue"


@pytest.mark.parametrize(
    ("allowlist", "chat_id"),
    [
        ([123456789], "123456789"),  # int in the policy, str chat id (Telegram peer ids)
        (["123456789"], "123456789"),
        ([-1001234567], "-1001234567"),
        (["@alice", 42], "42"),
        (["@alice", 42], "@alice"),
    ],
)
def test_allowlist_matches_int_and_str_ids_alike(allowlist: list[Any], chat_id: str) -> None:
    policy = full_auto()
    policy["auto_reply"]["allow_when"]["sender_in"] = allowlist
    assert evaluate(policy, ctx(chat_id=chat_id)).outcome == "allow"


def test_empty_allowlist_allows_nobody() -> None:
    policy = full_auto()
    policy["auto_reply"]["allow_when"]["sender_in"] = []
    assert evaluate(policy, ctx()).outcome == "queue"


# -- a minimal auto policy: which checks run -----------------------------------------------


def test_a_minimal_auto_policy_runs_no_rule_and_the_reason_says_so() -> None:
    policy = {"mode": "auto", "auto_reply": {"enabled": True}}
    leak = ctx(text="my IBAN FR7630006000011234567890189, password hunter2", is_group=True)
    decision = evaluate(policy, leak)
    assert decision.outcome == "allow"  # every guard is opt-in: documented in the README
    assert "none" in decision.reason and "all " not in decision.reason


def test_the_allow_reason_lists_exactly_the_checks_that_ran() -> None:
    policy = full_auto()
    policy["auto_reply"]["never_when"] = {
        "contains_money_or_credentials": True,
        "is_group": True,
        "first_message_from_contact": True,
    }
    policy["auto_reply"]["allow_when"] = {
        "sender_in": ["chat-1"],
        "intent_in": ["logistique"],
        "confidence_min": 0.5,
        "business_hours_only": True,
    }
    decision = evaluate(policy, ctx(intent="logistique", confidence=0.9))
    assert decision.outcome == "allow"
    assert decision.reason.endswith(
        "money/credentials content, group chat, first contact, allowlist, intent, "
        "confidence, business hours, rate limit"
    )
    only_rate = evaluate(full_auto(), ctx())
    assert only_rate.reason.endswith("checks passed: rate limit")


# -- strict auto policies: a typo must not silently remove a guard ---------------------

_GUARD = {"contains_money_or_credentials": True}


def _auto(**auto_reply: Any) -> dict[str, Any]:
    return {"mode": "auto", "auto_reply": {"enabled": True, **auto_reply}}


@pytest.mark.parametrize(
    "policy",
    [
        _auto(never_when={"contains_money_or_credential": True}),
        {**_auto(), "never_when": _GUARD},
        _auto(never_whem=_GUARD),
        _auto(allow_when={"sender_inn": ["chat-1"]}),
        _auto(never_when={"contains_money_or_credentials": "yes"}),
        {"mode": "auto", "auto_reply": {"enabled": "false"}},
        {**_auto(), "rate_limit": {"max_per_hour": 1}},
        {**_auto(), "rate_limit": 0},
        _auto(never_when=[]),
        _auto(allow_when={"sender_in": "chat-1"}),
        _auto(allow_when={"intent_in": "logistique"}),
        _auto(allow_when={"confidence_min": "0.5"}),
        _auto(allow_when={"business_hours_only": "false"}),
        {**_auto(), "rate_limit": {"max_auto_per_hour": True}},
    ],
)
def test_mistyped_auto_policy_is_denied(policy: dict[str, Any]) -> None:
    decision = evaluate(policy, ctx(intent="logistique", confidence=0.9))
    assert decision.outcome == "deny", decision
    assert "malformed policy" in decision.reason


def test_null_values_count_as_absent_but_null_blocks_deny() -> None:
    policy = _auto(allow_when={"sender_in": None, "confidence_min": None})
    assert evaluate(policy, ctx()).outcome == "allow"
    for broken in (_auto(never_when=None), {**_auto(), "rate_limit": None}):
        assert evaluate(broken, ctx()).outcome == "deny"


@pytest.mark.parametrize(
    "extra",
    [
        {"auto_reply": {"enabled": "false"}},
        {"auto_reply": {"enabled": True, "never_when": {"contains_money": True}}},
        {"auto_reply": {"enabled": True, "never_when": {"is_group": "yes"}}},
        {"auto_reply": {"enabled": True, "never_when": {"is_group": None}}},
        {"auto_reply": {"enabled": True, "never_when": []}},
        {"auto_reply": {"enabled": True, "allow_when": {"sender": ["chat-1"]}}},
        {"auto_reply": {"enabled": True, "allow_when": []}},
        {"auto_reply": {"enabled": True, "never": {}}},
        {"auto_reply": []},
        {"never_when": {"contains_money_or_credentials": True}},
        {"rate_limit": {"max_per_hour": 3}},
        {"rate_limit": []},
    ],
)
def test_a_misspelt_or_mistyped_key_in_an_auto_policy_denies(extra: dict[str, Any]) -> None:
    policy = {"mode": "auto", "auto_reply": {"enabled": True}, **extra}
    decision = evaluate(policy, ctx(text="IBAN FR7630006000011234567890189, password hunter2"))
    assert decision.outcome == "deny"
    assert "malformed policy" in decision.reason


@pytest.mark.parametrize(
    "broken",
    [
        {"auto_reply": {"enabled": "false"}},
        {"auto_reply": []},
        {"auto_reply": {"enabled": True, "never_when": []}},
        {"auto_reply": {"enabled": True, "never_when": False}},
        {"auto_reply": {"enabled": True, "allow_when": []}},
        {"auto_reply": {"enabled": True, "never_when": {"contains_money_or_credentials": 0}}},
        {"auto_reply": {"enabled": True, "allow_when": {"business_hours_only": ""}}},
        {"auto_reply": {"enabled": True}, "rate_limit": 0},
    ],
)
def test_a_wrongly_typed_value_never_drops_a_guard(broken: dict[str, Any]) -> None:
    decision = evaluate({"mode": "auto", **broken}, ctx(text="IBAN FR7630006000011234567890189"))
    assert decision.outcome == "deny"
    assert "malformed policy" in decision.reason


def test_a_null_section_is_malformed_not_an_absent_one() -> None:
    policy = {
        "mode": "auto",
        "auto_reply": {"enabled": True, "never_when": None, "allow_when": None},
        "rate_limit": None,
    }
    assert evaluate(policy, ctx()).outcome == "deny"
