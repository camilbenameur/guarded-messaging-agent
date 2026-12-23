"""The `python -m ingest` poll loop survives transport errors and rate limits."""

from __future__ import annotations

import pytest
from shared.store import Store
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

    assert main() == 0

    [worker] = workers
    assert worker.store.get_cursor(worker.cursor_key) == resumes_from
