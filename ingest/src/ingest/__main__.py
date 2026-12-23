"""Long-running ingest worker: `python -m ingest`.

Bridge from `BRIDGE` (`fake` + `BRIDGE_SCENARIO`, or `telegram`), store from
`STORE_DB_PATH`, media under `MEDIA_DIR` (default `/media`). Voice notes go
through local faster-whisper; images through Claude vision when
`ANTHROPIC_API_KEY` is set, a deterministic mock otherwise.
`INGEST_INTERVAL` (seconds, default 30) is the poll period.
"""

from __future__ import annotations

import logging
import os
import sys
import time

from shared.bridge import Bridge
from shared.bridge_factory import BridgeConfigError, bridge_kind, build_bridge
from shared.fake_bridge import UnknownCursorError
from shared.store import DEFAULT_DB_PATH, Store
from shared.telethon_bridge import parse_event_id

from ingest.worker import DEFAULT_CURSOR_KEY, Worker

logger = logging.getLogger("ingest")


def run(worker: Worker, interval: float, *, sleep=time.sleep, max_loops: int | None = None) -> None:
    """Poll forever. A transport error (flood wait, network, expired session)
    never kills the loop and never advances the cursor; it backs off and retries.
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


def cursor_key_for(store: Store, bridge: Bridge, kind: str) -> str:
    """One cursor per bridge kind: an event id from the fake bridge means nothing
    to Telegram, and the other way round. A store written before this has a single
    `default` cursor, taken over once if this kind of bridge can read it.
    """
    old = store.get_cursor(DEFAULT_CURSOR_KEY)
    if old is not None and store.get_cursor(kind) is None:
        try:
            if kind == "telegram":
                parse_event_id(old)  # polling would go to the network
            else:
                bridge.poll(old)
        except UnknownCursorError:
            logger.info("ingest.cursor_from_another_bridge ignored=%s", old)
        else:
            store.set_cursor(kind, old)
    return kind


def main() -> int:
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
    store = Store(os.environ.get("STORE_DB_PATH", DEFAULT_DB_PATH))
    worker = Worker(
        bridge,
        store,
        stt=WhisperSTT(),
        vision=vision,
        media_dir=os.environ.get("MEDIA_DIR", "/media"),
        cursor_key=cursor_key_for(store, bridge, bridge_kind(os.environ)),
    )
    run(worker, float(os.environ.get("INGEST_INTERVAL", "30")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
