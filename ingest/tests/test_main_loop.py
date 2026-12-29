"""The `python -m ingest` poll loop survives transport errors and rate limits."""

from __future__ import annotations

from pathlib import Path

import pytest
from shared.store import (
    Message,
    Store,
)
from shared.telethon_bridge import BridgeRateLimited

import ingest.__main__ as entry
from ingest.__main__ import cursor_key_for, main, run
from ingest.worker import Transcript, Worker


class FlakyWorker:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.pending_runs = 0

    def run_once(self):
        out = self.outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    def process_pending(self):
        self.pending_runs += 1


def test_loop_backs_off_and_keeps_going():
    worker = FlakyWorker([BridgeRateLimited(300), RuntimeError("network"), 2])
    sleeps: list[float] = []
    run(worker, 30, sleep=sleeps.append, max_loops=3)
    assert sleeps == [300, 60.0, 30]
    assert worker.pending_runs == 1  # only the successful tick derives text


# -- one cursor per bridge ----------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "stored", "key", "resumes_at"),
    [
        ({"BRIDGE": "telegram"}, None, "telegram", None),
        ({"BRIDGE": "telegram"}, "evt-013", "telegram", None),  # left by the fake bridge
        ({"BRIDGE": "telegram"}, "tg.5.42.1", "telegram", "tg.5.42.1"),  # upgrade
        ({"BRIDGE_SCENARIO": "s.json"}, "tg.5.42.1", "fake:s.json", None),
    ],
)
def test_each_bridge_has_its_own_cursor(tmp_path, env, stored, key, resumes_at):
    store = Store(tmp_path / "m.db")
    if stored is not None:
        store.set_cursor("default", stored)

    assert cursor_key_for(env, store) == key
    assert store.get_cursor(key) == resumes_at


def test_telegram_after_the_fake_quickstart_ingests(tmp_path, monkeypatch):
    """`python -m ingest` with BRIDGE=telegram on a store the fake bridge used."""
    store_path = tmp_path / "m.db"
    Store(store_path).set_cursor("default", "evt-013")
    for name, value in {
        "BRIDGE": "telegram",
        "TELEGRAM_API_ID": "1",
        "TELEGRAM_API_HASH": "h",
        "STORE_DB_PATH": str(store_path),
        "MEDIA_DIR": str(tmp_path / "media"),
    }.items():
        monkeypatch.setenv(name, value)
    workers = []
    monkeypatch.setattr("ingest.__main__.run", lambda worker, interval: workers.append(worker))

    assert main([]) == 0

    (worker,) = workers
    assert worker.store.get_cursor(worker.cursor_key) is None


SCENARIO = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "scenario.json"


@pytest.fixture
def start(tmp_path, monkeypatch):
    """Run `main()` up to the poll loop and hand back the worker it built."""
    for name in ("ANTHROPIC_API_KEY", "MAX_CAPTION_IMAGES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("STORE_DB_PATH", str(tmp_path / "messages.db"))
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setenv("BRIDGE_SCENARIO", str(SCENARIO))
    monkeypatch.setenv("TELEGRAM_API_ID", "1")
    monkeypatch.setenv("TELEGRAM_API_HASH", "h")
    built = []
    monkeypatch.setattr(entry, "run", lambda worker, interval: built.append(worker))

    def _start(kind):
        monkeypatch.setenv("BRIDGE", kind)
        assert entry.main([]) == 0
        return built[-1]

    return _start


def test_a_fake_cursor_is_not_handed_to_telegram(start, tmp_path):
    start("fake").run_once()
    worker = start("telegram")  # never polled here: that would go to the network
    assert worker.store.get_cursor(worker.cursor_key) is None


def test_the_old_single_cursor_is_taken_over_by_telegram(start, tmp_path):
    Store(tmp_path / "messages.db").set_cursor("default", "tg.1700000000.42.7")
    worker = start("telegram")
    assert worker.cursor_key == "telegram"
    assert worker.store.get_cursor("telegram") == "tg.1700000000.42.7"


@pytest.mark.parametrize(
    ("saved", "resumes_from"),
    [("evt-013", None), ("tg.1800000000.42.7", "tg.1800000000.42.7")],
)
def test_telegram_ignores_the_fake_bridge_cursor_but_keeps_its_own(
    tmp_path, monkeypatch, saved, resumes_from
):
    db = tmp_path / "messages.db"
    Store(db).set_cursor("default", saved)
    env = {
        "BRIDGE": "telegram",
        "TELEGRAM_API_ID": "1",
        "TELEGRAM_API_HASH": "h",
        "STORE_DB_PATH": str(db),
        "MEDIA_DIR": str(tmp_path / "media"),
        "ANTHROPIC_API_KEY": "",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    workers = []
    monkeypatch.setattr("ingest.__main__.run", lambda worker, interval: workers.append(worker))

    assert main([]) == 0

    [worker] = workers
    assert worker.store.get_cursor(worker.cursor_key) == resumes_from


def test_reprocess_marks_rows_pending_without_a_bridge(tmp_path, monkeypatch, capsys):
    db = tmp_path / "m.db"
    store = Store(db)
    store.upsert_message(
        Message(
            id="a1",
            chat_id="c",
            sender_id="s",
            ts=1,
            direction="in",
            modality="audio",
            content_text="[voice note: transcription failed]",
            media_path=str(tmp_path / "a1"),
            processed=1,
        )
    )
    monkeypatch.setenv("STORE_DB_PATH", str(db))
    monkeypatch.delenv("BRIDGE", raising=False)
    monkeypatch.delenv("BRIDGE_SCENARIO", raising=False)
    assert main(["--reprocess", "audio"]) == 0
    assert [row["id"] for row in store.list_pending()] == ["a1"]
    assert "1 audio" in capsys.readouterr().out


class EchoSTT:
    def transcribe(self, audio_bytes, media_meta):
        return Transcript(text=audio_bytes.decode())


def test_a_deleted_media_file_does_not_block_the_rows_after_it(tmp_path):
    store = Store(tmp_path / "m.db")
    kept = tmp_path / "a2"
    kept.write_bytes(b"new transcript")
    for row_id, ts, path in (("a1", 1, tmp_path / "gone"), ("a2", 2, kept)):
        store.upsert_message(
            Message(
                id=row_id,
                chat_id="c",
                sender_id="s",
                ts=ts,
                direction="in",
                modality="audio",
                content_text="old transcript",
                media_path=str(path),
                processed=0,
            )
        )
    worker = Worker(None, store, stt=EchoSTT(), media_dir=tmp_path / "media")
    assert worker.process_pending() == 2
    assert store.get_message("a1")["content_text"] == "old transcript"
    assert store.get_message("a2")["content_text"] == "new transcript"
    assert store.list_pending() == []


@pytest.mark.parametrize("cap", ["1,000", "1k"])
def test_an_unreadable_caption_cap_stops_the_worker(start, monkeypatch, capsys, cap):
    """It used to lift the cap, so every image went to the paid API."""
    monkeypatch.setenv("BRIDGE", "fake")
    monkeypatch.setenv("MAX_CAPTION_IMAGES", cap)
    assert entry.main([]) == 2
    err = capsys.readouterr().err
    assert err.startswith("error: MAX_CAPTION_IMAGES must be a whole number") and cap in err
