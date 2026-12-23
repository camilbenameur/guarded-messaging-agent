"""The `python -m ingest` poll loop survives transport errors and rate limits."""

from __future__ import annotations

from shared.store import Message, Store
from shared.telethon_bridge import BridgeRateLimited

from ingest.__main__ import main, run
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
    assert worker.process_pending() == 1
    assert store.get_message("a1")["content_text"] == "old transcript"
    assert store.get_message("a2")["content_text"] == "new transcript"
    assert store.list_pending() == []
