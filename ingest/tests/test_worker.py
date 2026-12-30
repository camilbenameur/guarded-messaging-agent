"""Tests for `ingest.worker.Worker` — poll/route/persist loop, the
derivation pass, cursor resume, and reprocess/backfill. Exercised against a
`FakeBridge` replaying the committed scenario fixture and a real
`Store` rooted at tmp dirs — no network, no real STT/vision.

Fixture layout mirrors `shared/tests/test_fake_bridge.py`:
`tests/fixtures/scenario.json` + `tests/fixtures/{audio,images}/`.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from shared.bridge import MediaUnavailable
from shared.fake_bridge import FakeBridge
from shared.fake_telethon import FakeChat, FakeMessage, FakeTelegramClient, file_info
from shared.store import Message, Store
from shared.telethon_bridge import TelethonBridge

from ingest.stt import FAILURE_TEXT as STT_FAILURE_TEXT
from ingest.vision import FALLBACK_TEXT as VISION_FAILURE_TEXT
from ingest.vision import ClaudeVision
from ingest.worker import Caption, Transcript, Worker

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "tests" / "fixtures"
SCENARIO_PATH = FIXTURES_DIR / "scenario.json"


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "messages.db")


@pytest.fixture
def bridge() -> FakeBridge:
    return FakeBridge(SCENARIO_PATH)


@pytest.fixture
def media_dir(tmp_path: Path) -> Path:
    d = tmp_path / "media"
    d.mkdir()
    return d


def _worker(bridge: FakeBridge, store: Store, media_dir: Path, **kwargs: object) -> Worker:
    return Worker(bridge=bridge, store=store, media_dir=media_dir, **kwargs)  # type: ignore[arg-type]


class _FakeStt:
    """Deterministic stand-in for the real faster-whisper client."""

    def transcribe(self, audio_bytes: bytes, media_meta: dict) -> Transcript:
        return Transcript(
            text=f"transcript of {len(audio_bytes)} bytes", language="fr", confidence=0.9
        )


class _FakeVision:
    """Deterministic stand-in for the real Claude vision client."""

    def caption(self, image_bytes: bytes, context: str) -> Caption:
        return Caption(text="a description", ocr="OCR TEXT", confidence=0.8)


# -- forwarded messages ---------------------------------------------------------


def test_a_forwarded_message_is_not_stored_as_the_owners_own_words(
    store: Store, media_dir: Path
) -> None:
    types = pytest.importorskip("telethon.tl.types")

    def header(**origin: object) -> object:
        return types.MessageFwdHeader(date=None, **origin)

    chat = FakeChat(
        42,
        [
            FakeMessage(
                1, 1_000, "pay me here", out=True, fwd_from=header(from_id=types.PeerUser(555))
            ),
            FakeMessage(2, 1_001, "hi", sender_id=42, fwd_from=header(from_name="me")),
            FakeMessage(
                3,
                1_002,
                voice=object(),
                out=True,
                file=file_info(mime_type="audio/ogg"),
                fwd_from=header(),
                payload=b"ogg",
            ),
            FakeMessage(4, 1_003, "typed by me", out=True),
        ],
    )
    telegram = TelethonBridge(
        1, "h", "x", client_factory=lambda: FakeTelegramClient([chat]), clock=lambda: 2_000.0
    )
    worker = _worker(telegram, store, media_dir, stt=_FakeStt())
    worker.run_once()

    def stored() -> list[str]:
        rows = sorted(store.list_messages("42"), key=lambda row: row["ts"])
        return [row["content_text"] for row in rows]

    assert stored() == [
        "forwarded from id 555\npay me here",
        'forwarded from a sender shown as "me"\nhi',
        "forwarded from an unknown sender\n[voice note]",
        "typed by me",
    ]
    worker.process_pending()
    assert stored()[2] == "forwarded from an unknown sender\ntranscript of 3 bytes"


# -- routing ------------------------------------------------------------------


def test_run_once_ingests_full_scenario(bridge: FakeBridge, store: Store, media_dir: Path) -> None:
    worker = _worker(bridge, store, media_dir)
    count = worker.run_once()
    assert count == len(bridge.events) == 13


def test_dod_no_blank_content_text_after_full_ingest(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    """Core invariant: after ingesting the full
    fixture scenario, no row has an empty/NULL content_text.
    """
    worker = _worker(bridge, store, media_dir)
    worker.run_once()

    conn = sqlite3.connect(store.db_path)
    try:
        (count,) = conn.execute(
            "SELECT count(*) FROM messages WHERE content_text = '' OR content_text IS NULL"
        ).fetchone()
    finally:
        conn.close()
    assert count == 0


def test_text_messages_processed_immediately_and_searchable(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    worker = _worker(bridge, store, media_dir)
    worker.run_once()

    msg = store.get_message("evt-001")
    assert msg is not None
    assert msg["modality"] == "text"
    assert msg["content_text"] == "Salut ! Tu es dispo cette semaine ?"
    assert msg["processed"] == 1
    assert store.search("dispo") != []


def test_audio_and_image_persisted_with_placeholder_and_pending(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    worker = _worker(bridge, store, media_dir)
    worker.run_once()

    audio_msg = store.get_message("evt-002")
    assert audio_msg is not None
    assert audio_msg["content_text"] == "[voice note]"
    assert audio_msg["processed"] == 0
    assert audio_msg["media_path"] is not None
    assert Path(audio_msg["media_path"]).read_bytes() == (
        FIXTURES_DIR / "audio" / "fr_meeting.ogg"
    ).read_bytes()

    image_msg = store.get_message("evt-004")
    assert image_msg is not None
    assert image_msg["content_text"] == "[image]"
    assert image_msg["processed"] == 0
    assert Path(image_msg["media_path"]).read_bytes() == (
        FIXTURES_DIR / "images" / "text_rdv.png"
    ).read_bytes()


def test_media_files_and_directory_are_private(
    bridge: FakeBridge, store: Store, tmp_path: Path
) -> None:
    import os
    import stat

    old = os.umask(0o022)
    try:
        media = tmp_path / "new" / "media"
        _worker(bridge, store, media).run_once()
    finally:
        os.umask(old)
    assert stat.S_IMODE(media.stat().st_mode) == 0o700
    files = list(media.iterdir())
    assert files and all(stat.S_IMODE(f.stat().st_mode) == 0o600 for f in files)


def test_media_saved_to_media_dir_keyed_by_event_id(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    worker = _worker(bridge, store, media_dir)
    worker.run_once()
    assert (media_dir / "evt-002").exists()
    assert (media_dir / "evt-004").exists()


def test_chat_upsert_for_every_chat_in_scenario(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    worker = _worker(bridge, store, media_dir)
    worker.run_once()

    chat_ids = {c["chat_id"] for c in store.list_chats()}
    assert chat_ids == {"chat_alice", "chat_bob", "chat_team_ops"}


def test_group_flag_is_carried_from_the_bridge_to_the_chat_row(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    # The send gate's `never_when.is_group` rule reads this flag from the chat
    # row; before it was carried, no ingested chat was ever marked as a group.
    _worker(bridge, store, media_dir).run_once()

    flags = {c["chat_id"]: c["is_group"] for c in store.list_chats()}
    assert flags == {"chat_alice": False, "chat_bob": False, "chat_team_ops": True}


def test_group_rule_fires_on_a_chat_ingested_by_the_real_pipeline(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    # End to end: events -> Worker -> chat row -> SendGate. The auto policy has
    # never_when.is_group and nothing else that could queue this text, so a queue
    # decision can only come from the group flag the worker stored.
    gate_mod = pytest.importorskip("mcp_server.gate")
    _worker(bridge, store, media_dir).run_once()
    auto = {
        "mode": "auto",
        "auto_reply": {"enabled": True, "never_when": {"is_group": True}},
    }
    store.set_policy("chat_team_ops", auto)
    store.set_policy("chat_bob", auto)
    gate = gate_mod.SendGate(store, bridge=bridge)

    group = gate.request_send("chat_team_ops", "ok, see you then")
    direct = gate.request_send("chat_bob", "ok, see you then")

    assert group.status == "queued" and "group chat" in group.reason
    assert direct.status == "sent"
    assert [m["chat_id"] for m in bridge.outbox] == ["chat_bob"]


def test_unknown_group_flag_does_not_overwrite_a_known_one(
    tmp_path: Path, store: Store, media_dir: Path
) -> None:
    store.upsert_chat("chat_x", is_group=True)
    scenario = [
        {
            "id": "evt-flag-1",
            "chat_id": "chat_x",
            "sender_id": "x",
            "ts": 1_700_000_000,
            "direction": "in",
            "modality": "text",
            "text": "hello",
            "media_ref": None,
            "media_meta": {},
        },
    ]
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(scenario), encoding="utf-8")
    _worker(FakeBridge(path), store, media_dir).run_once()

    assert store.get_chat("chat_x")["is_group"] is True  # type: ignore[index]


def test_doc_and_video_routing(tmp_path: Path, store: Store) -> None:
    scenario = [
        {
            "id": "evt-doc-1",
            "chat_id": "chat_x",
            "sender_id": "x",
            "ts": 1_700_000_000,
            "direction": "in",
            "modality": "doc",
            "text": None,
            "media_ref": None,
            "media_meta": {"filename": "rapport.pdf"},
        },
        {
            "id": "evt-video-1",
            "chat_id": "chat_x",
            "sender_id": "x",
            "ts": 1_700_000_060,
            "direction": "in",
            "modality": "video",
            "text": None,
            "media_ref": "clip.mp4",
            "media_meta": {},
        },
    ]
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
    doc_bridge = FakeBridge(scenario_path)
    media_dir = tmp_path / "media"

    worker = Worker(bridge=doc_bridge, store=store, media_dir=media_dir)
    worker.run_once()

    doc_msg = store.get_message("evt-doc-1")
    assert doc_msg is not None
    assert doc_msg["content_text"] == "[attachment: rapport.pdf]"
    assert doc_msg["processed"] == 1

    video_msg = store.get_message("evt-video-1")
    assert video_msg is not None
    assert video_msg["content_text"] == "[attachment: clip.mp4]"
    assert video_msg["processed"] == 1


def test_media_captions_are_searchable_before_and_after_derivation(
    tmp_path: Path, store: Store
) -> None:
    media = {"audio": "alpha", "image": "bravo", "doc": "charlie", "video": "delta"}
    scenario = [
        {
            "id": f"evt-{modality}",
            "chat_id": "chat_x",
            "sender_id": "x",
            "ts": 1_700_000_000 + n,
            "direction": "in",
            "modality": modality,
            "media_ref": "blob" if modality in ("audio", "image") else None,
            "media_meta": {"caption": word},
        }
        for n, (modality, word) in enumerate(media.items())
    ]
    (tmp_path / "blob").write_bytes(b"x")
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(scenario), encoding="utf-8")
    worker = _worker(FakeBridge(path), store, tmp_path / "m", stt=_FakeStt(), vision=_FakeVision())

    worker.run_once()
    assert all(store.search(word) for word in media.values())
    worker.process_pending()
    assert all(store.search(word) for word in media.values())
    assert store.search("description") and store.search("transcript")


# -- cursor resume / idempotent re-ingest --------------------------------------


def test_run_once_twice_does_not_duplicate(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    worker = _worker(bridge, store, media_dir)
    first_count = worker.run_once()
    second_count = worker.run_once()

    assert first_count == 13
    assert second_count == 0

    conn = sqlite3.connect(store.db_path)
    try:
        (total,) = conn.execute("SELECT count(*) FROM messages").fetchone()
    finally:
        conn.close()
    assert total == 13


def test_cursor_value_is_last_event_id(bridge: FakeBridge, store: Store, media_dir: Path) -> None:
    worker = _worker(bridge, store, media_dir)
    worker.run_once()
    assert store.get_cursor(worker.cursor_key) == bridge.events[-1].id


def test_failed_batch_does_not_download_earlier_media_again(
    bridge: FakeBridge, store: Store, media_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One event that fails must not send the cursor back over the ones before it."""
    with_media = [e for e in bridge.events if e.modality in ("audio", "image")]
    bad = with_media[-1]
    download = bridge.download_media
    downloaded: list[str] = []

    def flaky(media_ref: str) -> bytes:
        if media_ref == bad.media_ref:
            raise RuntimeError("too large")
        downloaded.append(media_ref)
        return download(media_ref)

    monkeypatch.setattr(bridge, "download_media", flaky)
    worker = _worker(bridge, store, media_dir)
    for _ in range(3):
        with pytest.raises(RuntimeError):
            worker.run_once()

    assert downloaded == [e.media_ref for e in with_media[:-1]]
    assert store.get_cursor("default") == bridge.events[bridge.events.index(bad) - 1].id


def test_cursor_persists_across_worker_restarts(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    worker1 = _worker(bridge, store, media_dir)
    worker1.run_once()

    # Fresh Worker instance (simulating a process restart), same store/bridge.
    worker2 = _worker(bridge, store, media_dir)
    count = worker2.run_once()
    assert count == 0


def test_ingest_event_is_idempotent_for_duplicate_event_id(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    worker = _worker(bridge, store, media_dir)
    event = bridge.events[0]
    worker._ingest_event(event)
    worker._ingest_event(event)  # simulate replaying an already-seen event

    rows = store.list_messages(event.chat_id, limit=50)
    assert len([m for m in rows if m["id"] == event.id]) == 1


# -- media that cannot be downloaded -------------------------------------------


def _failing_downloads(bridge: FakeBridge, errors: dict[str, Exception]) -> FakeBridge:
    real = bridge.download_media

    def download(media_ref: str) -> bytes:
        if media_ref in errors:
            raise errors[media_ref]
        return real(media_ref)

    bridge.download_media = download  # type: ignore[method-assign]
    return bridge


def test_media_that_can_never_be_downloaded_does_not_stop_ingestion(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    errors = {
        "audio/fr_meeting.ogg": MediaUnavailable("too large", "over the cap"),
        "images/text_rdv.png": MediaUnavailable("no media", "no downloadable media"),
    }
    worker = _worker(_failing_downloads(bridge, errors), store, media_dir, stt=_FakeStt())

    assert worker.run_once() == 13
    worker.process_pending()
    worker.reprocess("audio")
    worker.process_pending()

    audio, image = store.get_message("evt-002"), store.get_message("evt-004")
    assert audio is not None and image is not None
    assert audio["content_text"] == "[voice note: too large]"
    assert image["content_text"] == "[image: no media]"
    assert (audio["processed"], audio["media_path"]) == (1, None)
    assert store.get_cursor(worker.cursor_key) == bridge.events[-1].id


def test_a_temporary_download_error_keeps_the_cursor_on_what_was_stored(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    errors: dict[str, Exception] = {"images/text_rdv.png": ConnectionError("network down")}
    worker = _worker(_failing_downloads(bridge, errors), store, media_dir)

    with pytest.raises(ConnectionError):
        worker.run_once()
    assert store.get_cursor(worker.cursor_key) == "evt-003"
    assert store.get_message("evt-004") is None

    errors.clear()
    assert worker.run_once() == 10


# -- run_forever ----------------------------------------------------------------


def test_run_forever_polls_and_sleeps_in_a_loop(
    bridge: FakeBridge, store: Store, media_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = _worker(bridge, store, media_dir)
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) >= 2:
            raise KeyboardInterrupt

    monkeypatch.setattr("ingest.worker.time.sleep", fake_sleep)

    with pytest.raises(KeyboardInterrupt):
        worker.run_forever(interval=0.01)

    assert sleeps == [0.01, 0.01]


# -- derivation pass (process_pending) -------------------------------------------


def test_process_pending_leaves_rows_pending_without_hooks(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    worker = _worker(bridge, store, media_dir)
    worker.run_once()

    updated = worker.process_pending()
    assert updated == 0

    audio_msg = store.get_message("evt-002")
    assert audio_msg is not None
    assert audio_msg["processed"] == 0
    assert audio_msg["content_text"] == "[voice note]"


def test_process_pending_applies_configured_hooks_and_marks_processed(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    worker = _worker(bridge, store, media_dir, stt=_FakeStt(), vision=_FakeVision())
    worker.run_once()

    audio_count = sum(1 for e in bridge.events if e.modality == "audio")
    image_count = sum(1 for e in bridge.events if e.modality == "image")

    updated = worker.process_pending()
    assert updated == audio_count + image_count

    audio_msg = store.get_message("evt-002")
    assert audio_msg is not None
    assert audio_msg["processed"] == 1
    assert audio_msg["content_text"].startswith("transcript of")
    assert audio_msg["media_meta"]["language"] == "fr"
    assert audio_msg["media_meta"]["confidence"] == 0.9
    # Original transport media_meta is preserved alongside derived fields.
    assert audio_msg["media_meta"]["mime"] == "audio/ogg"

    image_msg = store.get_message("evt-004")
    assert image_msg is not None
    assert image_msg["processed"] == 1
    assert image_msg["content_text"] == "[image] a description\ntext in image: OCR TEXT"
    assert image_msg["media_meta"]["ocr"] == "OCR TEXT"

    # Transcribed/captioned content must be searchable, per the content_text
    # contract (FTS sync trigger fires on UPDATE OF content_text).
    assert store.search("transcript") != []
    assert store.search("description") != []


def test_process_pending_is_idempotent(bridge: FakeBridge, store: Store, media_dir: Path) -> None:
    worker = _worker(bridge, store, media_dir, stt=_FakeStt(), vision=_FakeVision())
    worker.run_once()

    first = worker.process_pending()
    second = worker.process_pending()

    assert first > 0
    assert second == 0


def test_process_pending_can_be_scoped_to_one_modality(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    worker = _worker(bridge, store, media_dir, stt=_FakeStt(), vision=_FakeVision())
    worker.run_once()

    audio_count = sum(1 for e in bridge.events if e.modality == "audio")
    updated = worker.process_pending(modality="audio")
    assert updated == audio_count

    # Images remain pending: process_pending was scoped to audio only.
    image_msg = store.get_message("evt-004")
    assert image_msg is not None
    assert image_msg["processed"] == 0


# -- failures stay on their row ------------------------------------------------


class _ApiError(Exception):
    def __init__(self, status_code: int | None, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class _FailingVision:
    """Raises `error` on its first `failures` calls."""

    def __init__(self, error: Exception, failures: int = 1) -> None:
        self.error, self.failures, self.calls = error, failures, 0

    def caption(self, image_bytes: bytes, context: str) -> Caption:
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error
        return Caption(text="a description")


@pytest.mark.parametrize(
    ("error", "content", "processed"),
    [
        (_ApiError(400, "Could not process image"), "[image: captioning failed]", 1),
        (_ApiError(500, "overloaded"), "[image]", 0),
    ],
)
def test_one_failing_image_does_not_block_the_others(
    bridge: FakeBridge, store: Store, media_dir: Path, error, content, processed
) -> None:
    worker = _worker(bridge, store, media_dir, stt=_FakeStt(), vision=_FailingVision(error))
    worker.run_once()
    worker.process_pending()

    first = store.get_message("evt-004")
    assert first is not None
    assert (first["content_text"], first["processed"]) == (content, processed)
    assert [r["id"] for r in store.list_pending()] == ([] if processed else ["evt-004"])


@pytest.mark.parametrize(
    "error",
    [_ApiError(401, "bad key"), _ApiError(400, "Your credit balance is too low")],
)
def test_an_account_wide_api_error_leaves_images_pending_and_calls_once(
    bridge: FakeBridge, store: Store, media_dir: Path, error
) -> None:
    vision = _FailingVision(error, failures=99)
    worker = _worker(bridge, store, media_dir, stt=_FakeStt(), vision=vision)
    worker.run_once()
    worker.process_pending()

    assert vision.calls == 1
    assert {r["modality"] for r in store.list_pending()} == {"image"}


def test_a_missing_media_file_is_abandoned_without_stopping_the_pass(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    worker = _worker(bridge, store, media_dir, stt=_FakeStt())
    worker.run_once()
    (media_dir / "evt-002").unlink()
    worker.process_pending()

    assert store.get_message("evt-002")["content_text"] == "[voice note: transcription failed]"
    assert store.list_pending(modality="audio") == []


def test_a_capped_image_backlog_does_not_hide_newer_voice_notes(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    for n in range(1000):  # a full `list_pending` page, older than the scenario
        store.upsert_message(
            Message(f"img-{n}", "chat_x", "x", n, "in", "image", "[image]", "/nowhere", None, 0)
        )
    worker = _worker(
        bridge, store, media_dir, stt=_FakeStt(), vision=_FakeVision(), max_caption_images=0
    )
    worker.run_once()

    assert worker.process_pending() > 0
    assert store.list_pending(modality="audio") == []


# -- reprocess / backfill --------------------------------------------------------


def test_reprocess_resets_processed_flag_for_modality(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    worker = _worker(bridge, store, media_dir, stt=_FakeStt(), vision=_FakeVision())
    worker.run_once()
    worker.process_pending()

    audio_count = sum(1 for e in bridge.events if e.modality == "audio")
    reset_count = worker.reprocess("audio")
    assert reset_count == audio_count

    audio_msg = store.get_message("evt-002")
    assert audio_msg is not None
    assert audio_msg["processed"] == 0

    # Image rows are untouched by a reprocess scoped to "audio".
    image_msg = store.get_message("evt-004")
    assert image_msg is not None
    assert image_msg["processed"] == 1

    # Re-running process_pending recomputes the reset modality's content.
    updated = worker.process_pending()
    assert updated == audio_count
    assert store.get_message("evt-002")["processed"] == 1


# -- media that cannot be downloaded ---------------------------------------------


def _telethon_bridge(chats: list, **kwargs: object):
    from shared.fake_telethon import FakeTelegramClient
    from shared.telethon_bridge import TelethonBridge

    client = FakeTelegramClient(chats)
    bridge = TelethonBridge(
        1,
        "h",
        "x",
        client_factory=lambda: client,
        clock=lambda: 1_800_000_000,
        **kwargs,  # type: ignore[arg-type]
    )
    return bridge, client


def _voice(message_id: int, ts: int, size: int):
    from shared.fake_telethon import FakeMessage, file_info

    return FakeMessage(message_id, ts, voice=object(), file=file_info(size=size), payload=b"Ogg")


@pytest.mark.parametrize(
    ("broken", "label"),
    [("too_big", "too large"), ("deleted", "deleted"), ("empty", "no media")],
)
def test_unavailable_media_is_marked_and_does_not_stop_ingestion(
    store: Store, media_dir: Path, broken: str, label: str
) -> None:
    from shared.fake_telethon import FakeChat, FakeMessage

    t0 = 1_800_000_000 - 3600
    voice = _voice(1, t0, size=10**9 if broken == "too_big" else 3)
    bridge, client = _telethon_bridge(
        [FakeChat(42, [voice]), FakeChat(43, [FakeMessage(1, t0 + 10, "later")])],
        max_media_bytes=1000,
    )
    if broken == "deleted":

        async def get_messages(entity, ids):
            return None

        client.get_messages = get_messages
    if broken == "empty":

        async def download_media(message, file=bytes):
            return None

        client.download_media = download_media
    worker = Worker(bridge, store, media_dir=media_dir, stt=_FakeStt())

    assert worker.run_once() == 2

    (row,) = store.list_messages("42")
    assert row["content_text"] == f"[voice note: {label}]"
    assert (row["processed"], row["media_path"]) == (1, None)
    assert [m["content_text"] for m in store.list_messages("43")] == ["later"]
    assert worker.run_once() == 0
    # a backfill has nothing to read for this row and must leave it alone
    assert worker.reprocess("audio") == 0
    assert worker.process_pending() == 0


class _FailsOnSecondDownload(FakeBridge):
    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.downloads: list[str] = []

    def download_media(self, media_ref: str) -> bytes:
        self.downloads.append(media_ref)
        if len(self.downloads) == 2:
            raise ConnectionError("transient")
        return super().download_media(media_ref)


def test_transient_error_keeps_the_progress_made_before_it(store: Store, media_dir: Path) -> None:
    bridge = _FailsOnSecondDownload(SCENARIO_PATH)
    media = [e for e in bridge.events if e.modality in ("audio", "image")]
    worker = _worker(bridge, store, media_dir)

    with pytest.raises(ConnectionError):
        worker.run_once()

    failed_at = bridge.events.index(media[1])
    assert store.get_cursor(worker.cursor_key) == bridge.events[failed_at - 1].id
    assert worker.run_once() == len(bridge.events) - failed_at
    assert bridge.downloads.count(media[0].media_ref) == 1


def test_replayed_event_is_not_downloaded_again(store: Store, media_dir: Path) -> None:
    bridge = _FailsOnSecondDownload(SCENARIO_PATH)
    voice = next(e for e in bridge.events if e.modality == "audio")
    worker = _worker(bridge, store, media_dir)
    worker._ingest_event(voice)
    worker._ingest_event(voice)
    assert bridge.downloads == [voice.media_ref]


# -- rows that fail to derive ------------------------------------------------------


class _RefusedVision:
    """A refused API key: every call raises."""

    def __init__(self) -> None:
        self.calls = 0

    def caption(self, image_bytes: bytes, context: str) -> Caption:
        self.calls += 1
        raise RuntimeError("401 invalid x-api-key")


def test_failing_captions_do_not_stop_voice_notes(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    worker = _worker(bridge, store, media_dir, stt=_FakeStt(), vision=_RefusedVision())
    worker.run_once()

    updated = worker.process_pending()

    audio = sum(1 for e in bridge.events if e.modality == "audio")
    assert updated == audio
    assert store.list_pending("audio") == []
    assert store.list_pending("image") != []  # left for a later pass


def _pending_row(store: Store, media_dir: Path, message_id: str, modality: str, ts: int) -> None:
    path = media_dir / message_id
    path.write_bytes(message_id.encode())
    store.upsert_message(
        Message(
            id=message_id,
            chat_id="c",
            sender_id="s",
            ts=ts,
            direction="in",
            modality=modality,  # type: ignore[arg-type]
            content_text="[image]" if modality == "image" else "[voice note]",
            media_path=str(path),
            processed=0,
        )
    )


class _FailsOnBadStt(_FakeStt):
    def __init__(self) -> None:
        self.bad_calls = 0

    def transcribe(self, audio_bytes: bytes, media_meta: dict) -> Transcript:
        if audio_bytes.startswith(b"bad"):
            self.bad_calls += 1
            raise RuntimeError("cannot decode")
        return super().transcribe(audio_bytes, media_meta)


def test_a_row_that_keeps_failing_is_set_aside_for_a_while(
    bridge: FakeBridge, store: Store, media_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    monkeypatch.setattr("ingest.worker.time.monotonic", lambda: clock[0])
    _pending_row(store, media_dir, "bad", "audio", 1)
    _pending_row(store, media_dir, "good", "audio", 2)
    stt = _FailsOnBadStt()
    worker = _worker(bridge, store, media_dir, stt=stt)

    assert worker.process_pending() == 1
    for _ in range(5):
        assert worker.process_pending() == 0
    assert stt.bad_calls == 3

    clock[0] += 3600
    worker.process_pending()
    assert stt.bad_calls == 4


def test_a_backlog_of_capped_images_does_not_hide_a_voice_note(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    for i in range(1000):
        _pending_row(store, media_dir, f"img-{i}", "image", i)
    _pending_row(store, media_dir, "note", "audio", 5000)
    worker = _worker(
        bridge, store, media_dir, stt=_FakeStt(), vision=_FakeVision(), max_caption_images=0
    )

    assert worker.process_pending() == 1
    assert store.get_message("note")["processed"] == 1  # type: ignore[index]


def test_one_pass_is_bounded(bridge: FakeBridge, store: Store, media_dir: Path) -> None:
    for i in range(60):
        _pending_row(store, media_dir, f"note-{i}", "audio", i)
    worker = _worker(bridge, store, media_dir, stt=_FakeStt())

    assert worker.process_pending() == 50
    assert worker.process_pending() == 10


def test_a_pass_stops_starting_rows_once_its_time_is_spent(
    bridge: FakeBridge, store: Store, media_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    monkeypatch.setattr("ingest.worker.time.monotonic", lambda: clock[0])

    class SlowStt(_FakeStt):
        def transcribe(self, audio_bytes: bytes, media_meta: dict) -> Transcript:
            clock[0] += 40  # seconds of work
            return super().transcribe(audio_bytes, media_meta)

    class SlowVision(_FakeVision):
        def caption(self, image_bytes: bytes, context: str) -> Caption:
            clock[0] += 40
            return super().caption(image_bytes, context)

    for i in range(3):
        _pending_row(store, media_dir, f"note-{i}", "audio", i)
        _pending_row(store, media_dir, f"img-{i}", "image", i)
    worker = _worker(bridge, store, media_dir, stt=SlowStt(), vision=SlowVision())

    # Each kind has its own budget: the voice notes do not use up that of the images.
    assert worker.process_pending() == 4
    assert [row["id"] for row in store.list_pending()] == ["note-2", "img-2"]
    assert worker.process_pending() == 2
    assert store.list_pending() == []


def test_a_pass_takes_one_row_even_when_that_row_outlasts_its_time(
    bridge: FakeBridge, store: Store, media_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    monkeypatch.setattr("ingest.worker.time.monotonic", lambda: clock[0])

    class VerySlowStt(_FakeStt):
        def transcribe(self, audio_bytes: bytes, media_meta: dict) -> Transcript:
            clock[0] += 500
            return super().transcribe(audio_bytes, media_meta)

    for i in range(3):
        _pending_row(store, media_dir, f"note-{i}", "audio", i)
    worker = _worker(bridge, store, media_dir, stt=VerySlowStt())

    assert [worker.process_pending() for _ in range(4)] == [1, 1, 1, 0]


def _telegram_bridge(client, **kwargs):
    from shared.telethon_bridge import TelethonBridge

    return TelethonBridge(
        1, "h", "unused", client_factory=lambda: client, clock=lambda: 1_800_000_000, **kwargs
    )


def test_oversized_voice_note_does_not_stop_ingestion(store: Store, media_dir: Path) -> None:
    pytest.importorskip("telethon")
    from shared.fake_telethon import FakeChat, FakeMessage, FakeTelegramClient, file_info

    t0 = 1_800_000_000 - 3600
    huge = FakeMessage(2, t0 + 10, voice=object(), file=file_info(size=10**9))
    client = FakeTelegramClient(
        [
            FakeChat(7, [FakeMessage(1, t0, "one"), huge, FakeMessage(3, t0 + 20, "two")]),
            FakeChat(42, [FakeMessage(1, t0 + 30, "unrelated")]),
        ]
    )
    worker = _worker(_telegram_bridge(client), store, media_dir, stt=_FakeStt())  # type: ignore[arg-type]

    assert worker.run_once() == 4
    assert worker.run_once() == 0
    worker.reprocess("audio")  # a row with no media must not be queued again
    assert worker.process_pending() == 0

    rows = {r["content_text"]: r for r in store.list_messages("7", limit=10)}
    assert set(rows) == {"one", "[voice note: too large]", "two"}
    assert rows["[voice note: too large]"]["processed"] == 1
    assert rows["[voice note: too large]"]["media_path"] is None
    assert [r["content_text"] for r in store.list_messages("42", limit=10)] == ["unrelated"]


def test_a_failing_event_does_not_rewind_the_cursor(
    bridge: FakeBridge, store: Store, media_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def offline(media_ref: str) -> bytes:
        raise ConnectionError("offline")

    monkeypatch.setattr(bridge, "download_media", offline)
    worker = _worker(bridge, store, media_dir)
    first_media = next(i for i, e in enumerate(bridge.events) if e.modality == "audio")

    with pytest.raises(ConnectionError):
        worker.run_once()

    assert store.get_cursor(worker.cursor_key) == bridge.events[first_media - 1].id


class _RaisingVision:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def caption(self, image_bytes: bytes, context: str) -> Caption:
        raise self.error


@pytest.mark.parametrize(
    ("error", "stored_as_failed"),
    [
        (_ApiError(400, "Could not process image"), True),
        (_ApiError(400, "Your credit balance is too low"), False),
        (_ApiError(529, "Overloaded"), False),
    ],
)
def test_a_failing_row_does_not_stop_the_newer_ones(
    bridge: FakeBridge, store: Store, media_dir: Path, error: Exception, stored_as_failed: bool
) -> None:
    worker = _worker(bridge, store, media_dir, stt=_FakeStt(), vision=_RaisingVision(error))
    worker.run_once()

    worker.process_pending()

    pending = {r["modality"] for r in store.list_pending()}
    assert "audio" not in pending  # every voice note was still transcribed
    image = store.get_message("evt-004")
    assert image is not None
    if stored_as_failed:
        assert (image["content_text"], image["processed"]) == ("[image: captioning failed]", 1)
    else:
        assert (image["content_text"], image["processed"]) == ("[image]", 0)


def test_a_missing_media_file_is_marked_failed_and_the_rest_goes_on(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    worker = _worker(bridge, store, media_dir, stt=_FakeStt(), vision=_FakeVision())
    worker.run_once()
    (media_dir / "evt-002").unlink()  # the oldest pending row

    worker.process_pending()

    assert store.list_pending() == []
    gone = store.get_message("evt-002")
    assert gone is not None and gone["content_text"] == "[voice note: transcription failed]"


def test_one_failing_caption_does_not_block_the_other_rows(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    class FailsOnce(_FakeVision):
        calls = 0

        def caption(self, image_bytes: bytes, context: str) -> Caption:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("rejected image")
            return super().caption(image_bytes, context)

    worker = _worker(bridge, store, media_dir, stt=_FakeStt(), vision=FailsOnce())
    worker.run_once()
    derived = [e for e in bridge.events if e.modality in ("audio", "image")]

    assert worker.process_pending() == len(derived) - 1
    left = store.list_pending()
    assert [row["modality"] for row in left] == ["image"]
    assert worker.process_pending() == 1  # the failed row is retried on the next pass


def test_a_hook_that_always_fails_costs_a_few_calls_per_pass(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    class AlwaysFails(_FakeVision):
        seen: list[bytes] = []

        def caption(self, image_bytes: bytes, context: str) -> Caption:
            self.seen.append(image_bytes)
            raise RuntimeError("no credit")

    for n in range(5):
        path = media_dir / f"img-{n}"
        path.write_bytes(str(n).encode())
        store.upsert_message(
            Message(
                id=f"img-{n}",
                chat_id="chat-1",
                sender_id="peer",
                ts=n,
                direction="in",
                modality="image",
                content_text="[image]",
                media_path=str(path),
            )
        )
    vision = AlwaysFails()
    worker = _worker(bridge, store, media_dir, vision=vision)

    worker.process_pending()
    assert vision.seen == [b"0", b"1", b"2"]
    worker.process_pending()  # the untried rows go first, then the oldest failure
    assert vision.seen[3:] == [b"3", b"4", b"0"]


@pytest.mark.parametrize(
    ("modality", "media_ref"),
    [
        ("image", "images/text_rdv.png"),
        ("audio", "audio/fr_meeting.ogg"),
        ("doc", None),
        ("video", None),
    ],
)
def test_sender_caption_is_searchable_before_and_after_derivation(
    tmp_path: Path, store: Store, media_dir: Path, modality: str, media_ref: str | None
) -> None:
    event = {
        "id": "evt-cap-1",
        "chat_id": "chat_x",
        "sender_id": "x",
        "ts": 1_700_000_000,
        "direction": "in",
        "modality": modality,
        "text": None,
        "media_ref": media_ref,
        "media_meta": {"caption": "quittance pour mars"},
    }
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps([event]), encoding="utf-8")
    bridge = FakeBridge(path, fixtures_dir=FIXTURES_DIR)
    worker = _worker(bridge, store, media_dir, stt=_FakeStt(), vision=_FakeVision())

    worker.run_once()
    assert [r["id"] for r in store.search("quittance")] == ["evt-cap-1"]

    worker.process_pending()
    assert [r["id"] for r in store.search("quittance")] == ["evt-cap-1"]
    assert "sender caption: quittance pour mars" in store.get_message("evt-cap-1")["content_text"]


class _NoFileBridge(FakeBridge):
    """Every download fails with `error`; polling is the ordinary replay."""

    def __init__(self, scenario_path: Path, error: Exception) -> None:
        super().__init__(scenario_path)
        self.error = error

    def download_media(self, media_ref: str) -> bytes:
        raise self.error


def test_undownloadable_media_does_not_hold_the_cursor(store: Store, media_dir: Path) -> None:
    bridge = _NoFileBridge(SCENARIO_PATH, MediaUnavailable("not downloaded"))
    worker = _worker(bridge, store, media_dir, stt=_FakeStt(), vision=_FakeVision())

    assert worker.run_once() == len(bridge.events)
    assert worker.process_pending() == 0

    assert store.get_cursor(worker.cursor_key) == bridge.events[-1].id
    assert all(store.get_message(e.id) is not None for e in bridge.events)
    audio = store.get_message("evt-002")
    assert audio["content_text"] == "[voice note: not downloaded]"
    assert audio["processed"] == 1 and audio["media_path"] is None
    assert store.get_message("evt-004")["content_text"] == "[image: not downloaded]"

    # Nothing to derive from, so a backfill leaves the row alone.
    assert worker.reprocess("audio") == 0
    assert worker.process_pending() == 0


def test_transport_error_on_download_still_holds_the_cursor(
    store: Store, media_dir: Path
) -> None:
    bridge = _NoFileBridge(SCENARIO_PATH, ConnectionError("network down"))
    worker = _worker(bridge, store, media_dir)

    with pytest.raises(ConnectionError):
        worker.run_once()
    # saved up to the last stored event, never past the one that failed
    assert store.get_cursor(worker.cursor_key) == bridge.events[0].id
    assert store.get_message(bridge.events[1].id) is None


@pytest.mark.parametrize("modality", ["audio", "image", "doc", "video"])
def test_the_senders_caption_reaches_content_text_and_search(
    store: Store, tmp_path: Path, modality: str
) -> None:
    (tmp_path / "blob").write_bytes(b"not really media")
    event = {
        "id": "evt-c",
        "chat_id": "chat_alice",
        "sender_id": "alice",
        "ts": 1751871600,
        "direction": "in",
        "modality": modality,
        "media_ref": "blob",
        "media_meta": {"caption": "meeting moved, bring the passport"},
    }
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps([event]), encoding="utf-8")
    worker = _worker(
        FakeBridge(scenario), store, tmp_path / "media", stt=_FakeStt(), vision=_FakeVision()
    )
    worker.run_once()
    assert store.search("passport"), "searchable before any derivation pass"

    worker.process_pending()

    content = store.get_message("evt-c")["content_text"]
    assert "\nsender caption: meeting moved, bring the passport" in content, content
    assert store.search("passport")


def test_a_row_that_always_fails_does_not_block_the_rows_after_it(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    class _BrokenVision:
        def caption(self, image_bytes: bytes, context: str) -> Caption:
            raise RuntimeError("400 from the API")

    worker = _worker(bridge, store, media_dir, stt=_FakeStt(), vision=_BrokenVision())
    worker.run_once()

    updated = worker.process_pending()

    assert updated == sum(1 for e in bridge.events if e.modality == "audio")
    assert store.get_message("evt-004")["processed"] == 0
    assert store.get_message("evt-005")["processed"] == 1  # the voice note queued behind it


@pytest.mark.parametrize(("status", "calls"), [(None, 3), (401, 1), (529, 3), (400, 5)])
def test_an_outage_stops_a_pass_early_but_rejected_rows_are_all_tried(
    bridge: FakeBridge, store: Store, media_dir: Path, status: int | None, calls: int
) -> None:
    class _FailingVision:
        calls = 0

        def caption(self, image_bytes: bytes, context: str) -> Caption:
            self.calls += 1
            raise _ApiError(status, f"status {status}")

    blob = media_dir.parent / "blob"
    blob.write_bytes(b"not really media")
    for i, modality in enumerate(["image"] * 5 + ["audio"]):
        store.upsert_message(
            Message(
                id=f"p{i}",
                chat_id="chat_alice",
                sender_id="alice",
                ts=1751871600 + i,
                direction="in",
                modality=modality,
                content_text="[pending]",
                media_path=str(blob),
            )
        )
    vision = _FailingVision()
    worker = _worker(bridge, store, media_dir, stt=_FakeStt(), vision=vision)

    assert worker.process_pending() == 1  # the voice note behind the images
    assert vision.calls == calls


def test_an_over_cap_voice_note_does_not_stop_ingestion(store: Store, media_dir: Path) -> None:
    now = 1_800_000_000
    note = FakeMessage(2, now - 20, voice=object(), file=file_info(size=10**9), payload=b"x")
    chats = [
        FakeChat(42, [FakeMessage(1, now - 30, "before"), note]),
        FakeChat(43, [FakeMessage(1, now - 10, "after")]),
    ]
    client = FakeTelegramClient(chats)
    bridge = TelethonBridge(
        1,
        "hash",
        "unused.session",
        client_factory=lambda: client,
        clock=lambda: now,
        max_media_bytes=1000,
    )
    worker = Worker(bridge, store, media_dir=media_dir, stt=_FakeStt())

    assert worker.run_once() == 3
    assert worker.run_once() == 0  # the cursor moved past the note
    row = store.list_messages("42", limit=10)[0]
    assert (row["content_text"], row["processed"]) == ("[voice note: too large]", 1)

    worker.reprocess("audio")  # no media on disk: nothing to recompute, and no error
    assert worker.process_pending() == 0
    assert store.get_message(row["id"])["content_text"] == "[voice note: too large]"


def test_a_failing_row_does_not_block_the_rows_behind_it(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    class RefusingClient:
        @property
        def messages(self) -> RefusingClient:
            return self

        def create(self, **kwargs: object) -> None:
            raise RuntimeError("request refused")

    worker = _worker(
        bridge, store, media_dir, stt=_FakeStt(), vision=ClaudeVision(client=RefusingClient())
    )
    worker.run_once()
    audio = [e for e in bridge.events if e.modality == "audio"]
    images = [e for e in bridge.events if e.modality == "image"]
    assert images[0].ts < audio[-1].ts  # a voice note is queued behind a refused image

    assert worker.process_pending() == len(audio)
    pending = store.list_pending()
    assert [row["id"] for row in pending] == [e.id for e in images]
    assert all(row["content_text"] == "[image]" for row in pending)  # no made-up caption


def test_a_hook_that_keeps_failing_is_not_called_for_every_pending_row(
    bridge: FakeBridge, store: Store, media_dir: Path
) -> None:
    store.upsert_chat("c", is_group=False)
    for i in range(5):
        path = media_dir / f"img-{i}"
        path.write_bytes(str(i).encode())
        store.upsert_message(
            Message(
                id=f"img-{i}",
                chat_id="c",
                sender_id="s",
                ts=i,
                direction="in",
                modality="image",
                content_text="[image]",
                media_path=str(path),
                processed=0,
            )
        )
    calls: list[bytes] = []

    class RefusesAllButTheLast:
        def caption(self, image_bytes: bytes, context: str) -> Caption:
            calls.append(image_bytes)
            if image_bytes != b"4":
                raise RuntimeError("refused")
            return Caption(text="a caption")

    worker = _worker(bridge, store, media_dir, vision=RefusesAllButTheLast())

    assert worker.process_pending() == 0
    assert calls == [b"0", b"1", b"2"]  # gave up after three in a row

    calls.clear()
    assert worker.process_pending() == 1
    assert calls == [b"3", b"4", b"0", b"1", b"2"]  # untried rows first


# -- a second pass that fails does not cost the text of the first one ------------------


class _OneStt:
    def __init__(self, result: Transcript) -> None:
        self.result = result

    def transcribe(self, audio_bytes: bytes, media_meta: dict) -> Transcript:
        return self.result


class _OneVision:
    def __init__(self, result: Caption) -> None:
        self.result = result

    def caption(self, image_bytes: bytes, context: str) -> Caption:
        return self.result


def _derive(store: Store, media_dir: Path, hook: object) -> tuple[Worker, str]:
    name = "stt" if isinstance(hook, _OneStt) else "vision"
    worker = Worker(None, store, media_dir=media_dir, **{name: hook})  # type: ignore[arg-type]
    assert worker.process_pending() == 1
    row = store.get_message("m1")
    assert row is not None and row["processed"] == 1
    return worker, row["content_text"]


@pytest.mark.parametrize(
    ("modality", "good", "failed", "kept"),
    [
        (
            "audio",
            _OneStt(Transcript("meet at the station")),
            _OneStt(Transcript(STT_FAILURE_TEXT)),
            "meet at the station",
        ),
        (
            "image",
            _OneVision(Caption("a door")),
            _OneVision(Caption(VISION_FAILURE_TEXT)),
            "[image] a door",
        ),
        (
            "image",
            _OneVision(Caption("a door")),
            _OneVision(Caption(f"{VISION_FAILURE_TEXT} (truncated)")),
            "[image] a door",
        ),
    ],
)
def test_a_failed_reprocess_keeps_the_earlier_text(
    store: Store, media_dir: Path, modality: str, good: object, failed: object, kept: str
) -> None:
    _pending_row(store, media_dir, "m1", modality, 1)
    worker, text = _derive(store, media_dir, good)
    assert text == kept

    worker.reprocess(modality)  # type: ignore[arg-type]
    worker, text = _derive(store, media_dir, failed)

    assert text == kept
    assert store.list_pending() == []
    assert worker._captioned_count == (1 if modality == "image" else 0)  # the call still counts


@pytest.mark.parametrize(
    ("modality", "failed", "good", "before", "after"),
    [
        (
            "audio",
            _OneStt(Transcript(STT_FAILURE_TEXT)),
            _OneStt(Transcript("hello")),
            STT_FAILURE_TEXT,
            "hello",
        ),
        (
            "image",
            _OneVision(Caption(VISION_FAILURE_TEXT)),
            _OneVision(Caption("a door")),
            f"[image] {VISION_FAILURE_TEXT}",
            "[image] a door",
        ),
    ],
)
def test_a_first_failure_is_stored_and_a_later_success_replaces_it(
    store: Store,
    media_dir: Path,
    modality: str,
    failed: object,
    good: object,
    before: str,
    after: str,
) -> None:
    _pending_row(store, media_dir, "m1", modality, 1)
    assert _derive(store, media_dir, failed)[1] == before
    for hook, expected in ((failed, before), (good, after)):
        store.reset_processed(modality)  # type: ignore[arg-type]
        assert _derive(store, media_dir, hook)[1] == expected


@pytest.mark.parametrize(
    ("modality", "first", "second", "gone"),
    [
        ("audio", _OneStt(Transcript("oui", "fr", 0.9, 3.0)), _OneStt(Transcript("yes")), "fr"),
        ("image", _OneVision(Caption("a sign", "EXIT 42")), _OneVision(Caption("a door")), "42"),
    ],
)
def test_a_new_pass_leaves_no_metadata_of_the_old_one(
    store: Store, media_dir: Path, modality: str, first: object, second: object, gone: str
) -> None:
    transport = {"mime": "x/y", "duration_s": 3, "caption": "look"}
    path = media_dir / "m1"
    path.write_bytes(b"data")
    store.upsert_message(
        Message(
            id="m1",
            chat_id="c",
            sender_id="s",
            ts=1,
            direction="in",
            modality=modality,  # type: ignore[arg-type]
            content_text=f"[{'image' if modality == 'image' else 'voice note'}]",
            media_path=str(path),
            media_meta=transport,
            processed=0,
        )
    )
    _derive(store, media_dir, first)
    assert gone in str(store.get_message("m1"))

    store.reset_processed(modality)  # type: ignore[arg-type]
    _derive(store, media_dir, second)

    row = store.get_message("m1")
    assert row is not None and gone not in str(row)
    assert row["media_meta"] == {**transport, "kind": modality}
