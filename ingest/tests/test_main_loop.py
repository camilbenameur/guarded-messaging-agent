"""The `python -m ingest` poll loop survives transport errors and rate limits."""

from __future__ import annotations

from pathlib import Path

import pytest
from shared.store import Store
from shared.telethon_bridge import BridgeRateLimited

import ingest.__main__ as entry
from ingest.__main__ import run

SCENARIO = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "scenario.json"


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
        assert entry.main() == 0
        return built[-1]

    return _start


def test_a_fake_cursor_is_not_handed_to_telegram(start, tmp_path):
    start("fake").run_once()
    worker = start("telegram")  # never polled here: that would go to the network
    assert worker.store.get_cursor(worker.cursor_key) is None


@pytest.mark.parametrize(
    ("kind", "cursor"), [("fake", "evt-013"), ("telegram", "tg.1700000000.42.7")]
)
def test_the_old_single_cursor_is_taken_over_by_the_bridge_that_wrote_it(
    start, tmp_path, kind, cursor
):
    Store(tmp_path / "messages.db").set_cursor("default", cursor)
    worker = start(kind)
    assert worker.cursor_key == kind
    assert worker.store.get_cursor(kind) == cursor
