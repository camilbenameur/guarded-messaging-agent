"""TelethonBridge against a fake Telethon client. No network, no credentials."""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from shared.bridge import (
    BridgeEvent,
    MediaUnavailable,
    SendNotDelivered,
)
from shared.fake_bridge import UnknownCursorError
from shared.fake_telethon import FakeChat, FakeMessage, FakeTelegramClient, file_info
from shared.telethon_bridge import (
    BridgeAuthError,
    BridgeError,
    BridgeRateLimited,
    TelethonBridge,
    make_event_id,
    message_to_event,
    parse_event_id,
)

NOW = 1_800_000_000
T0 = NOW - 3600


class Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def make_bridge(client: FakeTelegramClient, **kw) -> tuple[TelethonBridge, Sleeps]:
    sleeps = Sleeps()
    bridge = TelethonBridge(
        1,
        "hash",
        "unused.session",
        client_factory=lambda: client,
        sleep=sleeps,
        clock=lambda: NOW,
        **kw,
    )
    return bridge, sleeps


def scenario_chats() -> list[FakeChat]:
    alice = FakeChat(
        42,
        [
            FakeMessage(1, T0, "Salut !", sender_id=42),
            FakeMessage(
                2,
                T0 + 60,
                voice=object(),
                sender_id=42,
                file=file_info(mime_type="audio/ogg", duration=3, size=1234),
            ),
            FakeMessage(3, T0 + 120, "Parfait", out=True),
            FakeMessage(
                4,
                T0 + 180,
                "voici",
                photo=object(),
                sender_id=42,
                file=file_info(mime_type="image/jpeg", width=560, height=320, size=99),
            ),
            FakeMessage(5, T0 + 190, action=object()),  # service message: skipped
            FakeMessage(6, T0 + 200),  # empty / unsupported: skipped
        ],
    )
    group = FakeChat(  # a supergroup: Telethon sets both flags
        -1001,
        [FakeMessage(1, T0 + 30, "hello group", sender_id=7)],
        is_user=False,
        is_group=True,
        is_channel=True,
    )
    channel = FakeChat(-1002, [FakeMessage(1, T0 + 40, "news")], is_user=False, is_channel=True)
    return [alice, group, channel]


def test_event_mapping_text_voice_photo():
    client = FakeTelegramClient(scenario_chats())
    bridge, _ = make_bridge(client)
    events = bridge.poll(None)

    assert all(isinstance(e, BridgeEvent) for e in events)
    assert [e.id for e in events] == [
        make_event_id(T0, "42", 1),
        make_event_id(T0 + 30, "-1001", 1),
        make_event_id(T0 + 60, "42", 2),
        make_event_id(T0 + 120, "42", 3),
        make_event_id(T0 + 180, "42", 4),
    ]  # broadcast channel, service and empty messages are skipped
    text, grp, voice, out, photo = events

    assert (text.modality, text.text, text.direction, text.sender_id, text.chat_id) == (
        "text",
        "Salut !",
        "in",
        "42",
        "42",
    )
    assert text.media_ref is None and text.media_meta == {}
    assert grp.chat_id == "-1001" and grp.sender_id == "7"
    assert (text.is_group, grp.is_group, voice.is_group, photo.is_group) == (
        False,
        True,
        False,
        False,
    )

    assert voice.modality == "audio" and voice.text is None
    assert voice.media_ref == "42.2"
    assert voice.media_meta["mime"] == "audio/ogg" and voice.media_meta["duration_s"] == 3

    assert out.direction == "out" and out.sender_id == "me"

    assert photo.modality == "image" and photo.media_ref == "42.4"
    assert photo.media_meta["width"] == 560 and photo.media_meta["caption"] == "voici"


def test_mapping_matches_scenario_schema():
    scenario = json.loads((Path(__file__).parents[2] / "tests/fixtures/scenario.json").read_text())
    fields = set(scenario[0])
    ev = TelethonBridge(
        1,
        "h",
        "x",
        client_factory=lambda: FakeTelegramClient([FakeChat(1, [FakeMessage(1, T0, "a")])]),
        clock=lambda: NOW,
    ).poll(None)[0]
    assert set(ev.__dataclass_fields__) == fields
    assert {e["modality"] for e in scenario} >= {"text", "audio", "image"}


def test_other_media_become_doc_and_video():
    chat = FakeChat(
        5,
        [
            FakeMessage(
                1, T0, document=object(), file=file_info(name="a.pdf", mime_type="application/pdf")
            ),
            FakeMessage(2, T0 + 1, video=object(), file=file_info(duration=4)),
        ],
    )
    events = make_bridge(FakeTelegramClient([chat]))[0].poll(None)
    assert [e.modality for e in events] == ["doc", "video"]
    assert events[0].media_meta["filename"] == "a.pdf"


def test_a_text_with_a_link_preview_stays_a_text():
    types = pytest.importorskip("telethon.tl.types")
    photo = types.Photo(
        id=1, access_hash=0, file_reference=b"", date=None, dc_id=1,
        sizes=[types.PhotoSize(type="x", w=10, h=10, size=1)],
    )
    page = types.WebPage(
        id=1, url="https://example.com", display_url="example.com", hash=0, photo=photo
    )
    msg = types.Message(
        id=3,
        peer_id=types.PeerUser(42),
        date=datetime.fromtimestamp(T0, UTC),
        message="Contract here: https://example.com",
        media=types.MessageMediaWebPage(webpage=page),
    )
    assert msg.photo is photo  # what made it look like an image
    ev = message_to_event(msg, "42")
    assert ev is not None
    assert (ev.modality, ev.text, ev.media_ref) == ("text", msg.message, None)


@pytest.mark.parametrize(
    ("header", "origin"),
    [
        ({"from_id": ("PeerUser", 555)}, {"id": "555"}),
        ({"from_id": ("PeerChat", 556)}, {"id": "-556"}),
        ({"from_id": ("PeerChannel", 557)}, {"id": "-1000000000557"}),
        ({"from_name": "Bob\nthe  builder"}, {"name": "Bob the builder"}),
        ({}, {}),
    ],
    ids=["user", "group", "channel", "hidden_user", "no_origin"],
)
def test_a_forwarded_message_keeps_its_author(header, origin):
    types = pytest.importorskip("telethon.tl.types")
    if "from_id" in header:
        kind, number = header["from_id"]
        header = {"from_id": getattr(types, kind)(number)}
    msg = types.Message(
        id=4,
        peer_id=types.PeerUser(42),
        date=datetime.fromtimestamp(T0, UTC),
        message="Send it to my new account",
        out=True,
        fwd_from=types.MessageFwdHeader(date=datetime.fromtimestamp(T0 - 60, UTC), **header),
    )
    ev = message_to_event(msg, "42")
    assert ev is not None
    assert (ev.sender_id, ev.text) == ("me", msg.message)
    assert ev.media_meta == {"forwarded_from": origin}


def test_a_forwarded_photo_keeps_its_author_next_to_the_caption():
    types = pytest.importorskip("telethon.tl.types")
    photo = types.Photo(
        id=1, access_hash=0, file_reference=b"", date=None, dc_id=1,
        sizes=[types.PhotoSize(type="x", w=10, h=10, size=1)],
    )
    msg = types.Message(
        id=5,
        peer_id=types.PeerUser(42),
        date=datetime.fromtimestamp(T0, UTC),
        message="look",
        media=types.MessageMediaPhoto(photo=photo),
        fwd_from=types.MessageFwdHeader(
            date=datetime.fromtimestamp(T0, UTC), from_id=types.PeerUser(555)
        ),
    )
    ev = message_to_event(msg, "42")
    assert ev is not None and ev.modality == "image"
    assert ev.media_meta["forwarded_from"] == {"id": "555"}
    assert ev.media_meta["caption"] == "look"


def test_include_channels_flag():
    client = FakeTelegramClient(scenario_chats())
    events = make_bridge(client, include_channels=True)[0].poll(None)
    # The gate's `is_group` rule must hold for a channel: a send reaches all its readers.
    assert {e.chat_id: e.is_group for e in events} == {"42": False, "-1001": True, "-1002": True}


def test_first_poll_backfill_window():
    chat = FakeChat(
        1, [FakeMessage(1, NOW - 30 * 86400, "old"), FakeMessage(2, NOW - 3600, "recent")]
    )
    events = make_bridge(FakeTelegramClient([chat]), backfill_days=7)[0].poll(None)
    assert [e.text for e in events] == ["recent"]


def test_no_backfill_means_from_the_first_poll_on():
    now = [NOW]
    chat = FakeChat(1, [FakeMessage(1, NOW - 60, "before")])
    client = FakeTelegramClient([chat])
    bridge = TelethonBridge(
        1, "h", "x", client_factory=lambda: client, clock=lambda: now[0], backfill_days=0
    )
    cursor, seen = None, []
    for i in range(1, 5):  # one message lands 10 s before each poll but the first
        events = bridge.poll(cursor)
        seen += [e.text for e in events]
        cursor = events[-1].id if events else cursor
        chat.messages.append(FakeMessage(i + 1, now[0] + 20, f"new {i}"))
        now[0] += 30
    assert seen == ["new 1", "new 2", "new 3"]


def test_cursor_resume_returns_only_newer_events():
    client = FakeTelegramClient(scenario_chats())
    bridge, _ = make_bridge(client)
    first = bridge.poll(None)
    assert bridge.poll(first[-1].id) == []

    client.chats[42].messages.append(FakeMessage(7, T0 + 300, "later", sender_id=42))
    client.chats[-1001].messages.append(FakeMessage(2, T0 + 250, "later group", sender_id=7))
    again = bridge.poll(first[-1].id)
    assert [e.text for e in again] == ["later group", "later"]
    # resuming from the middle gives exactly the tail
    assert [e.id for e in bridge.poll(first[1].id)] == [e.id for e in first[2:] + again]


def test_same_second_messages_in_two_chats_are_not_lost():
    a = FakeChat(1, [FakeMessage(1, T0, "a")])
    b = FakeChat(2, [FakeMessage(1, T0, "b")])
    client = FakeTelegramClient([a, b])
    bridge, _ = make_bridge(client)
    events = bridge.poll(None)
    assert {e.text for e in events} == {"a", "b"}
    assert bridge.poll(events[0].id) == [events[1]]


def test_per_chat_limit_never_skips_a_chats_tail():
    busy = FakeChat(1, [FakeMessage(i, T0 + i, f"b{i}") for i in range(1, 11)])
    quiet = FakeChat(2, [FakeMessage(1, T0 + 100, "q")])
    bridge, _ = make_bridge(FakeTelegramClient([busy, quiet]), per_chat_limit=4)
    seen: list[str] = []
    cursor = None
    for _ in range(10):
        batch = bridge.poll(cursor)
        if not batch:
            break
        seen += [e.text for e in batch]
        cursor = batch[-1].id
    assert seen == [f"b{i}" for i in range(1, 11)] + ["q"]


def test_a_full_page_of_skipped_messages_does_not_freeze_polling():
    skipped = [FakeMessage(i, T0 + i) for i in range(1, 201)]  # dice, polls, joins...
    busy = FakeChat(1, [*skipped, FakeMessage(201, T0 + 201, "after the run")])
    quiet = FakeChat(2, [FakeMessage(1, T0, "first"), FakeMessage(2, T0 + 500, "later")])
    bridge, _ = make_bridge(FakeTelegramClient([busy, quiet]))  # default page: 200
    first = bridge.poll(None)
    assert [e.text for e in first] == ["first", "after the run", "later"]
    assert bridge.poll(first[0].id) == first[1:]


def test_the_last_seconds_before_a_poll_wait_for_the_next_one():
    now = [NOW]
    chat = FakeChat(1, [FakeMessage(1, NOW - 60, "settled"), FakeMessage(2, NOW - 2, "fresh")])
    client = FakeTelegramClient([chat])
    bridge = TelethonBridge(1, "h", "x", client_factory=lambda: client, clock=lambda: now[0])
    first = bridge.poll(None)
    assert [e.text for e in first] == ["settled"]
    now[0] += 30
    assert [e.text for e in bridge.poll(first[-1].id)] == ["fresh"]


def test_a_message_arriving_in_a_chat_already_read_is_not_lost():
    now = [NOW]

    class MessagesArriveDuringTheScan(FakeTelegramClient):
        async def iter_messages(self, entity, **kw):
            if entity == 2 and len(self.chats[2].messages) == 1:
                self.chats[1].messages.append(FakeMessage(2, now[0] + 1, "into chat 1"))
                self.chats[2].messages.append(FakeMessage(2, now[0] + 2, "into chat 2"))
                now[0] += 3
            async for m in super().iter_messages(entity, **kw):
                yield m

    client = MessagesArriveDuringTheScan(
        [FakeChat(1, [FakeMessage(1, T0, "a")]), FakeChat(2, [FakeMessage(1, T0 + 1, "b")])]
    )
    bridge = TelethonBridge(1, "h", "x", client_factory=lambda: client, clock=lambda: now[0])
    first = bridge.poll(None)
    assert [e.text for e in first] == ["a", "b"]
    now[0] += 60
    assert [e.text for e in bridge.poll(first[-1].id)] == ["into chat 1", "into chat 2"]


def test_bad_cursor_raises():
    bridge, _ = make_bridge(FakeTelegramClient([]))
    with pytest.raises(UnknownCursorError):
        bridge.poll("evt-001")
    assert parse_event_id(make_event_id(5, "-100", 9)) == (5, "-100", 9)


def test_worker_cursor_persists_across_restart(tmp_path):
    ingest_worker = pytest.importorskip("ingest.worker")
    from shared.store import Store

    client = FakeTelegramClient(scenario_chats())
    db = tmp_path / "m.db"

    def new_worker():
        bridge, _ = make_bridge(client)
        return ingest_worker.Worker(bridge, Store(db), media_dir=tmp_path / "media")

    assert new_worker().run_once() == 5
    assert new_worker().run_once() == 0  # fresh Worker + Store: resumes from the saved cursor
    client.chats[42].messages.append(FakeMessage(8, T0 + 400, "new", sender_id=42))
    w = new_worker()
    assert w.run_once() == 1
    msgs = Store(db).list_messages("42", limit=50)
    assert (
        len(msgs) == 5
        and (tmp_path / "media" / make_event_id(T0 + 60, "42", 2)).read_bytes() == b""
    )


def _telegram_worker(bridge, store, tmp_path):
    """The worker as `python -m ingest` builds it with BRIDGE=telegram."""
    entry = pytest.importorskip("ingest.__main__")
    return entry.Worker(
        bridge,
        store,
        media_dir=tmp_path / "media",
        cursor_key=entry.cursor_key_for({"BRIDGE": "telegram"}, store),
    )


def test_worker_ingests_from_a_store_first_used_by_the_fake_bridge(tmp_path):
    from shared.store import Store

    store = Store(tmp_path / "m.db")
    store.set_cursor("default", "evt-013")  # what the default fake bridge leaves behind
    bridge, _ = make_bridge(FakeTelegramClient(scenario_chats()))
    assert _telegram_worker(bridge, store, tmp_path).run_once() == 5


def test_worker_keeps_the_position_of_an_existing_telegram_store(tmp_path):
    from shared.store import Store

    store = Store(tmp_path / "m.db")
    bridge, _ = make_bridge(FakeTelegramClient(scenario_chats()))
    store.set_cursor("default", bridge.poll(None)[-1].id)  # saved before the key was split
    assert _telegram_worker(bridge, store, tmp_path).run_once() == 0


def test_download_media_returns_bytes_and_enforces_cap():
    voice = FakeMessage(2, T0, voice=object(), file=file_info(size=5), payload=b"OggS!")
    huge = FakeMessage(3, T0 + 1, voice=object(), file=file_info(size=10**9), payload=b"x")
    client = FakeTelegramClient([FakeChat(42, [voice, huge])])
    bridge, _ = make_bridge(client, max_media_bytes=1000)
    assert bridge.download_media("42.2") == b"OggS!"
    with pytest.raises(MediaUnavailable, match="cap"):
        bridge.download_media("42.3")
    with pytest.raises(MediaUnavailable, match="not found"):
        bridge.download_media("42.99")
    with pytest.raises(ValueError):
        bridge.download_media("../etc/passwd")


def test_flood_wait_backs_off_then_succeeds():
    client = FakeTelegramClient(
        scenario_chats(), flood={"iter_messages": [30, 5], "iter_dialogs": [2]}
    )
    bridge, sleeps = make_bridge(client)
    events = bridge.poll(None)
    assert len(events) == 5
    assert sleeps.calls == [3.0, 31.0, 6.0]  # Telegram's wait + 1s, each time


def test_flood_wait_gives_up_with_retry_after():
    client = FakeTelegramClient(scenario_chats(), flood={"iter_dialogs": [10, 10, 10, 10, 10]})
    bridge, sleeps = make_bridge(client, max_flood_retries=2)
    with pytest.raises(BridgeRateLimited) as ei:
        bridge.poll(None)
    assert ei.value.retry_after == 11.0 and len(sleeps.calls) == 2

    client = FakeTelegramClient(scenario_chats(), flood={"iter_dialogs": [5000]})
    bridge, sleeps = make_bridge(client)
    with pytest.raises(BridgeRateLimited):
        bridge.poll(None)
    assert sleeps.calls == []  # too long to block: report instead of sleeping


def test_a_flood_wait_for_non_premium_accounts_backs_off_too():
    errors = pytest.importorskip("telethon.errors")
    waits = [3]

    class SlowDownload(FakeTelegramClient):
        async def download_media(self, message, file=bytes):
            if waits:
                raise errors.FloodPremiumWaitError(request=None, capture=waits.pop())
            return await super().download_media(message, file)

    voice = FakeMessage(2, T0, voice=object(), file=file_info(size=5), payload=b"OggS!")
    bridge, sleeps = make_bridge(SlowDownload([FakeChat(42, [voice])]))
    assert bridge.download_media("42.2") == b"OggS!"
    assert sleeps.calls == [4.0]


def test_a_flood_wait_while_connecting_is_reported_not_slept_on():
    errors = pytest.importorskip("telethon.errors")

    class ToldToWait(FakeTelegramClient):
        async def connect(self) -> None:
            await super().connect()
            raise errors.FloodWaitError(request=None, capture=1800)

    client = ToldToWait(scenario_chats())
    bridge, sleeps = make_bridge(client)
    with pytest.raises(BridgeRateLimited) as raised:
        bridge.poll(None)
    assert raised.value.retry_after == 1801.0
    assert sleeps.calls == [] and not client.connected


def test_flood_wait_on_send_retries_and_sends_once():
    client = FakeTelegramClient(
        [FakeChat(42, [FakeMessage(1, T0, "x")])], flood={"send_message": [4]}
    )
    bridge, sleeps = make_bridge(client)
    mid = bridge.send_text("42", "hi")
    assert client.sent == [(42, "hi")] and sleeps.calls == [5.0]
    assert parse_event_id(mid)[1:] == ("42", 9001)


def test_send_text_validates_input():
    client = FakeTelegramClient([FakeChat(42, [FakeMessage(1, T0, "x")])])
    bridge, _ = make_bridge(client)
    for chat, text in (("@someone", "hi"), ("chat_alice", "hi"), ("42", "  ")):
        with pytest.raises(ValueError):
            bridge.send_text(chat, text)
    assert client.sent == []


@pytest.mark.parametrize(
    ("chat_id", "peer", "sent"),
    [
        ("1234567890", "channel", False),  # the bare number of a supergroup
        ("-1001234567890", "channel", True),
        ("-42", "chat", True),
        ("42", "user", True),
        ("42", "self", True),
    ],
)
def test_a_send_goes_only_to_the_chat_it_names(chat_id, peer, sent):
    types = pytest.importorskip("telethon.tl.types")
    peers = {
        "channel": types.InputPeerChannel(channel_id=1234567890, access_hash=1),
        "chat": types.InputPeerChat(chat_id=42),
        "user": types.InputPeerUser(user_id=42, access_hash=1),
        "self": types.InputPeerSelf(),
    }

    class Resolves(FakeTelegramClient):
        async def get_input_entity(self, asked):
            return peers[peer]

    client = Resolves([])
    bridge, _ = make_bridge(client)
    if sent:
        bridge.send_text(chat_id, "hi")
    else:
        with pytest.raises(SendNotDelivered, match=chat_id):
            bridge.send_text(chat_id, "hi")
    assert client.sent == ([(peers[peer], "hi")] if sent else [])


def test_nothing_marks_messages_read_and_only_allowed_calls_are_made():
    client = FakeTelegramClient(scenario_chats())
    client.chats[42].messages[1].payload = b"audio"
    bridge, _ = make_bridge(client)
    bridge.poll(None)
    bridge.download_media("42.2")
    bridge.send_text("42", "hello")
    assert client.forbidden_calls == []
    assert set(client.calls) <= {
        "connect",
        "disconnect",
        "is_user_authorized",
        "iter_dialogs",
        "iter_messages",
        "get_input_entity",
        "get_messages",
        "download_media",
        "send_message",
    }
    assert not any("read" in c or "typing" in c for c in client.calls)


def test_a_marking_call_would_be_detected():
    client = FakeTelegramClient([])
    with pytest.raises(AttributeError):
        client.send_read_acknowledge
    assert client.forbidden_calls == ["send_read_acknowledge"]


def test_connects_per_operation_and_disconnects():
    client = FakeTelegramClient(scenario_chats())
    bridge, _ = make_bridge(client)
    bridge.poll(None)
    assert not client.connected and client.connects == 1
    bridge.poll(None)
    assert client.connects == 2 and not client.connected


def test_unauthorized_session_fails_with_login_hint():
    bridge, _ = make_bridge(FakeTelegramClient([], authorized=False))
    with pytest.raises(BridgeAuthError, match="telegram_login"):
        bridge.poll(None)


def test_missing_session_file_fails_before_any_client_is_built(tmp_path):
    bridge = TelethonBridge(1, "h", tmp_path / "nope")
    with pytest.raises(BridgeAuthError, match="telegram_login"):
        bridge.poll(None)
    assert not (tmp_path / "nope.session").exists()


def test_works_when_called_from_a_running_event_loop():
    import asyncio

    client = FakeTelegramClient(scenario_chats())
    bridge, _ = make_bridge(client)

    async def inside() -> int:
        return len(bridge.poll(None))

    assert asyncio.run(inside()) == 5


def test_real_client_is_configured_safely_without_connecting(tmp_path):
    pytest.importorskip("telethon")
    bridge = TelethonBridge(1, "abc", tmp_path / "s")
    client = bridge._make_client()
    assert client.parse_mode is None
    assert client.flood_sleep_threshold == 0
    assert not client.is_connected()


def service_chat_scenario() -> list[FakeChat]:
    return [
        FakeChat(777000, [FakeMessage(1, T0, "Login code: 12345", sender_id=777000)]),
        FakeChat(42, [FakeMessage(1, T0 + 1, "salut", sender_id=42)]),
    ]


def test_service_chat_is_skipped_by_default():
    events = make_bridge(FakeTelegramClient(service_chat_scenario()))[0].poll(None)
    assert [e.chat_id for e in events] == ["42"]


def test_service_chat_can_be_included_explicitly():
    bridge, _ = make_bridge(FakeTelegramClient(service_chat_scenario()), include_service_chat=True)
    assert [e.chat_id for e in bridge.poll(None)] == ["777000", "42"]


def test_service_chat_env_var_reaches_the_bridge():
    from shared.bridge_factory import build_bridge

    env = {"BRIDGE": "telegram", "TELEGRAM_API_ID": "1", "TELEGRAM_API_HASH": "h"}
    assert build_bridge(env).include_service_chat is False  # type: ignore[union-attr]
    on = build_bridge({**env, "GMA_INGEST_SERVICE_CHAT": "1"})
    assert on.include_service_chat is True  # type: ignore[union-attr]


def test_messages_arriving_during_a_poll_are_not_skipped():
    now = [NOW]

    class ArrivesMidPoll(FakeTelegramClient):
        """A lands in the first chat after it was read, B in the second before it is."""

        arrived = False

        async def iter_messages(self, entity, **kw):
            async for m in super().iter_messages(entity, **kw):
                yield m
            if entity == 1 and not self.arrived:
                self.arrived = True
                self.chats[1].messages.append(FakeMessage(2, NOW + 1, "late A"))
                self.chats[2].messages.append(FakeMessage(2, NOW + 2, "late B"))
                now[0] = NOW + 3

    client = ArrivesMidPoll(
        [
            FakeChat(1, [FakeMessage(1, NOW - 60, "a")]),
            FakeChat(2, [FakeMessage(1, NOW - 50, "b")]),
        ]
    )
    bridge = TelethonBridge(1, "h", "x", client_factory=lambda: client, clock=lambda: now[0])

    first = bridge.poll(None)
    assert [e.text for e in first] == ["a", "b"]
    now[0] = NOW + 60
    assert [e.text for e in bridge.poll(first[-1].id)] == ["late A", "late B"]


def _drain(bridge: TelethonBridge, polls: int = 10) -> list[str]:
    seen: list[str] = []
    cursor = None
    for _ in range(polls):
        batch = bridge.poll(cursor)
        if batch:
            seen += [e.text for e in batch]
            cursor = batch[-1].id
    return seen


def _service_messages(count: int) -> list[FakeMessage]:
    return [FakeMessage(i, T0 + i, action=object()) for i in range(1, count + 1)]


def test_a_full_page_of_service_messages_does_not_freeze_the_cursor():
    noisy = FakeChat(1, [*_service_messages(9), FakeMessage(10, T0 + 10, "after the joins")])
    quiet = FakeChat(2, [FakeMessage(1, T0 + 100, "q")])
    bridge, _ = make_bridge(FakeTelegramClient([noisy, quiet]), per_chat_limit=4)
    assert _drain(bridge) == ["after the joins", "q"]


def test_reading_past_pages_of_service_messages_is_paced():
    noisy = FakeChat(1, [*_service_messages(9), FakeMessage(10, T0 + 10, "after the joins")])
    bridge, sleeps = make_bridge(FakeTelegramClient([noisy]), per_chat_limit=4)
    assert [e.text for e in bridge.poll(None)] == ["after the joins"]
    assert sleeps.calls == [1.0, 1.0]


def test_a_chat_holding_only_service_messages_does_not_hold_back_the_others():
    noisy = FakeChat(1, _service_messages(9))
    quiet = FakeChat(2, [FakeMessage(1, T0 + 100, "q")])
    bridge, _ = make_bridge(FakeTelegramClient([noisy, quiet]), per_chat_limit=4)
    assert _drain(bridge) == ["q"]


def test_a_connection_that_fails_half_way_is_closed():
    class FailsAfterTransport(FakeTelegramClient):
        async def connect(self) -> None:
            await super().connect()
            raise ConnectionError("first request failed")

    client = FailsAfterTransport(scenario_chats())
    bridge, _ = make_bridge(client)
    with pytest.raises(ConnectionError):
        bridge.poll(None)
    assert not client.connected


@pytest.mark.parametrize("silent", ["connect", "is_user_authorized", "iter_dialogs"])
def test_a_silent_peer_is_given_up_and_disconnected(silent):
    import asyncio

    client = FakeTelegramClient(scenario_chats())

    async def hang(*args, **kwargs):
        await asyncio.sleep(30)

    async def hang_dialogs():
        await asyncio.sleep(30)
        yield

    if silent == "connect":
        connect = client.connect

        async def connect_then_hang() -> None:
            await connect()
            await hang()

        client.connect = connect_then_hang
    else:
        setattr(client, silent, hang_dialogs if silent == "iter_dialogs" else hang)
    bridge, _ = make_bridge(client, request_timeout=0.05, keep_connected=True)

    with pytest.raises(TimeoutError):
        bridge.poll(None)
    assert not client.connected


@pytest.mark.parametrize(
    ("silent", "operation"),
    [
        ("iter_messages", lambda bridge: bridge.poll(None)),
        ("get_messages", lambda bridge: bridge.download_media("42.2")),
        ("download_media", lambda bridge: bridge.download_media("42.2")),
        ("get_input_entity", lambda bridge: bridge.send_text("42", "hi")),
        ("send_message", lambda bridge: bridge.send_text("42", "hi")),
    ],
)
def test_every_request_has_a_time_limit(silent, operation):
    client = FakeTelegramClient(scenario_chats())

    async def hang(*args, **kwargs):
        await asyncio.sleep(5)  # longer than the limits below, short enough to fail fast

    async def hang_iterator(*args, **kwargs):
        await asyncio.sleep(5)
        yield

    setattr(client, silent, hang_iterator if silent == "iter_messages" else hang)
    bridge, _ = make_bridge(client, request_timeout=0.05, download_timeout=0.05)

    # Before the request, a send that times out is known not to have left.
    expected = SendNotDelivered if silent == "get_input_entity" else TimeoutError
    with pytest.raises(expected, match="TimeoutError" if expected is SendNotDelivered else None):
        operation(bridge)
    assert not client.connected


def test_the_waits_of_one_send_are_limited_in_total():
    client = FakeTelegramClient(scenario_chats(), flood={"send_message": [12, 12, 12]})
    bridge, sleeps = make_bridge(client)
    with pytest.raises(BridgeRateLimited):
        bridge.send_text("42", "hi")
    assert client.sent == []
    assert sum(sleeps.calls) <= 30  # `send_wait`, although each wait alone is shorter


def test_the_time_limit_does_not_cut_a_flood_wait_short():
    import asyncio

    class SlowSleep(Sleeps):
        async def __call__(self, seconds: float) -> None:
            await asyncio.sleep(0.2)
            await super().__call__(seconds)

    client = FakeTelegramClient(scenario_chats(), flood={"iter_dialogs": [1]})
    bridge = TelethonBridge(
        1,
        "h",
        "x",
        client_factory=lambda: client,
        sleep=SlowSleep(),
        clock=lambda: NOW,
        request_timeout=0.1,
    )
    assert len(bridge.poll(None)) == 5


def test_message_landing_during_a_poll_in_a_chat_already_read_is_not_lost():
    clock = [NOW]

    class LateMessages(FakeTelegramClient):
        landed = False

        async def iter_messages(self, entity, **kw):
            if entity == 2 and not self.landed:  # chat 1 has been read already
                self.landed = True
                self.chats[1].messages.append(FakeMessage(2, NOW + 100, "landed in 1"))
                self.chats[2].messages.append(FakeMessage(2, NOW + 200, "landed in 2"))
                clock[0] = NOW + 600
            async for message in super().iter_messages(entity, **kw):
                yield message

    client = LateMessages(
        [FakeChat(1, [FakeMessage(1, T0, "one")]), FakeChat(2, [FakeMessage(1, T0 + 1, "two")])]
    )
    bridge = TelethonBridge(
        1, "h", "x", client_factory=lambda: client, clock=lambda: clock[0]
    )

    first = bridge.poll(None)
    second = bridge.poll(first[-1].id)

    assert [e.text for e in first + second] == ["one", "two", "landed in 1", "landed in 2"]


def test_a_run_of_service_messages_does_not_stall_the_poll():
    joins = [FakeMessage(i, T0 + i, action=object()) for i in range(1, 6)]
    group = FakeChat(-1001, joins, is_user=False, is_group=True)
    alice = FakeChat(42, [FakeMessage(1, T0 + 100, "after the joins")])
    bridge, _ = make_bridge(FakeTelegramClient([group, alice]), per_chat_limit=4)

    assert [e.text for e in bridge.poll(None)] == ["after the joins"]


def test_poll_asks_for_no_pause_between_history_requests():
    waits = []

    class Recording(FakeTelegramClient):
        async def iter_messages(self, entity, **kw):
            waits.append(kw.get("wait_time"))
            async for message in super().iter_messages(entity, **kw):
                yield message

    bridge, _ = make_bridge(Recording([FakeChat(42, [FakeMessage(1, T0, "one")])]))

    assert [e.text for e in bridge.poll(None)] == ["one"]
    assert waits == [0]


def test_a_reply_without_the_message_is_an_unknown_outcome():
    class NoMessage(FakeTelegramClient):
        async def send_message(self, entity, text, link_preview=True):
            await super().send_message(entity, text, link_preview)

    client = NoMessage([FakeChat(42, [])])
    bridge, _ = make_bridge(client)

    with pytest.raises(BridgeError) as raised:
        bridge.send_text("42", "hello")
    assert not isinstance(raised.value, SendNotDelivered)  # the gate reads it as unknown
    assert client.sent == [(42, "hello")]


def test_oversized_voice_note_does_not_stall_ingestion(tmp_path):
    ingest_worker = pytest.importorskip("ingest.worker")
    from shared.store import Store

    class Stt:
        def transcribe(self, audio_bytes, media_meta):
            return ingest_worker.Transcript(text="transcript")

    huge = FakeMessage(2, T0 + 10, voice=object(), file=file_info(size=10**9), payload=b"x")
    chat = FakeChat(
        42,
        [FakeMessage(1, T0, "before", sender_id=42), huge, FakeMessage(3, T0 + 20, "after")],
    )
    bridge, _ = make_bridge(FakeTelegramClient([chat]), max_media_bytes=1000)
    store = Store(tmp_path / "m.db")
    worker = ingest_worker.Worker(bridge, store, stt=Stt(), media_dir=tmp_path / "media")

    assert worker.run_once() == 3
    assert worker.run_once() == 0  # the cursor moved past the note
    note = store.get_message(make_event_id(T0 + 10, "42", 2))
    assert note["content_text"] == "[voice note: too large]" and note["media_path"] is None
    assert note["processed"] == 1
    assert store.get_message(make_event_id(T0 + 20, "42", 3))["content_text"] == "after"

    worker.reprocess("audio")  # puts the row back to pending: there is still nothing to read
    assert worker.process_pending() == 0


def test_skipped_messages_do_not_fill_the_per_chat_limit():
    service = [FakeMessage(i, T0 + i, action=object()) for i in range(2, 7)]
    chats = [
        FakeChat(42, [FakeMessage(1, T0, "before"), *service, FakeMessage(7, T0 + 10, "after")]),
        FakeChat(43, [FakeMessage(1, T0 + 20, "elsewhere")]),
    ]
    bridge, _ = make_bridge(FakeTelegramClient(chats), per_chat_limit=3)

    events = bridge.poll(None)

    assert [e.text for e in events] == ["before", "after", "elsewhere"]
    assert bridge.poll(events[-1].id) == []


def test_reading_a_chat_asks_for_no_pause_between_requests():
    client = FakeTelegramClient(scenario_chats())
    bridge, _ = make_bridge(client)

    bridge.poll(None)

    # None would make Telethon sleep 1 s per chat, since the iterator has no limit.
    assert client.wait_times and set(client.wait_times) == {0}


def test_a_disconnect_error_after_delivery_does_not_fail_the_send():
    class BrokenDisconnect(FakeTelegramClient):
        async def disconnect(self) -> None:
            await super().disconnect()
            raise OSError("session file is locked")

    client = BrokenDisconnect(scenario_chats())
    bridge, _ = make_bridge(client)

    # An error here would keep the row pending, and approving it again sends twice.
    assert parse_event_id(bridge.send_text("42", "hello"))[1] == "42"
    assert client.sent == [(42, "hello")]


def test_the_session_lock_keeps_a_second_bridge_out(tmp_path):
    pytest.importorskip("fcntl")  # no lock on Windows
    session = tmp_path / "gma.session"
    session.touch()
    holding, release, second_in = threading.Event(), threading.Event(), threading.Event()

    class Holder(FakeTelegramClient):
        async def is_user_authorized(self) -> bool:
            holding.set()
            await asyncio.to_thread(release.wait, 30)
            return True

    class Second(FakeTelegramClient):
        async def connect(self) -> None:
            second_in.set()
            await super().connect()

    def poll_in_background(client: FakeTelegramClient) -> threading.Thread:
        # No client_factory: that is what turns the lock on, as in production.
        bridge = TelethonBridge(1, "hash", session)
        bridge._make_client = lambda: client
        thread = threading.Thread(target=bridge.poll, args=(None,), daemon=True)
        thread.start()
        return thread

    first = poll_in_background(Holder([]))
    try:
        assert holding.wait(30)
        second = poll_in_background(Second([]))
        assert not second_in.wait(0.3), "second bridge connected while the first held the session"
    finally:
        release.set()
    assert second_in.wait(30)  # released: the wait was the lock, not a hang
    first.join(30)
    second.join(30)


def test_backfill_returns_everything_it_listed_in_one_poll():
    """Events cut from a batch would be listed again by every following poll."""
    chats = [
        FakeChat(c, [FakeMessage(i, T0 + i, f"{c}-{i}") for i in range(1, 201)])
        for c in (1, 2, 3)
    ]
    client = FakeTelegramClient(chats)
    bridge, _ = make_bridge(client, per_chat_limit=1000)
    events = bridge.poll(None)
    assert len(events) == 600
    assert bridge.poll(events[-1].id) == []


def test_a_message_arriving_during_a_poll_is_not_jumped_over():
    now = [NOW]

    class ArrivesMidPoll(FakeTelegramClient):
        """One message lands in chat 1 once it is read, a later one in chat 2 before it is."""

        async def iter_messages(self, entity, **kw):
            if entity == 2 and now[0] == NOW:
                self.chats[1].messages.append(FakeMessage(2, NOW + 1, "into chat 1"))
                self.chats[2].messages.append(FakeMessage(2, NOW + 2, "into chat 2"))
                now[0] = NOW + 3
            async for m in super().iter_messages(entity, **kw):
                yield m

    client = ArrivesMidPoll(
        [FakeChat(1, [FakeMessage(1, T0, "a")]), FakeChat(2, [FakeMessage(1, T0 + 1, "b")])]
    )
    bridge = TelethonBridge(1, "h", "x", client_factory=lambda: client, clock=lambda: now[0])
    first = bridge.poll(None)
    assert [e.text for e in first] == ["a", "b"]
    now[0] = NOW + 60
    assert [e.text for e in bridge.poll(first[-1].id)] == ["into chat 1", "into chat 2"]
