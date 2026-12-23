"""The `python -m ingest` poll loop survives transport errors and rate limits."""

from __future__ import annotations

import pytest
from shared.store import Store
from shared.telethon_bridge import BridgeRateLimited

from ingest.__main__ import cursor_key_for, main, run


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

    assert main() == 0

    (worker,) = workers
    assert worker.store.get_cursor(worker.cursor_key) is None
