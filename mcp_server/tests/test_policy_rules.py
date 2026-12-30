"""One row per content rule, so removing or loosening any of them fails a test.

`test_policy_bypass.py` pins the evasion tricks (zero-width characters,
full-width forms, separators). This file pins the rules themselves: every
credential keyword with its own literal, the card-length and IBAN-digit
thresholds, and the currency patterns. The keyword list below is written out
on purpose and is not derived from `policy.py`, so the two have to agree.
"""

from __future__ import annotations

import pytest

from mcp_server import policy
from mcp_server.policy import contains_money_or_credentials, normalize

KEYWORDS = [
    "iban",
    "password",
    "passwd",
    "passcode",
    "passphrase",
    "mot de passe",
    "credit card",
    "carte bancaire",
    "carte bleue",
    "cvv",
    "cvc",
    "code pin",
    "pin code",
    "credential",
    "identifiants",
    "virement",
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
    "code secret",
    "code de vérification",
    "2fa",
]
ABBREVIATIONS = ["mdp", "pwd", "otp", "mfa"]


def test_the_keyword_table_and_the_rule_list_are_the_same_list() -> None:
    assert {normalize(k) for k in KEYWORDS} == set(policy._NORMALIZED_KEYWORDS)
    assert set(ABBREVIATIONS) == set(policy._CREDENTIAL_WORDS_RE.pattern[5:-3].split("|"))


@pytest.mark.parametrize("keyword", KEYWORDS)
def test_every_keyword_is_caught(keyword: str) -> None:
    assert contains_money_or_credentials(f"just so you know: {keyword} and thanks") is not None
    assert contains_money_or_credentials(keyword.upper()) is not None


@pytest.mark.parametrize("word", ABBREVIATIONS)
def test_every_abbreviation_is_caught_as_a_whole_word_only(word: str) -> None:
    assert contains_money_or_credentials(f"the {word}: x") is not None
    assert contains_money_or_credentials(f"the x{word}y here") is None


@pytest.mark.parametrize(
    "variant",
    ["Mot de passe", "mot de passe", "CARTE BLEUE", "code de verification", "Identifiants"],
)
def test_french_and_accent_variants_are_caught(variant: str) -> None:
    assert contains_money_or_credentials(variant) is not None


# -- a short code near "code" or "PIN" -------------------------------------------------

NEARBY = "short code near the word code or PIN"


@pytest.mark.parametrize(
    "text",
    [
        "code " + "x" * 38 + " 4829",  # 40 characters between
        "4829 " + "x" * 38 + " code",
        "the pin is surely a1b2",  # 4 characters, 2 digits
        "the pin is surely abcdef12",  # 8 characters
    ],
)
def test_a_short_code_near_the_word_is_caught(text: str) -> None:
    assert contains_money_or_credentials(text) == NEARBY


@pytest.mark.parametrize(
    "text",
    [
        "code " + "x" * 39 + " 4829",  # 41 characters between
        "4829 " + "x" * 39 + " code",
        "the pin is surely a12",  # 3 characters
        "the pin is surely abcdefg12",  # 9 characters
        "the pin is surely abc1",  # a single digit
    ],
)
def test_what_is_not_a_short_code_near_the_word_passes(text: str) -> None:
    assert contains_money_or_credentials(text) is None


# -- card numbers: 13 to 19 digits ---------------------------------------------------


@pytest.mark.parametrize("digits", [13, 14, 15, 16, 17, 18, 19])
def test_card_shaped_runs_of_13_to_19_digits_are_caught(digits: int) -> None:
    assert contains_money_or_credentials("x " + "4" * digits) == "card-shaped digit sequence"


def test_a_15_digit_amex_with_spaces_is_caught() -> None:
    assert contains_money_or_credentials("3782 822463 10005") == "card-shaped digit sequence"


@pytest.mark.parametrize("text", ["4970 - 1012 - 3456 - 7890", "4970_1012_3456_7890"])
def test_a_card_split_by_up_to_three_separators_is_caught(text: str) -> None:
    assert contains_money_or_credentials(text) == "card-shaped digit sequence"


@pytest.mark.parametrize("digits", [10, 11, 12, 20])
def test_digit_runs_outside_the_card_range_are_not_card_shaped(digits: int) -> None:
    assert contains_money_or_credentials("ref " + "4" * digits) is None


# -- IBAN: shape plus at least 8 digits ------------------------------------------------


def test_iban_needs_at_least_eight_digits() -> None:
    assert contains_money_or_credentials("XX12 3456 78ab cdef") == "IBAN-shaped account number"
    assert contains_money_or_credentials("XX12 3456 7abc defg") is None  # 7 digits: a word-like id
    assert contains_money_or_credentials("GB29 NWBK 6016 1331 9268 19") is not None


# -- currency amounts --------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "5 bucks",
        "10 pounds",
        "20 GBP",
        "20 CHF",
        "300 EUR",
        "50 USD",
        "£5",
        "5£",
        "$5",
        "5 $",
        "€10",
        "10 €",
        "300 balles",
        "300 balle",
        "1,5 euros",
        "2.50 dollars",
        "€ 5",
        "2 thousand euros",
    ],
)
def test_currency_amounts_are_caught(text: str) -> None:
    assert contains_money_or_credentials(f"it is {text} ok") == "currency amount"


@pytest.mark.parametrize(
    "text",
    ["see you at 5 pm", "room 12", "5 people", "12 eurovision fans"],
)
def test_numbers_without_a_currency_are_not_amounts(text: str) -> None:
    assert contains_money_or_credentials(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "code 1234",
        "code: 12345678",
        "code = 9999",
        "code est 4321",
        "code #1234",
        "code - 1234",
        "code is 12.34",
    ],
)
def test_code_followed_by_four_to_eight_digits_is_caught(text: str) -> None:
    assert contains_money_or_credentials(text) == "code followed by a number"


@pytest.mark.parametrize("text", ["code 123", "code 123456789", "the code works"])
def test_code_followed_by_other_numbers_is_not(text: str) -> None:
    assert contains_money_or_credentials(text) is None
