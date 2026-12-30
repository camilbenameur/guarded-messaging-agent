"""Ingestion worker: turns `BridgeEvent`s into unified `messages` rows where
`content_text` is always populated — the "agent is never blind" invariant.

Routing per modality:
- `text`          -> `content_text = event.text`, `processed = 1` immediately.
- `audio`/`image` -> `content_text` = a placeholder (`"[voice note]"` /
                     `"[image]"`); media bytes are downloaded through the
                     bridge and saved to `<media_dir>/<event.id>`;
                     `processed = 0` until a derivation pass runs.
- `doc`/`video`   -> `content_text = "[attachment: <name>]"`, `processed = 1`
                     immediately (no derivation needed).

A caption the sender typed under any media (`media_meta["caption"]`) is kept
in `content_text` on its own `sender caption:` line, before and after
derivation, so it is searchable and reaches drafts and summaries. Text the
vision hook reads inside an image follows on a `text in image:` line.

`Worker` is constructed with the `Bridge` and `Store`, plus two
*optional* hooks, `stt` and `vision`, that `process_pending()` calls if
configured. Neither hook is implemented here — real STT lives in `ingest.stt`
(faster-whisper), real vision captioning in `ingest.vision` (Claude). With no hook
configured for a modality, matching pending rows are simply left
`processed = 0` until one is wired in.
"""

from __future__ import annotations

import io
import json
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from shared.bridge import Bridge, BridgeEvent, MediaUnavailable
from shared.store import Message, Modality, Store

logger = logging.getLogger(__name__)

DEFAULT_MEDIA_DIR = "/media"
DEFAULT_CURSOR_KEY = "default"

#: Cost guard: cap how many images `process_pending()` will caption
#: (across the lifetime of a `Worker` instance) before it starts leaving
#: image rows pending instead of calling the vision hook. `None` = no cap.
#: See `Worker.__init__`'s `max_caption_images` param and `process_pending`.
_ENV_MAX_CAPTION_IMAGES = "MAX_CAPTION_IMAGES"


class ConfigError(ValueError):
    """A setting the worker cannot run with."""


def _default_max_caption_images() -> int | None:
    raw = os.environ.get(_ENV_MAX_CAPTION_IMAGES)
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:  # reading it as "no cap" would lift the guard on paid calls
        raise ConfigError(
            f"{_ENV_MAX_CAPTION_IMAGES} must be a whole number, got {raw!r}."
        ) from None


# Placeholder `content_text` for modalities whose real text is derived later
# by an STT/vision hook (see `Worker.process_pending`).
_PLACEHOLDER_TEXT: dict[str, str] = {
    "audio": "[voice note]",
    "image": "[image]",
}
# Stored when a row can never be derived (see `_is_permanent`). The hooks return
# the same texts when they fail without raising.
_FAILED_TEXT: dict[str, str] = {
    "audio": "[voice note: transcription failed]",
    "image": "[image: captioning failed]",
}
# `media_meta` keys a derivation pass writes; every other key comes from the transport.
_DERIVED_META: dict[str, frozenset[str]] = {
    "audio": frozenset({"language", "confidence", "duration"}),
    "image": frozenset({"ocr", "dims", "confidence"}),
}
_DERIVED_MODALITIES = frozenset(_PLACEHOLDER_TEXT)  # {"audio", "image"}
_ATTACHMENT_MODALITIES = frozenset({"doc", "video"})

#: Bounds on one `process_pending()` pass, so that a backlog does not keep the poll
#: loop away. Both apply to each modality on its own.
MAX_ROWS_PER_PASS = 50
#: No row is started once a modality's pass has lasted this long, except its first:
#: a row already started is never cut short.
MAX_SECONDS_PER_PASS = 60.0
MAX_FAILURES_IN_A_ROW = 3  # the hook itself is down (refused key, no credit)
#: A row that failed this many times is set aside, then tried again much later.
MAX_ROW_ATTEMPTS = 3
RETRY_SET_ASIDE_AFTER = 3600.0


#: API statuses that will repeat for every row (key, credit, model, rate limit):
#: the pass stops calling that hook at once.
_HOOK_WIDE_STATUSES = frozenset({401, 402, 403, 404, 429})


def _is_hook_wide(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    return status in _HOOK_WIDE_STATUSES or (status == 400 and "credit" in str(exc).lower())


#: HTTP statuses that reject one request: the next row may well succeed.
_ROW_ERROR_STATUSES = frozenset({400, 413, 422})


def _is_row_error(exc: Exception) -> bool:
    """Whether `exc` blames the row being derived (unreadable media, a rejected
    request) rather than the service behind the hook.
    """
    return isinstance(exc, (FileNotFoundError, ValueError)) or (
        getattr(exc, "status_code", None) in _ROW_ERROR_STATUSES
    )


class MediaMissing(ValueError):
    """A pending row whose media file is gone: it can never be derived."""


def _is_permanent(exc: Exception) -> bool:
    """Whether retrying this row can never succeed. A 400 only counts when the
    API names the image: it also answers 400 for a low credit balance.
    """
    if isinstance(exc, MediaMissing):
        return True
    status = getattr(exc, "status_code", None)
    return status == 413 or (status == 400 and "image" in str(exc).lower())


@dataclass(frozen=True)
class Transcript:
    """Expected return shape of an injected STT hook's `transcribe()`. The
    real faster-whisper client (`ingest.stt.WhisperSTT`) returns this. `duration` is
    needed for the `media_meta = {duration, language, confidence,
    kind: "audio"}` shape stored on the row.
    """

    text: str
    language: str | None = None
    confidence: float | None = None
    duration: float | None = None


@dataclass(frozen=True)
class Caption:
    """Mirrors `VisionClient.caption()`'s return shape:
    `Caption(text, ocr, confidence)`.
    """

    text: str
    ocr: str | None = None
    confidence: float | None = None


class SttHook(Protocol):
    def transcribe(self, audio_bytes: bytes, media_meta: dict[str, Any]) -> Transcript: ...


class VisionHook(Protocol):
    def caption(self, image_bytes: bytes, context: str) -> Caption: ...


class Worker:
    """Poll -> route -> persist loop from `BridgeEvent` to `messages` rows."""

    def __init__(
        self,
        bridge: Bridge,
        store: Store,
        stt: SttHook | None = None,
        vision: VisionHook | None = None,
        media_dir: str | Path = DEFAULT_MEDIA_DIR,
        cursor_key: str = DEFAULT_CURSOR_KEY,
        max_caption_images: int | None = None,
    ) -> None:
        self.bridge = bridge
        self.store = store
        self.stt = stt
        self.vision = vision
        self.media_dir = Path(media_dir)
        self.media_dir.mkdir(mode=0o700, parents=True, exist_ok=True)  # other people's media
        # Cost guard: explicit param
        # wins over `MAX_CAPTION_IMAGES` env (mirrors `WhisperSTT`'s
        # `model_name` override pattern) -- `None` here means "read the env",
        # not "unlimited"; leave both unset for genuinely unlimited backfills.
        # Counts images captioned across this Worker instance's lifetime
        # (every `process_pending()`/`run_forever()` call it makes), so a cap
        # reached mid-backfill stays enforced across subsequent calls on the
        # same instance -- only a fresh `Worker` (e.g. a process restart or a
        # deliberately-raised cap) resets the count.
        self.max_caption_images = (
            max_caption_images if max_caption_images is not None else _default_max_caption_images()
        )
        self._captioned_count = 0
        self._failures: dict[str, tuple[int, float]] = {}  # row id -> attempts, last one
        self.cursor_key = cursor_key

    # -- ingest loop ----------------------------------------------------------

    def run_once(self) -> int:
        """Poll the bridge for events after the persisted cursor, then route and
        persist each one, advancing the cursor after each: an error part-way
        keeps what was done. Returns the number of events ingested (0 if
        nothing new).

        Safe to call repeatedly, including across process restarts: the
        cursor is read from and written back to the store, and
        `Store.upsert_message` is a no-op for an id already present, so a
        stale/replayed poll never duplicates rows.
        """
        cursor = self.store.get_cursor(self.cursor_key)
        events = self.bridge.poll(cursor)
        for event in events:
            self._ingest_event(event)
            self.store.set_cursor(self.cursor_key, event.id)
        return len(events)

    def run_forever(self, interval: float) -> None:
        """Call `run_once()` in a loop, sleeping `interval` seconds between
        polls. Runs until the process is interrupted/killed.
        """
        while True:
            ingested = self.run_once()
            logger.info("ingest.run_once", extra={"ingested": ingested})
            time.sleep(interval)

    def _ingest_event(self, event: BridgeEvent) -> None:
        self.store.upsert_chat(event.chat_id, is_group=event.is_group)
        media_meta = event.media_meta or None

        if event.modality == "text":
            self.store.upsert_message(
                Message(
                    id=event.id,
                    chat_id=event.chat_id,
                    sender_id=event.sender_id,
                    ts=event.ts,
                    direction=event.direction,
                    modality=event.modality,
                    content_text=_with_origin(event.text or "", media_meta),
                    media_meta=media_meta,
                    processed=1,
                )
            )
        elif event.modality in _DERIVED_MODALITIES:
            if self.store.get_message(event.id) is not None:
                return  # replayed event: nothing to download again
            content_text, processed, media_path = _PLACEHOLDER_TEXT[event.modality], 0, None
            try:
                media_path = self._download_media(event)
            except MediaUnavailable as exc:
                # Retrying cannot help, and one such message must not hold up the rest.
                logger.warning(
                    "worker.media_unavailable", extra={"id": event.id, "reason": exc.reason}
                )
                content_text, processed = f"{content_text[:-1]}: {exc.reason}]", 1
            self.store.upsert_message(
                Message(
                    id=event.id,
                    chat_id=event.chat_id,
                    sender_id=event.sender_id,
                    ts=event.ts,
                    direction=event.direction,
                    modality=event.modality,
                    content_text=_content_text(content_text, media_meta),
                    media_path=str(media_path) if media_path is not None else None,
                    media_meta=media_meta,
                    processed=processed,
                )
            )
        elif event.modality in _ATTACHMENT_MODALITIES:
            self.store.upsert_message(
                Message(
                    id=event.id,
                    chat_id=event.chat_id,
                    sender_id=event.sender_id,
                    ts=event.ts,
                    direction=event.direction,
                    modality=event.modality,
                    content_text=_content_text(
                        f"[attachment: {_attachment_name(event)}]", media_meta
                    ),
                    media_meta=media_meta,
                    processed=1,
                )
            )
        else:
            raise ValueError(f"unknown modality: {event.modality!r}")

    def _download_media(self, event: BridgeEvent) -> Path | None:
        if event.media_ref is None:
            return None
        data = self.bridge.download_media(event.media_ref)
        path = self.media_dir / event.id
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        return path

    # -- derivation pass --------------------------------------------------------

    def process_pending(self, modality: Modality | None = None) -> int:
        """Run the configured STT/vision hook over every `processed = 0` row
        (optionally scoped to one `modality`), updating `content_text` and
        `media_meta`, then marking the row `processed = 1`. Reads media
        bytes back from disk (`media_path`), not from the bridge, so this
        pass needs no network/bridge access and can run standalone as a
        backfill.

        Idempotent: rows already `processed = 1` are never revisited, so a
        second call finds nothing left to do. With no hook configured for a
        modality, its rows are simply left pending — safe to call again once
        a hook is wired in.

        Image rows honor `self.max_caption_images` (cost guard): once
        that many images have been captioned by this `Worker` instance,
        the vision hook is no longer called, image rows are no longer read, and the
        remaining image rows pending (unchanged placeholder `content_text`,
        `processed = 0`) rather than erroring — cheap to pick up in a later
        `process_pending()` call (this instance once the cap is raised, or a
        fresh instance/process) without re-captioning already-processed rows.

        A permanent failure (missing file, image the API rejects) marks the row
        processed with a failure text; any other leaves it pending.

        Each modality is read on its own and takes at most `MAX_ROWS_PER_PASS`
        rows, so neither can hide the other. It starts no new row after
        `MAX_SECONDS_PER_PASS` seconds, but always at least one: what is left
        waits for the next call. An error is logged and costs only
        its row: after `MAX_ROW_ATTEMPTS` the row is set aside for
        `RETRY_SET_ASIDE_AFTER` seconds, and `MAX_FAILURES_IN_A_ROW` end the
        modality's pass.

        Returns the number of rows updated.
        """
        updated = 0
        if self.stt is not None and modality in (None, "audio"):
            updated += self._process_rows("audio", self._process_audio_row)
        if self.vision is not None and modality in (None, "image"):
            if not self._caption_cap_reached():
                updated += self._process_rows("image", self._process_image_row)
            if self._caption_cap_reached():
                logger.info(
                    "vision.max_caption_images_reached", extra={"cap": self.max_caption_images}
                )
        return updated  # rows of a modality with no hook stay pending

    def _process_rows(
        self, modality: Modality, process: Callable[[dict[str, Any]], bool]
    ) -> int:
        now = time.monotonic()
        aside = {
            row_id
            for row_id, (attempts, last) in self._failures.items()
            if attempts >= MAX_ROW_ATTEMPTS and now - last < RETRY_SET_ASIDE_AFTER
        }
        rows = self.store.list_pending(modality=modality, limit=MAX_ROWS_PER_PASS + len(aside))
        # Rows that failed least, and least recently, go first: rows that always
        # fail cannot keep the others from their turn. Stable: then oldest.
        rows.sort(key=lambda row: self._failures.get(row["id"], (0, 0.0)))
        updated = failures_in_a_row = 0
        due = [r for r in rows if r["id"] not in aside][:MAX_ROWS_PER_PASS]
        for index, row in enumerate(due):
            if modality == "image" and self._caption_cap_reached():
                break
            if index and time.monotonic() - now >= MAX_SECONDS_PER_PASS:
                logger.info("worker.pass_time_spent modality=%s", modality)
                break
            try:
                updated += process(row)
            except Exception as exc:
                if _is_permanent(exc):  # the row's own fault: says nothing about the hook
                    logger.warning("worker.processing_abandoned id=%s: %s", row["id"], exc)
                    self._abandon(row)
                    updated += 1
                    continue
                logger.exception("worker.derive_failed id=%s", row["id"])
                attempts = self._failures.get(row["id"], (0, 0.0))[0]
                self._failures[row["id"]] = (attempts + 1, now)
                if _is_row_error(exc) and not _is_hook_wide(exc):
                    continue  # says nothing about the hook: the next row may succeed
                failures_in_a_row += 1
                if _is_hook_wide(exc) or failures_in_a_row >= MAX_FAILURES_IN_A_ROW:
                    break
            else:
                self._failures.pop(row["id"], None)
                failures_in_a_row = 0
        return updated

    def _abandon(self, row: dict[str, Any]) -> None:
        """Mark a row that can never be derived as processed. Text derived by an
        earlier pass (before a `reprocess`) is kept.
        """
        placeholder = _PLACEHOLDER_TEXT[row["modality"]]
        meta = row.get("media_meta")
        if row["content_text"] == _content_text(placeholder, meta):
            failed = _FAILED_TEXT[row["modality"]]
            self.store.finish_processing(row["id"], _content_text(failed, meta))
        else:
            self.store.mark_processed(row["id"])

    def _keep_earlier_text(self, row: dict[str, Any], derived: str) -> bool:
        """Whether `derived` is only the hook's failure text while the row holds
        text from an earlier pass (before a `reprocess`): that text is then kept.
        """
        modality, meta = row["modality"], row.get("media_meta")
        failed = _FAILED_TEXT[modality]
        nothing = (_PLACEHOLDER_TEXT[modality], failed, f"[image] {failed}")
        if not derived.startswith(failed) or row["content_text"] in [
            _content_text(text, meta) for text in nothing
        ]:
            return False
        logger.warning("worker.rederive_failed id=%s: earlier text kept", row["id"])
        self.store.mark_processed(row["id"])
        return True

    def reprocess(self, modality: Modality) -> int:
        """Reset every row of `modality` back to `processed = 0` so the next
        `process_pending()` call recomputes its derived text (e.g. after a
        prompt or model change). Returns the number of rows reset.
        """
        return self.store.reset_processed(modality)

    def _process_audio_row(self, row: dict[str, Any]) -> bool:
        assert self.stt is not None
        audio_bytes = self._read_media(row)
        original_meta = _transport_meta(row)
        result = self.stt.transcribe(audio_bytes, original_meta)
        if self._keep_earlier_text(row, result.text):
            return True
        # `kind: "audio"` is always stamped (the media_meta shape),
        # which also guarantees this dict is never empty, so the derived
        # fields below always get persisted via `finish_processing`.
        media_meta = {**original_meta, "kind": "audio"}
        if result.language is not None:
            media_meta["language"] = result.language
        if result.confidence is not None:
            media_meta["confidence"] = result.confidence
        if result.duration is not None:
            media_meta["duration"] = result.duration
        content_text = _content_text(result.text, original_meta)
        self.store.finish_processing(row["id"], content_text, media_meta or None)
        return True

    def _caption_cap_reached(self) -> bool:
        return (
            self.max_caption_images is not None
            and self._captioned_count >= self.max_caption_images
        )

    def _process_image_row(self, row: dict[str, Any]) -> bool:
        """Caption one pending image row."""
        assert self.vision is not None
        image_bytes = self._read_media(row)
        original_meta = _transport_meta(row)
        result = self.vision.caption(image_bytes, context="")
        self._captioned_count += 1  # the call was paid for, whatever it gave
        if self._keep_earlier_text(row, result.text):
            return True
        # `kind: "image"` is always stamped (mirrors the audio media_meta
        # shape), which also guarantees this dict is never empty, so the
        # derived fields below always get persisted via `finish_processing`.
        media_meta: dict[str, Any] = {**original_meta, "kind": "image"}
        dims = _image_dims(image_bytes)
        if dims is not None:
            media_meta["dims"] = list(dims)
        if result.ocr is not None:
            media_meta["ocr"] = result.ocr
        if result.confidence is not None:
            media_meta["confidence"] = result.confidence
        content_text = _content_text(f"[image] {result.text}", original_meta, result.ocr)
        self.store.finish_processing(row["id"], content_text, media_meta or None)
        return True

    @staticmethod
    def _read_media(row: dict[str, Any]) -> bytes:
        media_path = row.get("media_path")
        if not media_path:
            raise MediaMissing(f"message {row['id']!r} is pending but has no media_path")
        try:
            return Path(media_path).read_bytes()
        except FileNotFoundError as exc:
            raise MediaMissing(f"media file of message {row['id']!r} is gone") from exc


def _transport_meta(row: dict[str, Any]) -> dict[str, Any]:
    """The row's metadata without what an earlier pass derived, which a new pass
    replaces as a whole: text no longer read in an image must not linger there.
    """
    derived = _DERIVED_META[row["modality"]]
    return {k: v for k, v in (row.get("media_meta") or {}).items() if k not in derived}


def _content_text(main: str, media_meta: dict[str, Any] | None, ocr: str | None = None) -> str:
    """`main` (placeholder, transcript or description) plus the other words the
    message carries: the sender's caption and the text read in an image. Search
    and the MCP tools that draft or summarize only read `content_text`.
    """
    lines = [main]
    caption = (media_meta or {}).get("caption")
    if caption:
        lines.append(f"sender caption: {caption}")
    if ocr:
        lines.append(f"text in image: {ocr}")
    return _with_origin("\n".join(lines), media_meta)


def _with_origin(text: str, media_meta: dict[str, Any] | None) -> str:
    """`text`, under a first line saying who wrote it if the message was forwarded:
    the row's sender is whoever forwarded it, "me" for the owner.
    """
    origin = (media_meta or {}).get("forwarded_from")
    if origin is None:
        return text
    if "id" in origin:
        line = f"forwarded from id {origin['id']}"
    elif "name" in origin:  # quoted: a person may call themselves "me"
        line = f"forwarded from a sender shown as {json.dumps(origin['name'], ensure_ascii=False)}"
    else:
        line = "forwarded from an unknown sender"
    return f"{line}\n{text}"


def _attachment_name(event: BridgeEvent) -> str:
    """Best-effort filename for a doc/video attachment: prefer transport
    metadata, fall back to the media ref's basename, else a generic label.
    """
    meta = event.media_meta or {}
    name = meta.get("filename") or meta.get("name")
    if name:
        return str(name)
    if event.media_ref:
        return Path(event.media_ref).name
    return "attachment"


def _image_dims(image_bytes: bytes) -> tuple[int, int] | None:
    """`(width, height)` read directly from the image bytes via PIL --
    independent of (and a ground-truth check on) whatever `width`/`height`
    the transport already reported in `media_meta`. Best-effort: `None` on
    any failure (corrupt image, PIL unavailable), never raises -- dims are a
    nice-to-have `media_meta` field, not load-bearing for the derivation pass.
    """
    try:
        from PIL import Image

        with Image.open(io.BytesIO(image_bytes)) as img:
            return img.size
    except Exception as exc:  # pragma: no cover - defensive, mirrors vision.py's degrade style
        logger.warning("worker.image_dims_failed", extra={"error": str(exc)})
        return None
