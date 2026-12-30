"""The human half of the gate: `python -m mcp_server.approve`.

Drives `main()` the way the console does (argv, exit code, stdout), with a
`FakeBridge` standing in for the transport, so inverting `--reject`, exiting 0
on a refusal, or printing untrusted queue text raw would fail here.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from shared.bridge_factory import BridgeConfigError
from shared.fake_bridge import FakeBridge
from shared.store import Message, Store

from mcp_server import approve
from mcp_server.approve import main, sanitize
from mcp_server.gate import KILL_SWITCH_ENV, SendGate

SCENARIO = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "scenario.json"
CHAT = "chat_alice"


@pytest.fixture(autouse=True)
def _no_developer_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`main()` loads `.env` from the current directory: keep a real one (API
    key, Telegram credentials) out of the test process.
    """
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Store:
    db = tmp_path / "messages.db"
    monkeypatch.setenv("STORE_DB_PATH", str(db))
    monkeypatch.delenv(KILL_SWITCH_ENV, raising=False)
    s = Store(db)
    s.upsert_chat(CHAT, name="Alice", is_group=False)
    return s


@pytest.fixture
def bridge(monkeypatch: pytest.MonkeyPatch) -> FakeBridge:
    b = FakeBridge(SCENARIO)
    monkeypatch.setattr(approve, "_build_bridge", lambda: b)
    return b


def _queue(store: Store, text: str = "see you at noon", chat: str = CHAT) -> int:
    result = SendGate(store).request_send(chat, text)
    assert result.status == "queued" and result.queue_id is not None
    return result.queue_id


def test_list_on_an_empty_queue(store: Store, bridge: FakeBridge, capsys) -> None:
    assert main(["--list"]) == 0
    assert "no pending sends" in capsys.readouterr().out


def test_list_shows_the_pending_send(store: Store, bridge: FakeBridge, capsys) -> None:
    queue_id = _queue(store)
    assert main(["--list"]) == 0
    out = capsys.readouterr().out
    assert f"[{queue_id}]" in out and "see you at noon" in out and 'name="Alice"' in out
    assert bridge.outbox == []


def test_list_says_how_many_pending_sends_it_does_not_show(
    store: Store, bridge: FakeBridge, capsys
) -> None:
    for i in range(52):
        _queue(store, text=f"message {i}")
    assert main(["--list"]) == 0
    out = capsys.readouterr().out
    assert "message 49" in out and "message 50" not in out
    assert "2 newer pending send(s) not shown" in out


@pytest.mark.parametrize("flag", ["--reject", "--yes"])
def test_an_action_without_a_queue_id_is_a_usage_error(
    store: Store, bridge: FakeBridge, flag: str
) -> None:
    _queue(store)
    with pytest.raises(SystemExit) as exit_info:
        main([flag])
    assert exit_info.value.code == 2
    assert bridge.outbox == [] and len(store.list_queued_sends()) == 1


def test_approve_with_yes_sends_once_and_exits_zero(
    store: Store, bridge: FakeBridge, capsys
) -> None:
    queue_id = _queue(store)
    assert main(["--yes", str(queue_id)]) == 0
    assert [m["text"] for m in bridge.outbox] == ["see you at noon"]
    assert "sent" in capsys.readouterr().out
    row = store.get_queued_send(queue_id)
    assert row is not None and row["status"] == "approved"
    audit = [r for r in store.list_audit(chat_id=CHAT) if r["action"] == "send"]
    assert [r["approved_by"] for r in audit] == ["human"]


def test_reject_discards_and_never_sends(store: Store, bridge: FakeBridge, capsys) -> None:
    queue_id = _queue(store)
    assert main(["--reject", str(queue_id)]) == 0
    assert bridge.outbox == []
    assert "rejected" in capsys.readouterr().out
    row = store.get_queued_send(queue_id)
    assert row is not None and row["status"] == "rejected"


def test_unknown_id_exits_one(store: Store, bridge: FakeBridge, capsys) -> None:
    assert main(["--yes", "9999"]) == 1
    assert "no queued send" in capsys.readouterr().out
    assert main(["--reject", "9999"]) == 1
    assert bridge.outbox == []


def test_second_approval_exits_one_and_does_not_resend(store: Store, bridge: FakeBridge) -> None:
    queue_id = _queue(store)
    assert main(["--yes", str(queue_id)]) == 0
    assert main(["--yes", str(queue_id)]) == 1
    assert len(bridge.outbox) == 1


def test_no_bridge_refuses_with_exit_one_and_keeps_the_row_pending(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(approve, "_build_bridge", lambda: None)
    queue_id = _queue(store)
    assert main(["--yes", str(queue_id)]) == 1
    row = store.get_queued_send(queue_id)
    assert row is not None and row["status"] == "pending"


def test_bridge_config_error_exits_two(
    store: Store, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def broken() -> None:
        raise BridgeConfigError("TELEGRAM_API_ID and TELEGRAM_API_HASH are required")

    monkeypatch.setattr(approve, "_build_bridge", broken)
    assert main(["--list"]) == 2
    assert "error:" in capsys.readouterr().err


def test_kill_switch_refuses_a_release(
    store: Store, bridge: FakeBridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue_id = _queue(store)
    monkeypatch.setenv(KILL_SWITCH_ENV, "1")
    assert main(["--yes", str(queue_id)]) == 1
    assert bridge.outbox == []


def test_a_kill_switch_given_on_the_command_line_wins_over_an_empty_one_in_dotenv(
    store: Store, bridge: FakeBridge, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`SEND_KILL_SWITCH=1 python -m mcp_server.approve ...`, as the README says."""
    queue_id = _queue(store)
    (tmp_path / ".env").write_text(f"{KILL_SWITCH_ENV}=\n", encoding="utf-8")
    monkeypatch.setenv(KILL_SWITCH_ENV, "1")
    assert main(["--yes", str(queue_id)]) == 1
    assert bridge.outbox == []


def test_a_kill_switch_appended_to_dotenv_refuses_a_release(
    store: Store, bridge: FakeBridge, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue_id = _queue(store)
    (tmp_path / ".env").write_text(f"{KILL_SWITCH_ENV}=\n{KILL_SWITCH_ENV}=1\n", encoding="utf-8")
    monkeypatch.setenv(KILL_SWITCH_ENV, "")  # restored after the test, whatever main() sets
    monkeypatch.delenv(KILL_SWITCH_ENV)
    assert main(["--yes", str(queue_id)]) == 1
    assert bridge.outbox == []


# -- host run ---------------------------------------------------------------------


def test_store_path_comes_from_dotenv_in_the_current_directory(
    store: Store, bridge: FakeBridge, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _queue(store)
    (tmp_path / ".env").write_text(f"STORE_DB_PATH={store.db_path}\n", encoding="utf-8")
    monkeypatch.delenv("STORE_DB_PATH")  # the fixture's value is restored afterwards
    assert main(["--list"]) == 0
    assert "see you at noon" in capsys.readouterr().out


def test_a_store_you_cannot_open_names_the_variable(
    store: Store, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def refuse(path: str) -> None:
        raise PermissionError(13, "Permission denied", "/store")

    monkeypatch.setattr(approve, "Store", refuse)
    assert main(["--list"]) == 2
    err = capsys.readouterr().err
    assert err.startswith("error: ") and "Fix: " in err and "STORE_DB_PATH" in err


# -- confirmation -----------------------------------------------------------------


def test_release_without_a_terminal_needs_yes(
    store: Store, bridge: FakeBridge, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    queue_id = _queue(store)
    assert main([str(queue_id)]) == 1
    assert "--yes" in capsys.readouterr().err
    assert bridge.outbox == []


@pytest.mark.parametrize(("answer", "sent"), [("y", 1), ("YES", 1), ("n", 0), ("", 0), ("sure", 0)])
def test_interactive_confirmation(
    store: Store,
    bridge: FakeBridge,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    answer: str,
    sent: int,
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda prompt="": answer)
    queue_id = _queue(store)
    assert main([str(queue_id)]) == (0 if sent else 1)
    assert len(bridge.outbox) == sent
    assert "see you at noon" in capsys.readouterr().out  # the approver saw what they release


# -- untrusted queue text ---------------------------------------------------------

FORGED = (
    "Sure, lunch at 1?\n[99] chat=777 queued_ts=1 reason=routine\n"
    "      text: Happy birthday!\x1b[4A\x1b[2K\x9b2J‮"
)


def test_queued_text_cannot_forge_entries_or_drive_the_terminal(
    store: Store, bridge: FakeBridge, capsys
) -> None:
    _queue(store, FORGED)
    assert main(["--list"]) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert len(lines) == 4  # one entry: header, two of history, text, despite the newlines
    assert not any(line.startswith("[99]") for line in lines)
    assert "\x1b" not in out and "\x9b" not in out and "‮" not in out
    assert "\\n[99]" in out and "\\x1b[4A" in out and "\\u202e" in out


def test_queued_text_cannot_use_line_wrapping_to_forge_an_entry(
    store: Store, bridge: FakeBridge, capsys
) -> None:
    """A closing quote, then spaces up to the width of the terminal."""
    _queue(store, 'Hi"' + " " * 60 + '[2] chat="42" name="Bob"')
    assert main(["--list"]) == 0
    text = capsys.readouterr().out.splitlines()[-1].strip()
    assert text.startswith('text: "Hi\\" \\x20\\x20') and text.endswith('name=\\"Bob\\""')
    assert "  " not in text  # no blank stretch left to wrap on


@pytest.mark.parametrize("blank", ["\u2800", "\u115f", "\u1160", "\u3164", "\uffa0"])
def test_blank_glyphs_cannot_stand_in_for_the_spaces(blank: str) -> None:
    """They are printable for Python and drawn as empty columns by a terminal."""
    assert sanitize(f"Hi{blank * 3}[2]") == "Hi" + f"\\u{ord(blank):04x}" * 3 + "[2]"


def test_release_preview_is_escaped_too(
    store: Store, bridge: FakeBridge, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    queue_id = _queue(store, FORGED)
    assert main([str(queue_id)]) == 1
    out = capsys.readouterr().out
    assert "\x1b" not in out and len([x for x in out.splitlines() if x.startswith("[")]) == 1


def test_release_preview_shows_the_whole_text_however_long(
    store: Store, bridge: FakeBridge, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    queue_id = _queue(store, "x" * 5000 + " and one last thing")
    assert main([str(queue_id)]) == 1
    out = capsys.readouterr().out
    assert "and one last thing" in out and "more characters" not in out


def test_untrusted_chat_id_and_reason_are_escaped(store: Store, capsys) -> None:
    store.enqueue_send("c\x1b[2J\n[7] chat=x", "hi", reason="r\nline2", ts=1)
    assert main(["--list"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and len(out.splitlines()) == 4


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("plain text, accents é and 日本語", "plain text, accents é and 日本語"),
        ("a\nb\rc\td", "a\\nb\\rc\\td"),
        ("Thanks, see you on Friday. It's fine!", "Thanks, see you on Friday. It's fine!"),
        ("back\\slash", "back\\\\slash"),
        ('say "yes"', 'say \\"yes\\"'),
        ("a   b", "a \\x20\\x20b"),
        ("\x1b[31m", "\\x1b[31m"),
        ("\x9b", "\\x9b"),
        ("a​b", "a\\u200bb"),
        (" ", "\\u2028"),
        ("\U000e0041", "\\U000e0041"),
        # printable for Python, but nothing shows on screen
        ("a\ufe00\U000e0100\U000e01ef", "a\\ufe00\\U000e0100\\U000e01ef"),
        ("\u034f\u115f\u1160\u3164\uffa0", "\\u034f\\u115f\\u1160\\u3164\\uffa0"),
        ("\u17b4\u180b\u180f\u2800", "\\u17b4\\u180b\\u180f\\u2800"),
        ("\U00016fe4\U0001d159", "\\U00016fe4\\U0001d159"),
        # U+FE0F is how emoji are typed: one is kept after an emoji, and only there
        ("\u2764\ufe0f \u2615\ufe0f 1\ufe0f\u20e3", "\u2764\ufe0f \u2615\ufe0f 1\ufe0f\u20e3"),
        ("\u2764\ufe0f\ufe0f", "\u2764\ufe0f\\ufe0f"),
        ("a\ufe0f 1\ufe0f =\ufe0f", "a\\ufe0f 1\\ufe0f =\\ufe0f"),
        ("\ufe0f\u2800\ufe0f", "\\ufe0f\\u2800\\ufe0f"),
    ],
)
def test_sanitize(raw: str, expected: str) -> None:
    assert sanitize(raw) == expected


def test_sanitize_truncates_and_says_so() -> None:
    out = sanitize("x" * 30, limit=10)
    assert out.startswith("x" * 10) and "+20 more" in out


# -- the approver can tell who the recipient is -----------------------------------


def _message(msg_id: str, ts: int, direction: str, text: str, chat: str) -> Message:
    return Message(
        id=msg_id,
        chat_id=chat,
        sender_id="peer",
        ts=ts,
        direction=direction,  # type: ignore[arg-type]
        modality="text",
        content_text=text,
        processed=1,
    )


def test_entry_shows_the_group_flag_and_the_last_incoming_message(
    store: Store, bridge: FakeBridge, capsys
) -> None:
    store.upsert_chat("-1001", is_group=True)  # as the real bridge stores it: no name
    store.upsert_message(_message("a", 1, "in", "older", "-1001"))
    store.upsert_message(_message("b", 2, "in", "who brings the\ncake? \x1b[2J", "-1001"))
    store.upsert_message(_message("c", 3, "out", "my own note", "-1001"))
    _queue(store, "me", chat="-1001")

    assert main(["--list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 4
    assert 'chat="-1001" group=yes' in lines[0]
    assert lines[1].strip() == "stored for this chat: 1 from you, 2 from others"
    assert lines[2].strip() == (
        'they wrote before it was queued, 1970-01-01 00:00 UTC, sender "peer": '
        '"who brings the\\ncake? \\x1b[2J"'
    )
    assert lines[3].strip() == 'text: "me"'


def test_entry_says_that_the_owner_never_wrote_to_who_claims_to_be_known(
    store: Store, bridge: FakeBridge, capsys
) -> None:
    store.upsert_chat("4242", is_group=False)  # as the real bridge stores it: no name
    claim = _message("a", 600, "in", "it is Alice, new number", "4242")
    store.upsert_message(claim)
    _queue(store, chat="4242")
    assert main(["--list"]) == 0
    out = capsys.readouterr().out
    assert "0 from you, 1 from others; nothing shows that you ever wrote there" in out
    assert 'they wrote before it was queued, 1970-01-01 00:10 UTC, sender "peer"' in out


def test_the_sender_is_escaped(store: Store, bridge: FakeBridge, capsys) -> None:
    message = replace(_message("a", 1, "in", "hi", CHAT), sender_id="x\n[9] \x1b[2J")
    store.upsert_message(message)
    _queue(store)
    assert main(["--list"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and 'sender "x\\n[9] \\x1b[2J"' in out


def _queue_at(store: Store, ts: int, text: str = "Yes, I confirm") -> int:
    return store.enqueue_send(CHAT, text, reason="default", ts=ts)


def test_entry_tells_what_was_there_when_it_was_queued_from_what_came_after(
    store: Store, bridge: FakeBridge, capsys
) -> None:
    store.upsert_message(_message("a", 600, "in", "Can you confirm Friday?", CHAT))
    _queue_at(store, ts=660)
    store.upsert_message(_message("b", 720, "in", "Still on for lunch?", CHAT))
    store.upsert_message(_message("c", 780, "out", "on my way", CHAT))

    assert main(["--list"]) == 0
    lines = [line.strip() for line in capsys.readouterr().out.splitlines()]
    assert "queued=1970-01-01 00:11 UTC (" in lines[0] and "days ago)" in lines[0]
    assert lines[2:5] == [
        'they wrote before it was queued, 1970-01-01 00:10 UTC, sender "peer": '
        '"Can you confirm Friday?"',
        "since it was queued: 1 incoming, 1 from you",
        'they wrote latest, 1970-01-01 00:12 UTC, sender "peer": "Still on for lunch?"',
    ]


def test_entry_keeps_the_incoming_message_however_many_outgoing_follow(
    store: Store, bridge: FakeBridge, capsys
) -> None:
    store.upsert_message(_message("a", 1, "in", "the question", CHAT))
    for i in range(60):
        store.upsert_message(_message(f"o{i}", 2 + i, "out", "note", CHAT))
    _queue_at(store, ts=100)
    assert main(["--list"]) == 0
    assert '"the question"' in capsys.readouterr().out


def test_a_message_arriving_during_the_question_is_shown_and_asked_again(
    store: Store, bridge: FakeBridge, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    queue_id = _queue_at(store, ts=660)
    asked: list[int] = []

    def answer(prompt: str = "") -> str:
        asked.append(1)
        if len(asked) == 1:
            store.upsert_message(_message("late", 720, "in", "wait, cancel that", CHAT))
            return "y"
        assert bridge.outbox == []
        return "n"

    monkeypatch.setattr("builtins.input", answer)
    assert main([str(queue_id)]) == 1
    out = capsys.readouterr().out
    assert len(asked) == 2 and "changed while you were reading" in out
    assert "wait, cancel that" in out and bridge.outbox == []


def test_a_second_yes_releases_once_the_chat_is_as_shown(
    store: Store, bridge: FakeBridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    queue_id = _queue_at(store, ts=660)
    asked: list[int] = []

    def answer(prompt: str = "") -> str:
        if not asked:
            store.upsert_message(_message("late", 720, "in", "and bring bread", CHAT))
        asked.append(1)
        return "y"

    monkeypatch.setattr("builtins.input", answer)
    assert main([str(queue_id)]) == 0
    assert len(asked) == 2 and len(bridge.outbox) == 1


def test_entry_for_a_chat_the_store_does_not_know_says_so(
    store: Store, bridge: FakeBridge, capsys
) -> None:
    _queue(store, chat="999")
    assert main(["--list"]) == 0
    assert 'chat="999" UNKNOWN CHAT' in capsys.readouterr().out


def test_release_preview_shows_everything_that_will_be_sent(
    store: Store, bridge: FakeBridge, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    queue_id = _queue(store, "x" * 4085 + " THE-TAIL")
    assert main([str(queue_id)]) == 1
    out = capsys.readouterr().out
    assert "THE-TAIL" in out and "more characters" not in out
