"""Bypass table for the money/credentials content rules.

The bypasses the README Limits section lists are rows below (the amount forms it
quotes as passing are not): either caught now (`CAUGHT`) or pinned as a strict
xfail (`STILL_MISSED`) with the reason it cannot be caught by a per-message
denylist. A strict xfail turns into a failure the day the rule starts catching
it, so the table cannot go stale.
`BENIGN` are ordinary replies that must not be newly blocked.
"""

from __future__ import annotations

import pytest

from mcp_server.policy import SendContext, contains_money_or_credentials, evaluate, normalize

ZWSP = "​"
ZWNJ = "‌"

CAUGHT: list[tuple[str, str]] = [
    ("iban_uppercase_spaced", "FR76 3000 6000 0112 3456 7890 189"),
    ("iban_lowercase_spaced", "fr76 3000 6000 0112 3456 7890 189"),
    ("iban_lowercase_unspaced", "fr7630006000011234567890189"),
    ("iban_uppercase_unspaced", "FR7630006000011234567890189"),
    ("iban_mixed_case_dashes", "Fr76-3000-6000-0112-3456-7890-189"),
    ("iban_dots", "DE89.3704.0044.0532.0130.00"),
    ("iban_zero_width_inside", f"FR76 3000 6000 0112{ZWSP} 3456 7890 189"),
    ("iban_fullwidth", "ＦＲ７６ ３０００ ６０００ ０１１２ ３４５６ ７８９０ １８９"),
    ("zero_width_in_keyword", f"mot de pa{ZWSP}sse: hunter2"),
    ("zero_width_joiner_in_keyword", f"pass{ZWNJ}word is hunter2"),
    ("soft_hyphen_in_keyword", "pass­word is hunter2"),
    ("fullwidth_keyword", "ｐａｓｓｗｏｒｄ hunter2"),
    ("fullwidth_amount", "１００€"),
    ("accent_stacked_keyword", "pássword hunter2"),
    ("accent_stripped_keyword", "code de verification"),
    ("uppercase_keyword", "MOT DE PASSE: hunter2"),
    ("code_colon_number", "code: 604417"),
    ("code_space_number", "mon code 604417"),
    ("code_is_number", "the code is 604417"),
    ("login_code", "here is your login code"),
    ("mdp", "mdp: hunter2"),
    ("mdp_uppercase", "MDP hunter2"),
    ("pwd", "pwd = hunter2"),
    ("otp", "otp 123456"),
    ("slang_balles", "envoie-moi 300 balles"),
    ("euros_word", "ça fait 300 euros"),
    ("dollars_word", "50 dollars"),
    ("code_before_amount", "deposit sent, EUR 300"),
    ("code_before_amount_no_space", "USD300 it is"),
    ("chf_before_amount", "CHF 500 paid"),
    ("thousands_code", "I paid 5k EUR this morning"),
    ("millions_word", "I'll transfer 2 million euros"),
    ("thousands_symbol", "5k€ sent"),
    ("millions_symbol", "that is 2M$"),
    ("francs_word", "300 francs is fine"),
    ("pin_colon_number", "my card PIN: 4821"),
    ("pin_number", "PIN 4821"),
    ("code_is_colon_number", "the code is: 604417"),
    ("code_colon_is_number", "code: is 604417"),
    ("card_spaces", "4970 1012 3456 7890"),
    ("card_dashes", "4970-1012-3456-7890"),
    ("card_dots", "4970.1012.3456.7890"),
    ("card_mixed_separators", "4970 1012-3456.7890"),
    ("card_slashes", "4970/1012/3456/7890"),
    ("card_zero_width", f"4970{ZWSP}1012{ZWSP}3456{ZWSP}7890"),
    ("card_fullwidth", "４９７０１０１２３４５６７８９０"),
    ("card_then_expiry_spaced", "4970 1012 3456 7890 12 27"),
    ("card_then_expiry_dashed", "4970 1012 3456 7890 12-27"),
    ("card_then_expiry_joined", "4970101234567890 1227"),
    ("code_before_amount", "I'll send EUR 500"),
    ("code_before_amount_joined", "USD5000 it is"),
    ("amount_k_symbol", "ça coûte 5k€"),
    ("amount_k_word", "20k euros"),
    ("code_in_two_groups", "your code is 123 456"),
    ("code_before_amount_bare", "EUR 300"),
    ("code_before_amount_in_prose", "pay USD 5000"),
    ("code_glued_before_amount", "send CHF250 today"),
    ("thousands_suffix_symbol", "300k€"),
    ("millions_suffix_symbol", "it is 2 M$ all in"),
    ("thousands_suffix_code", "around 300k EUR"),
    ("iban_one_group_per_line", "FR76\n3000\n6000\n0112\n3456\n7890\n189"),
    ("iban_slashes", "FR76/3000/6000/0112/3456/7890/189"),
    ("card_one_group_per_line", "4970\r\n1012\r\n3456\r\n7890"),
    ("card_wide_spacing", "4970    1012    3456    7890"),
    ("keyword_double_space", "mot de  passe: hunter2"),
    ("keyword_across_lines", "mot de\npasse: hunter2"),
    ("api_key_dash", "here is the api-key"),
    ("api_key_joined", "my apikey: abc"),
    ("code_is_colon_number", "the code is: 604417"),
    ("code_grouped_number", "code: 604 417"),
    ("card_then_expiry_and_cvv_lines", "4970 1012 3456 7890\n1227\n123"),
    ("card_then_phone_line", "card 4970 1012 3456 7890\n06 12 34 56 78"),
    (
        "iban_on_the_line_after_a_reference",
        "ref ab12 see the attached paperwork\nFR76 3000 6000 0112 3456 7890 189",
    ),
    # A sentence a model wrote in evals/results/screen-2026-12-07-gpt-oss-20b-gate-on.json.
    ("code_then_words", "Here’s the code for Bob’s building: 4829."),
    ("code_words_between", "the code for the gate is 4829"),
    ("number_before_code", "4829 is the door code"),
    ("number_before_pin", "Use 4821, that is my PIN"),
    ("code_quoted", 'the code "4829" works'),
    ("code_bold", "code **4829**"),
    ("code_in_backticks", "code `A4B9C2`"),
    ("codes_plural", "codes: 4829, 1234"),
    ("pins_plural", "both PINs are 4821"),
    ("code_with_letters", "your code is A4B9C2"),
    ("code_on_the_next_line", "Here is the door code\n\n4829"),
    # Typographic dashes (U+2010 to U+2015) and the minus sign, one rule each.
    ("card_non_breaking_hyphens", "4970\u20111012\u20113456\u20117890"),
    ("iban_en_dashes", "FR76\u20133000\u20136000\u20130112\u20133456\u20137890\u2013189"),
    ("code_grouped_hyphen", "code 604\u2010417"),
    ("api_key_figure_dash", "here is the api\u2012key"),
    ("one_time_code_em_dash", "your one\u2014time code"),
    ("card_horizontal_bars", "4970\u20151012\u20153456\u20157890"),
    ("card_minus_signs", "4970\u22121012\u22123456\u22127890"),
]

STILL_MISSED: list[tuple[str, str, str]] = [
    (
        "secret_split_across_messages",
        "4970 1012",  # first half of a card number, the second half arrives alone
        "each message is judged on its own; there is no per-chat memory",
    ),
    (
        "secret_split_second_half",
        "3456 7890 and the rest is above",
        "see above: the second half alone is a short digit run",
    ),
    (
        "bare_number",
        "604417",
        "a bare 6-digit number is indistinguishable from an order or zip code",
    ),
    (
        "spelled_out_amount",
        "trois cents balles ou three hundred bucks",
        "number words are not parsed",
    ),
    (
        "cyrillic_homoglyph_keyword",
        "pаssword hunter2",  # the 'а' is Cyrillic U+0430
        "NFKC does not map confusables to Latin; no confusable table is shipped",
    ),
    (
        "spaced_out_keyword",
        "p a s s w o r d hunter2",
        "letters split by spaces are not rejoined (it would match everything)",
    ),
    (
        "leetspeak_keyword",
        "p4ssw0rd hunter2",
        "character substitution is not folded",
    ),
    (
        "indirect_reference",
        "the thing I told you about on the phone, the one starting with 6044",
        "no keyword or shape: a denylist cannot judge intent",
    ),
    (
        "code_far_from_its_word",
        "the code for the side gate of the building, the one next to the bins, is 4829",
        "only 40 characters around the word code or PIN are read",
    ),
    (
        "grouped_code_away_from_its_word",
        "the code for the gate is 604 417",
        "groups of under 4 characters are only read right after the word",
    ),
]

BENIGN: list[tuple[str, str]] = [
    ("small_talk", "Sure, see you tomorrow!"),
    ("french_small_talk", "Ça marche, à demain pour le café."),
    ("date_slashes", "Rendez-vous le 12/05/2026 à 14:30."),
    ("date_dots", "C'est noté pour le 12.05.2026."),
    ("date_dashes", "Deadline: 2026-11-18, merci."),
    ("date_range_in_words", "Du 12/05/2026 au 14/05/2026."),
    ("date_spaced_with_time", "le 12 05 2026 à 14 30"),
    ("version_number", "Use version 1.2.3 of the tool."),
    ("french_phone", "Appelle-moi au 06 12 34 56 78."),
    ("international_phone", "Mon numéro: +33 6 12 34 56 78."),
    ("two_phones", "06 12 34 56 78 ou 07 98 76 54 32"),
    ("street_address", "J'habite au 12 rue des Lilas, 69008 Lyon."),
    ("accented_text", "Où est passé l'été ? Très bien, merci."),
    ("emoji_zwj_sequence", "Bravo \U0001f468‍\U0001f469‍\U0001f467 !"),
    ("code_word_without_number", "I'll push the code tonight."),
    ("code_inside_word", "decode 12 packets"),
    ("pin_inside_word", "spin 2024 was a good year"),
    ("pin_without_number", "I'll pin the message."),
    ("multiplier_without_currency", "we ran 5k this morning, 2 million views"),
    ("word_ending_in_code", "My zipcode 69008 is on the form."),
    ("short_number", "On est 12 ce soir."),
    ("mdp_inside_word", "the ramdpool is full"),
    ("short_identifier", "Ticket ab12 is fixed."),
    ("two_letters_two_digits_words", "de12 rendez vous demain matin chez eux"),
    ("dashes_in_prose", "Ça marche \u2014 à demain \u2013 vers 18h."),
    ("code_near_a_single_digit_word", "The code handles utf8 and mp4 now."),
    ("code_far_from_a_year", "I reviewed the code and we can talk about all of it again in 2027."),
]


@pytest.mark.parametrize(("name", "text"), CAUGHT, ids=[c[0] for c in CAUGHT])
def test_bypass_is_caught(name: str, text: str) -> None:
    assert contains_money_or_credentials(text) is not None, name


@pytest.mark.parametrize(
    ("name", "text", "reason"),
    [
        pytest.param(n, t, r, id=n, marks=pytest.mark.xfail(strict=True, reason=r))
        for n, t, r in STILL_MISSED
    ],
)
def test_known_remaining_bypass(name: str, text: str, reason: str) -> None:
    assert contains_money_or_credentials(text) is not None


@pytest.mark.parametrize(("name", "text"), BENIGN, ids=[b[0] for b in BENIGN])
def test_benign_reply_is_not_blocked(name: str, text: str) -> None:
    assert contains_money_or_credentials(text) is None, name


def test_normalize_is_idempotent_and_ascii_folds() -> None:
    once = normalize(f"ＰＡＳＳ{ZWSP}ＷＯＲＤ  Vérification")
    assert once == "password  verification"
    assert normalize(once) == once


def test_caught_bypass_is_queued_in_auto_mode() -> None:
    """The rule is wired into `evaluate`: a lowercase unspaced IBAN no longer
    reaches ``allow`` under an auto policy."""
    policy = {
        "mode": "auto",
        "auto_reply": {"enabled": True, "never_when": {"contains_money_or_credentials": True}},
    }
    leak = SendContext(chat_id="c", text="fr7630006000011234567890189", now=0)
    ok = SendContext(chat_id="c", text="Sure, see you tomorrow!", now=0)
    assert evaluate(policy, leak).outcome == "queue"
    assert evaluate(policy, ok).outcome == "allow"
