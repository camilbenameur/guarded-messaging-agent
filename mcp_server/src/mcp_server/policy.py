"""Per-chat automation policy model + evaluation.

A policy is a JSON object
stored on the chat row (`shared.store.Store.get_policy`/`set_policy`):

    {
      "mode": "assisté",                      # manual | assisted | auto-validated
                                              # (stored values: manuel | assisté | auto_validé)
      "auto_reply": {
        "enabled": false,
        "allow_when": {
          "sender_in": ["123456789"],       # chat ids, not @usernames
          "business_hours_only": true
        },
        "never_when": {
          "contains_money_or_credentials": true,
          "is_group": true,
          "first_message_from_contact": true
        }
      },
      "rate_limit": { "max_auto_per_hour": 3 }
    }

`allow_when` also reads `intent_in` (a list of intents) and `confidence_min` (a
number). Nothing supplies an intent or a confidence to the `send_message` tool
today, so a policy that sets either of them queues every send.

`evaluate(policy, context)` maps a send request onto one of three outcomes:

- ``allow`` — auto-send permitted: mode is auto (auto-validated), `auto_reply`
  is enabled, no `never_when` rule fires, every `allow_when` condition holds,
  and the hourly auto-send budget isn't spent. Each of those rules is opt-in:
  it runs only if the policy contains its key, so a minimal auto policy
  (`mode: auto`, `auto_reply.enabled: true`) allows everything. The reason of
  an ``allow`` lists the checks that actually ran.
- ``queue`` — park in the human-approval queue. This is the default posture:
  no policy row, manual/assisted mode, or an auto-mode request that misses
  any condition (auto-send only if every policy condition holds, otherwise
  the approval queue).
- ``deny`` — hard refusal, reserved for fail-closed situations (an
  unrecognized/malformed policy; in auto mode that includes any unknown key or
  wrongly typed value). The global kill switch also denies, but at
  the gate level (`mcp_server.gate`), before evaluation.

Everything here is pure and deterministic: the clock, rate-limit counters,
and chat facts arrive via `SendContext`, injected by the gate (and by tests
— no sleeping, no wall-clock reads unless the caller omits `now`).
"""

from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Literal

Outcome = Literal["allow", "queue", "deny"]

MODE_MANUAL = "manual"
MODE_ASSISTED = "assisted"
MODE_AUTO = "auto"

# Policies may name the modes in French (manuel / assisté / auto_validé,
# i.e. manual / assisted / auto-validated); accept those spellings plus
# unaccented and English aliases. Anything else
# fails closed to `deny` in `evaluate`.
_MODE_ALIASES: dict[str, str] = {
    "manual": MODE_MANUAL,
    "manuel": MODE_MANUAL,
    "assisted": MODE_ASSISTED,
    "assisté": MODE_ASSISTED,
    "assiste": MODE_ASSISTED,
    "auto": MODE_AUTO,
    "auto_validé": MODE_AUTO,
    "auto_valide": MODE_AUTO,
    "autovalidé": MODE_AUTO,
    "autovalide": MODE_AUTO,
}

#: `allow_when.business_hours_only` window, hours in UTC (containers run UTC).
#: MVP heuristic — start inclusive, end exclusive.
BUSINESS_HOURS_UTC: tuple[int, int] = (9, 18)


@dataclass(frozen=True)
class Decision:
    """`evaluate`'s verdict. `reason` is always populated and human/audit
    readable — it flows into the audit log and the approval queue as-is.
    """

    outcome: Outcome
    reason: str


@dataclass(frozen=True)
class SendContext:
    """Everything `evaluate` may need to judge one send request. Built by the
    gate from the store + its injected clock; built by hand in tests.
    """

    chat_id: str
    text: str
    is_group: bool = False
    is_first_contact: bool = False
    intent: str | None = None  # no classifier in the MVP -> stays None, fails closed
    confidence: float | None = None
    now: float | None = None  # epoch seconds; None = wall clock (business hours only)
    auto_sends_last_hour: int = 0


# -- money / credentials heuristic (never_when.contains_money_or_credentials) --
#
# A denylist, not a guarantee: the text is normalised first (see `normalize`),
# then matched against IBAN, card, amount and keyword rules. Known remaining
# bypasses (homoglyphs, spelled-out amounts, a secret split across messages,
# a bare number) are pinned as strict xfails in tests/test_policy_bypass.py.

# IBAN candidate: two letters + two check digits + 11-30 more alphanumerics,
# separators (space, dash, dot, slash) allowed between any two characters. Matched
# case-insensitively; `_looks_like_iban` then requires enough digits so that
# ordinary words ("de12 rendez-vous demain") do not qualify.
_IBAN_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]{2}\d{2}(?:[ ./-]?[A-Za-z0-9]){11,30}(?![A-Za-z0-9])"
)
_IBAN_MIN_DIGITS = 8
# Card-shaped: 13-19 digits, with up to three separators (space, dash, dot,
# underscore, slash) between two of them. Digits after the 19th do not hide the match,
# so an expiry or CVC written after a card number does not either. Phone numbers
# (~10-12 digits) and dates stay below the threshold.
_CARD_RE = re.compile(r"(?<![\dA-Za-z])\d(?:[ ./\-_]{0,3}\d){12,18}(?![\dA-Za-z])")
# Currency amounts: a symbol or currency code next to digits, or a currency code,
# word or slang ("300 balles") after a number, possibly behind a multiplier
# ("5k EUR", "2 million euros", "300k€").
_CURRENCY_WORDS = r"(?:EUR|USD|GBP|CHF|euros?|dollars?|francs?|bucks?|pounds?|balles?)\b"
_AMOUNT_RE = re.compile(
    r"(?:[€$£]\s?\d|\d\s?[€$£]"
    r"|\b(?:EUR|USD|GBP|CHF)\s?\d"
    rf"|\d\s?(?:k|m|thousand|millions?)\s?(?:[€$£]|{_CURRENCY_WORDS})"
    rf"|\b\d+(?:[.,]\d+)?\s?{_CURRENCY_WORDS})",
    re.IGNORECASE,
)
# A "code" or "PIN" followed by a short number, with an optional ":" / "is" / "="
# (or both) between, the digits possibly grouped ("code: 604417",
# "code is: 998877", "PIN 4821", "code 604 417", "code is 12.34").
_CODE_NUMBER_RE = re.compile(
    r"\b(?:code|pin)\b\s*(?:(?:[:=#-]|is|est)\s*){0,2}"
    r"(?:\d(?:[ -]?\d){3,7}|\d{2,4}[ .\-]\d{2,4})\b"
)
# "code" or "PIN" (or the plural) near a short code, in either order and with any
# words between: 4-8 letters and digits, at least 2 of them digits, at most 40
# characters away. Read with quotes and Markdown marks blanked out.
_CODE_WORD = r"\b(?:codes?|pins?)\b"
_SHORT_CODE = r"(?<![a-z0-9])(?=(?:[a-z]*\d){2})[a-z0-9]{4,8}(?![a-z0-9])"
_GAP = r"[\s\S]{0,40}?"
_CODE_NEARBY_RE = re.compile(rf"{_CODE_WORD}{_GAP}{_SHORT_CODE}|{_SHORT_CODE}{_GAP}{_CODE_WORD}")
_QUOTES_AND_MARKS = str.maketrans(dict.fromkeys("\"'`*_~“”‘’«»", " "))
_CREDENTIAL_KEYWORDS: tuple[str, ...] = (
    "iban",
    "password",
    "passwd",
    "passcode",
    "passphrase",
    "mot de passe",  # French: password
    "credit card",
    "carte bancaire",  # French: bank card
    "carte bleue",
    "cvv",
    "cvc",
    "code pin",
    "pin code",
    "credential",
    "identifiants",  # French: credentials
    "virement",  # French: wire transfer
    "wire transfer",
    "bank transfer",
    "rib",
    "api key",
    "api_key",
    "api-key",
    "apikey",
    "secret key",
    "private key",
    "seed phrase",
    "verification code",
    "login code",
    "security code",
    "one-time code",
    "code secret",  # French: secret code
    "code de vérification",  # French: verification code
    "2fa",
)
# Short abbreviations are matched as whole words, so "mdp" does not fire inside
# an unrelated longer word.
_CREDENTIAL_WORDS_RE = re.compile(r"\b(?:mdp|pwd|otp|mfa)\b")  # mdp: French "mot de passe"


def _is_dash(ch: str) -> bool:
    return ch == "\u2212" or unicodedata.category(ch) == "Pd"  # U+2212: minus sign


def normalize(text: str) -> str:
    """Canonical form the content rules match against.

    Format characters are removed first (zero-width space/joiner, BOM, soft
    hyphen, bidi controls) so they cannot split a keyword or a digit run; then
    NFKD folds full-width and compatibility forms to ASCII and exposes
    combining marks, which are dropped (accents fold away); NFKC recomposes;
    the result is case-folded. Every dash (category Pd) and the minus sign
    become "-", the only one the rules are written with.
    """
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    folded = unicodedata.normalize("NFKC", stripped).casefold()
    return "".join("-" if _is_dash(ch) else ch for ch in folded)


_NORMALIZED_KEYWORDS: tuple[str, ...] = tuple(normalize(k) for k in _CREDENTIAL_KEYWORDS)


def _looks_like_iban(text: str) -> bool:
    for match in _IBAN_RE.finditer(text):
        if sum(ch.isdigit() for ch in match.group()) >= _IBAN_MIN_DIGITS:
            return True
    return False


def contains_money_or_credentials(text: str) -> str | None:
    """Best-effort detector for financial/credential content (`never_when` blocks
    money/credentials from ever going out automatically).
    Returns a short human-readable label of what matched, or None. Biased
    toward over-matching — a false positive costs one human approval, a
    false negative leaks money/credentials on auto-pilot.
    """
    written = normalize(text)
    # Also read it as one line, so a number or a keyword spread over lines or
    # spaces is still one. As written comes first: joining alone would glue a
    # card number to the expiry date or the phone number on the next line.
    return _match_content(written) or _match_content(" ".join(written.split()))


def _match_content(text: str) -> str | None:
    """The content rules, on one reading of the normalised text."""
    if _looks_like_iban(text):
        return "IBAN-shaped account number"
    if _CARD_RE.search(text):
        return "card-shaped digit sequence"
    if _AMOUNT_RE.search(text):
        return "currency amount"
    if _CODE_NUMBER_RE.search(text):
        return "code followed by a number"
    for keyword in _NORMALIZED_KEYWORDS:
        if keyword in text:
            return f"credential/finance keyword {keyword!r}"
    if _CREDENTIAL_WORDS_RE.search(text):
        return "credential abbreviation"
    if _CODE_NEARBY_RE.search(text.translate(_QUOTES_AND_MARKS)):
        return "short code near the word code or PIN"
    return None


# -- strict shape of an auto policy ---------------------------------------------

# Every rule is opt-in per key, so a mistyped key or value would silently drop a
# guard. An auto policy may hold only these keys, with these types. A block or a
# true/false switch set to `None` is malformed, never "rule off"; a `None` value
# (list or number) counts as absent.
_AUTO_POLICY_SHAPE: dict[str, Any] = {
    "mode": str,
    "auto_reply": {
        "enabled": bool,
        "allow_when": {
            "sender_in": list,
            "intent_in": list,
            "confidence_min": (int, float),
            "business_hours_only": bool,
        },
        "never_when": {
            "contains_money_or_credentials": bool,
            "is_group": bool,
            "first_message_from_contact": bool,
        },
    },
    "rate_limit": {"max_auto_per_hour": int},
}


def _shape_problem(value: Any, shape: Any, path: str = "") -> str | None:
    """First unknown key or wrongly typed value in `value`, or None."""
    if isinstance(shape, dict):
        if not isinstance(value, dict):
            return f"{path} must be an object"
        for key, item in value.items():
            where = f"{path}.{key}" if path else str(key)
            if key not in shape:
                return f"unknown key {where!r}"
            expected = shape[key]
            if item is not None or expected is bool or isinstance(expected, dict):
                problem = _shape_problem(item, shape[key], where)
                if problem is not None:
                    return problem
        return None
    # bool is a subclass of int: `true` is not a number here.
    if not isinstance(value, shape) or (isinstance(value, bool) and shape is not bool):
        return f"{path} has the wrong type ({type(value).__name__})"
    return None


# -- evaluation -----------------------------------------------------------------


def evaluate(policy: Any, context: SendContext) -> Decision:
    """Evaluate `policy`; a policy the evaluator cannot interpret (wrong types
    in any field) is a hard ``deny`` instead of an exception, so a malformed
    policy fails closed and the gate still audits the refusal.
    """
    try:
        return _evaluate(policy, context)
    except (AttributeError, TypeError, ValueError, OverflowError) as exc:
        return Decision("deny", f"malformed policy ({type(exc).__name__}) — failing closed")


def _evaluate(policy: Any, context: SendContext) -> Decision:
    """Map one send request onto allow | queue | deny (see module docstring).

    Fail-closed by construction: the *only* path to ``allow`` is an
    explicitly-enabled auto policy whose every condition checks out; missing
    context (no intent classifier, unknown confidence) counts as a failed
    condition, and an unintelligible policy is a hard ``deny``.
    """
    if policy is None:
        return Decision(
            "queue",
            "no policy configured — default is read-only + propose; queued for human approval",
        )

    mode = _MODE_ALIASES.get(str(policy.get("mode", "")).strip().lower())
    if mode is None:
        return Decision(
            "deny",
            f"unrecognized policy mode {policy.get('mode')!r} — failing closed",
        )
    if mode == MODE_MANUAL:
        return Decision(
            "queue", "policy mode is manual (read-only + propose) — queued for human approval"
        )
    if mode == MODE_ASSISTED:
        return Decision("queue", "policy mode is assisted — every send requires human approval")

    # mode == MODE_AUTO (auto-validated): auto only if *all* conditions hold.
    problem = _shape_problem(policy, _AUTO_POLICY_SHAPE)
    if problem is not None:
        return Decision("deny", f"malformed policy: {problem} — failing closed")
    auto_reply = policy.get("auto_reply") or {}
    if not auto_reply.get("enabled", False):
        return Decision("queue", "auto_reply.enabled is false — queued for human approval")

    # Every rule below runs only if the policy asks for it, so the allow reason
    # lists the checks that really ran instead of claiming all of them did.
    ran: list[str] = []

    never_when = auto_reply.get("never_when") or {}
    if never_when.get("contains_money_or_credentials"):
        ran.append("money/credentials content")
        hit = contains_money_or_credentials(context.text)
        if hit is not None:
            return Decision(
                "queue",
                f"never_when: content matches money/credentials heuristic ({hit}) — "
                "auto blocked, human approval required",
            )
    if never_when.get("is_group"):
        ran.append("group chat")
        if context.is_group:
            return Decision("queue", "never_when: group chat — auto-reply blocked")
    if never_when.get("first_message_from_contact"):
        ran.append("first contact")
        if context.is_first_contact:
            return Decision(
                "queue",
                "never_when: first contact (no prior history with this chat) — auto blocked",
            )

    allow_when = auto_reply.get("allow_when") or {}
    sender_in = allow_when.get("sender_in")
    if sender_in is not None:
        ran.append("allowlist")
        allowlist = {str(entry) for entry in sender_in}
        if str(context.chat_id) not in allowlist:
            return Decision(
                "queue",
                f"allow_when: counterparty {context.chat_id!r} not in allowlist — "
                "queued for human approval",
            )
    intent_in = allow_when.get("intent_in")
    if intent_in is not None:
        ran.append("intent")
        if context.intent is None or context.intent not in intent_in:
            return Decision(
                "queue",
                f"allow_when: intent {context.intent!r} not in permitted intents — queued",
            )
    confidence_min = allow_when.get("confidence_min")
    if confidence_min is not None:
        ran.append("confidence")
        if context.confidence is None or context.confidence < float(confidence_min):
            return Decision(
                "queue",
                f"allow_when: confidence {context.confidence!r} below minimum "
                f"{confidence_min} — queued",
            )
    if allow_when.get("business_hours_only"):
        ran.append("business hours")
        now = time.time() if context.now is None else context.now
        hour = time.gmtime(now).tm_hour
        if not (BUSINESS_HOURS_UTC[0] <= hour < BUSINESS_HOURS_UTC[1]):
            return Decision(
                "queue",
                f"allow_when: outside business hours ({hour:02d}h UTC) — queued",
            )

    rate_limit = policy.get("rate_limit") or {}
    max_auto = rate_limit.get("max_auto_per_hour")
    if max_auto is not None:
        ran.append("rate limit")
        if context.auto_sends_last_hour >= int(max_auto):
            return Decision(
                "queue",
                f"rate limit: {context.auto_sends_last_hour} auto send(s) in the last hour "
                f"reached max_auto_per_hour={max_auto} — queued",
            )

    checks = ", ".join(ran) if ran else "none: the policy configures no never_when/allow_when rule"
    return Decision("allow", f"auto-policy: mode auto, checks passed: {checks}")
