"""The `python -m ingest` poll loop survives transport errors and rate limits."""

from __future__ import annotations

from shared.store import Message, Store
from shared.telethon_bridge import BridgeRateLimited

from ingest.__main__ import main, run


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
