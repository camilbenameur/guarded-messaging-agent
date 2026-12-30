"""Long-running ingest worker: `python -m ingest`.

Bridge from `BRIDGE` (`fake` + `BRIDGE_SCENARIO`, or `telegram`), store from
`STORE_DB_PATH`, media under `MEDIA_DIR` (default `/media`). Voice notes go
through local faster-whisper; images through Claude vision when
`ANTHROPIC_API_KEY` is set, a deterministic mock otherwise.
`INGEST_INTERVAL` (seconds, default 30) is the poll period. Each bridge keeps
its own cursor, so switching bridges on one store is safe. `.env` in the current
directory is read, without overriding the environment (in Docker, Compose passes
it); outside Docker, set `STORE_DB_PATH` and `MEDIA_DIR` to paths you can write.

`python -m ingest --reprocess audio` (or `image`) marks every stored row of
that modality pending again and exits; the worker derives its text again over its
next polls.
"""

from __future__ import annotations

import argparse
import logging
import os
import sqlite3
import sys
import time
from collections.abc import Mapping

from shared.bridge_factory import BridgeConfigError, bridge_kind, build_bridge
from shared.env_file import load_dotenv
from shared.store import DEFAULT_DB_PATH, Store

from ingest.worker import DEFAULT_CURSOR_KEY, DEFAULT_MEDIA_DIR, ConfigError, Worker

logger = logging.getLogger("ingest")


def cursor_key_for(env: Mapping[str, str], store: Store) -> str:
    """The cursor key of the configured bridge: an id from one bridge means
    nothing to another, and `poll` rejects it on every tick.
    """
    if bridge_kind(env) == "fake":
        return f"fake:{env.get('BRIDGE_SCENARIO')}"
    if store.get_cursor("telegram") is None:
        # Carry over the cursor of a store written before keys were per bridge.
        old = store.get_cursor(DEFAULT_CURSOR_KEY)
        if old is not None and old.startswith("tg."):
            store.set_cursor("telegram", old)
    return "telegram"


def run(worker: Worker, interval: float, *, sleep=time.sleep, max_loops: int | None = None) -> None:
    """Poll forever. A transport error (flood wait, network, expired session)
    never kills the loop and never moves the cursor past an event that was not
    stored; it backs off and retries.
    """
    from shared.telethon_bridge import BridgeRateLimited

    loops = 0
    while max_loops is None or loops < max_loops:
        loops += 1
        delay = interval
        try:
            n = worker.run_once()
            worker.process_pending()
            logger.info("ingest.tick ingested=%s", n)
        except BridgeRateLimited as exc:
            delay = max(interval, exc.retry_after)
            logger.warning("ingest.rate_limited retry_in=%.0fs", delay)
        except Exception:
            logger.exception("ingest.tick_failed")
            delay = max(interval, 60.0)
        sleep(delay)


def _open_store() -> Store:
    path = os.environ.get("STORE_DB_PATH") or DEFAULT_DB_PATH
    try:
        return Store(path)
    except (OSError, sqlite3.OperationalError) as exc:
        raise ConfigError(
            f"cannot open the store at {path}: {exc}. Fix: set STORE_DB_PATH to a database "
            "you can write (./data/store/messages.db for a run outside Docker)."
        ) from exc


def _media_dir() -> str:
    path = os.environ.get("MEDIA_DIR") or DEFAULT_MEDIA_DIR
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        if not os.access(path, os.W_OK | os.X_OK):
            raise PermissionError("it is not writable")
    except OSError as exc:
        raise ConfigError(
            f"cannot use the media folder {path}: {exc}. Fix: set MEDIA_DIR to a folder "
            "you can write (./data/media for a run outside Docker)."
        ) from exc
    return path


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    try:
        return _main(argv)
    except (BridgeConfigError, ConfigError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _main(argv: list[str] | None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ingest", description="Run the ingest worker.")
    parser.add_argument(
        "--reprocess",
        choices=("audio", "image"),
        help="mark every stored message of this kind pending again, then exit",
    )
    args = parser.parse_args(argv)
    if args.reprocess:
        store = _open_store()
        count = store.reset_processed(args.reprocess)
        print(
            f"{count} {args.reprocess} message(s) marked pending; "
            "the ingest worker processes them over its next polls."
        )
        return 0
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    bridge = build_bridge()
    if bridge is None:
        raise ConfigError(
            "set BRIDGE=telegram, or BRIDGE=fake with BRIDGE_SCENARIO=<scenario.json>."
        )

    from ingest.stt import WhisperSTT
    from ingest.vision import ClaudeVision, MockVision

    vision = ClaudeVision() if os.environ.get("ANTHROPIC_API_KEY") else MockVision()
    store = _open_store()
    worker = Worker(
        bridge,
        store,
        stt=WhisperSTT(),
        vision=vision,
        media_dir=_media_dir(),
        cursor_key=cursor_key_for(os.environ, store),
    )
    run(worker, float(os.environ.get("INGEST_INTERVAL") or 30))
    return 0


if __name__ == "__main__":
    sys.exit(main())
