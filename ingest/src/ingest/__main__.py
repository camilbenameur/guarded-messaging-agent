"""Long-running ingest worker: `python -m ingest`.

Bridge from `BRIDGE` (`fake` + `BRIDGE_SCENARIO`, or `telegram`), store from
`STORE_DB_PATH`, media under `MEDIA_DIR` (default `/media`). Voice notes go
through local faster-whisper; images through Claude vision when
`ANTHROPIC_API_KEY` is set, a deterministic mock otherwise.
`INGEST_INTERVAL` (seconds, default 30) is the poll period. Each bridge keeps
its own cursor, so switching bridges on one store is safe.

`python -m ingest --reprocess audio` (or `image`) marks every stored row of
that modality pending again and exits; the worker derives its text again on its
next poll.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from collections.abc import Mapping

from shared.bridge_factory import BridgeConfigError, bridge_kind, build_bridge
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ingest", description="Run the ingest worker.")
    parser.add_argument(
        "--reprocess",
        choices=("audio", "image"),
        help="mark every stored message of this kind pending again, then exit",
    )
    args = parser.parse_args(argv)
    if args.reprocess:
        store = Store(os.environ.get("STORE_DB_PATH") or DEFAULT_DB_PATH)
        count = store.reset_processed(args.reprocess)
        print(
            f"{count} {args.reprocess} message(s) marked pending; "
            "the ingest worker processes them on its next poll."
        )
        return 0
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        bridge = build_bridge()
    except BridgeConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if bridge is None:
        print(
            "error: set BRIDGE=telegram, or BRIDGE=fake with BRIDGE_SCENARIO=<scenario.json>.",
            file=sys.stderr,
        )
        return 2

    from ingest.stt import WhisperSTT
    from ingest.vision import ClaudeVision, MockVision

    vision = ClaudeVision() if os.environ.get("ANTHROPIC_API_KEY") else MockVision()
    store = Store(os.environ.get("STORE_DB_PATH") or DEFAULT_DB_PATH)
    try:
        worker = Worker(
            bridge,
            store,
            stt=WhisperSTT(),
            vision=vision,
            media_dir=os.environ.get("MEDIA_DIR") or DEFAULT_MEDIA_DIR,
            cursor_key=cursor_key_for(os.environ, store),
        )
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    run(worker, float(os.environ.get("INGEST_INTERVAL") or 30))
    return 0


if __name__ == "__main__":
    sys.exit(main())
