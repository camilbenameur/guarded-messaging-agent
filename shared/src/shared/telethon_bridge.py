"""TelethonBridge: the real Telegram implementation of the `Bridge` protocol.

It talks MTProto as the owner's *user* account (a session created once by
`python -m shared.telegram_login`), because the project reads the owner's own
chats, which a bot cannot see.

Design points
-------------
- **Sync facade over async Telethon.** `Bridge` is synchronous. Telethon is
  asyncio. The bridge runs a private event loop in a daemon thread and blocks on
  `run_coroutine_threadsafe(...)`, so it also works when called from inside
  another running loop (the MCP server's tool handlers).
- **Connect per operation.** Every `poll` / `download_media` / `send_text`
  connects, does its work and disconnects, under an inter-process file lock
  (`<session>.lock`). The ingest worker and the MCP server share one session
  file; this keeps them from using the same auth key and the same SQLite
  session at the same time. Pass `keep_connected=True` to hold the connection.
  A send waits at most `send_wait` seconds for it and then raises `BridgeBusy`:
  the holder may be sleeping on a flood wait, and the send gate decided on the
  policy of the moment. For the same reason a send that is itself told to wait
  longer than `send_wait` raises `BridgeRateLimited` instead of sleeping.
- **Time limits per request.** `connect` and each request give up after
  `request_timeout` seconds (`download_timeout` for a media download) with
  `TimeoutError`, and the client is disconnected. No limit covers a whole
  operation, which may legitimately sleep on flood waits.
- **Read-only except `send_text`.** Only these Telethon calls are ever made:
  `connect`, `is_user_authorized`, `disconnect`, `iter_dialogs`, `iter_messages`,
  `get_messages`, `get_input_entity`, `download_media`, `send_message`. Nothing
  marks anything as read (no `send_read_acknowledge`, no read-history or
  read-contents request), no typing indicator, no online status
  (`receive_updates=False`).
- **Flood-wait.** Telethon's own auto-sleep is disabled (`flood_sleep_threshold=0`)
  so every flood wait reaches `_retry`, which sleeps the wait Telegram asked
  for (plus one second) and retries up to `max_flood_retries` times. A wait longer
  than `max_flood_wait`, too many retries, or a wait asked for while connecting raises
  `BridgeRateLimited`
  carrying `retry_after`; nothing is lost because the cursor only advances for
  events that were returned.
- **Event ids encode the cursor.** The worker persists the id of the last event as
  its cursor, and Telegram message ids are only unique per chat, so an id is
  `tg.<unix ts>.<chat id>.<message id>`. `poll(after)` returns events whose
  `(ts, chat, message id)` is strictly greater than the cursor's, oldest first.
  A malformed cursor raises `UnknownCursorError`.
- **A poll stops at its own start.** Chats are read one after the other but
  share one cursor, so a message arriving in a chat already read, older than one
  still to be read, would be jumped over. Events newer than the start of the
  poll minus `settle_seconds` are left for the next poll. The margin covers a
  local clock running ahead of Telegram's by up to that much.
- **First run does not backfill the whole account.** With no cursor it looks back
  `backfill_days` (default 7) from its first poll, and at most `per_chat_limit`
  messages per chat. 0 means only what arrives from that first poll on.

Event mapping: text (with or without a link preview) -> `text`; voice note ->
`audio`; photo -> `image`; video, video note, GIF -> `video`; any other file ->
`doc`. A caption goes in
`media_meta["caption"]`. A forwarded message keeps its sender (whoever forwarded it)
and names its author in `media_meta["forwarded_from"]`. Service messages and
unsupported content (polls,
locations...) are skipped. Own messages have `sender_id == "me"` and direction
`out`. Broadcast channels are skipped unless `include_channels=True`; `is_group` is
true for them, as for groups: what is sent there reaches many people.
Telegram's service chat (id 777000, where login codes arrive) is skipped unless
`include_service_chat=True`.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from shared.bridge import BridgeEvent, MediaUnavailable, SendNotDelivered
from shared.fake_bridge import UnknownCursorError

try:  # POSIX inter-process lock; absent on Windows (then no lock is taken).
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_ID_RE = re.compile(r"^tg\.(\d+)\.(-?\d+)\.(\d+)$")
_REF_RE = re.compile(r"^(-?\d+)\.(\d+)$")

DEFAULT_BACKFILL_DAYS = 7
DEFAULT_PER_CHAT_LIMIT = 200
DEFAULT_MAX_MEDIA_BYTES = 25 * 1024 * 1024
DEFAULT_MAX_FLOOD_WAIT = 900.0
DEFAULT_MAX_FLOOD_RETRIES = 3
DEFAULT_SETTLE_SECONDS = 5
DEFAULT_SEND_WAIT = 30.0
DEFAULT_REQUEST_TIMEOUT = 60.0
DEFAULT_DOWNLOAD_TIMEOUT = 600.0

Key = tuple[int, str, int]  # (ts, chat_id, message_id)


class BridgeError(RuntimeError):
    """Base class for TelethonBridge failures."""


class BridgeAuthError(BridgeError, SendNotDelivered):
    """No usable Telegram session. Fix: run `python -m shared.telegram_login`."""


class BridgeRateLimited(BridgeError, SendNotDelivered):
    """Telegram asked us to wait longer than we are willing to block."""

    def __init__(self, retry_after: float, message: str | None = None) -> None:
        super().__init__(message or f"Telegram flood wait: retry in {retry_after:.0f}s")
        self.retry_after = retry_after


class BridgeBusy(BridgeError, SendNotDelivered):
    """The session stayed in use for longer than a send is willing to wait."""


class BridgeSendNotDelivered(BridgeError, SendNotDelivered):
    """A send that failed before the request, or that Telegram refused."""


class _InvalidSend(ValueError, SendNotDelivered):
    """Arguments `send_text` rejects without touching the network."""


class BridgeMediaUnavailable(BridgeError, MediaUnavailable):
    """This message's media can never be downloaded; retrying would not help."""

    def __init__(self, reason: str, message: str) -> None:
        MediaUnavailable.__init__(self, reason, message)


def make_event_id(ts: int, chat_id: str, message_id: int) -> str:
    return f"tg.{ts}.{chat_id}.{message_id}"


def parse_event_id(event_id: str) -> Key:
    m = _ID_RE.match(event_id or "")
    if not m:
        raise UnknownCursorError(f"not a TelethonBridge event id: {event_id!r}")
    return (int(m.group(1)), m.group(2), int(m.group(3)))


def _flood_errors() -> tuple[type[BaseException], ...]:
    """Telegram's "come back in N seconds" errors, which all carry `seconds`. The one
    for downloads on a non-premium account is not a `FloodWaitError`, and older
    Telethon versions do not have it.
    """
    from telethon import errors

    premium = getattr(errors, "FloodPremiumWaitError", None)
    return (errors.FloodWaitError,) if premium is None else (errors.FloodWaitError, premium)


def _flood_wait(exc: BaseException) -> float:
    return float(getattr(exc, "seconds", 0)) + 1.0


def _refused_by_server(exc: BaseException) -> bool:
    """A 4xx answer is a refusal. A 5xx or a transport error says nothing."""
    from telethon.errors import RPCError

    return isinstance(exc, RPCError) and 400 <= (exc.code or 0) < 500


def _leads_elsewhere(entity: Any, chat_id: int) -> bool:
    """Whether Telethon resolved `chat_id` to another chat. It accepts a supergroup's
    bare number, 1234 for -1001234, which the gate judged as an unknown chat.
    """
    from telethon import types, utils

    # `InputPeerSelf` has no id to compare: it is the owner's own chat.
    return not isinstance(entity, types.InputPeerSelf) and utils.get_peer_id(entity) != chat_id


def _file_obj(msg: Any) -> Any:
    return getattr(msg, "file", None)


def _msg_ts(msg: Any) -> int:
    return int(msg.date.timestamp())


def _forward_origin(msg: Any) -> dict[str, str] | None:
    """Who wrote a forwarded message, None if it was not forwarded: `{"id": ...}`,
    a chat id as the store writes it, else `{"name": ...}`, the name Telegram shows
    (chosen by that person), else `{}`.
    """
    header = getattr(msg, "fwd_from", None)
    if header is None:
        return None
    peer = getattr(header, "from_id", None)
    if peer is not None:
        from telethon import utils

        return {"id": str(utils.get_peer_id(peer))}
    name = " ".join((getattr(header, "from_name", None) or "").split())[:100]
    return {"name": name} if name else {}


def message_to_event(
    msg: Any, chat_id: str, max_caption: int = 4000, is_group: bool | None = None
) -> BridgeEvent | None:
    """Map one Telethon message to a `BridgeEvent`, or None to skip it."""
    if getattr(msg, "action", None) is not None:  # service message (join, pin...)
        return None
    ts = _msg_ts(msg)
    out = bool(getattr(msg, "out", False))
    sender = "me" if out else str(getattr(msg, "sender_id", None) or chat_id)
    text = getattr(msg, "message", None) or None
    f = _file_obj(msg)
    ref = f"{chat_id}.{msg.id}"
    origin = _forward_origin(msg)
    forwarded = {} if origin is None else {"forwarded_from": origin}

    def text_event() -> BridgeEvent:
        return BridgeEvent(
            id=make_event_id(ts, chat_id, msg.id),
            chat_id=chat_id,
            sender_id=sender,
            ts=ts,
            direction="out" if out else "in",
            modality="text",
            text=text,
            media_ref=None,
            media_meta=forwarded,
            is_group=is_group,
        )

    # A link preview lends the message a photo or document (`msg.photo` returns
    # it). What the sender typed is the message, so it stays a text.
    if text and getattr(msg, "web_preview", None):
        return text_event()

    def meta(**extra: Any) -> dict:
        d: dict[str, Any] = dict(forwarded)
        if f is not None:
            if getattr(f, "mime_type", None):
                d["mime"] = f.mime_type
            if getattr(f, "size", None) is not None:
                d["size"] = f.size
        d.update({k: v for k, v in extra.items() if v is not None})
        if text:
            d["caption"] = text[:max_caption]
        return d

    if getattr(msg, "voice", None):
        modality, m = "audio", meta(duration_s=getattr(f, "duration", None))
    elif getattr(msg, "photo", None):
        modality, m = (
            "image",
            meta(width=getattr(f, "width", None), height=getattr(f, "height", None)),
        )
    elif (
        getattr(msg, "video", None) or getattr(msg, "video_note", None) or getattr(msg, "gif", None)
    ):
        modality, m = (
            "video",
            meta(duration_s=getattr(f, "duration", None), filename=getattr(f, "name", None)),
        )
    elif getattr(msg, "document", None):
        modality, m = "doc", meta(filename=getattr(f, "name", None))
    elif text:
        return text_event()
    else:
        return None  # poll, location, contact, empty...
    return BridgeEvent(
        id=make_event_id(ts, chat_id, msg.id),
        chat_id=chat_id,
        sender_id=sender,
        ts=ts,
        direction="out" if out else "in",
        modality=modality,  # type: ignore[arg-type]
        text=None,
        media_ref=ref,
        media_meta=m,
        is_group=is_group,
    )


SERVICE_CHAT_ID = 777000  # Telegram's service notifications (login codes)


class TelethonBridge:
    """`Bridge` over a Telethon user session. See the module docstring."""

    def __init__(
        self,
        api_id: int,
        api_hash: str,
        session_path: str | Path,
        *,
        client_factory: Callable[[], Any] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], float] = time.time,
        backfill_days: float = DEFAULT_BACKFILL_DAYS,
        per_chat_limit: int = DEFAULT_PER_CHAT_LIMIT,
        max_media_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
        max_flood_wait: float = DEFAULT_MAX_FLOOD_WAIT,
        max_flood_retries: int = DEFAULT_MAX_FLOOD_RETRIES,
        settle_seconds: int = DEFAULT_SETTLE_SECONDS,
        send_wait: float = DEFAULT_SEND_WAIT,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        download_timeout: float = DEFAULT_DOWNLOAD_TIMEOUT,
        include_channels: bool = False,
        include_service_chat: bool = False,
        keep_connected: bool = False,
        use_lock: bool = True,
    ) -> None:
        self.api_id = api_id
        self.api_hash = api_hash
        session = Path(session_path)
        self.session_path = (
            session
            if session.suffix == ".session"
            else session.with_name(session.name + ".session")
        )
        self._client_factory = client_factory
        self._sleep = sleep or asyncio.sleep
        self._clock = clock
        self.backfill_days = backfill_days
        self.per_chat_limit = per_chat_limit
        self.max_media_bytes = max_media_bytes
        self.max_flood_wait = max_flood_wait
        self.max_flood_retries = max_flood_retries
        self.settle_seconds = settle_seconds
        self.send_wait = send_wait
        self.request_timeout = request_timeout
        self.download_timeout = download_timeout
        self.include_channels = include_channels
        self.include_service_chat = include_service_chat
        self.keep_connected = keep_connected
        self._use_lock = use_lock and client_factory is None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._op_lock = threading.Lock()
        self._client: Any = None
        self._first_since: int | None = None  # where a poll without a cursor starts

    # -- sync <-> async plumbing ------------------------------------------------

    def _run(
        self, coro_factory: Callable[[], Awaitable[Any]], deadline: float | None = None
    ) -> Any:
        """Run one operation at a time. `deadline` (monotonic) bounds the wait."""
        wait = -1 if deadline is None else max(0.0, deadline - time.monotonic())
        if not self._op_lock.acquire(timeout=wait):
            raise BridgeBusy("another Telegram operation is still running")
        try:
            if self._loop is None:
                with self._start_lock:
                    if self._loop is None:
                        loop = asyncio.new_event_loop()
                        t = threading.Thread(
                            target=loop.run_forever, name="telethon-bridge", daemon=True
                        )
                        t.start()
                        self._loop, self._thread = loop, t

            async def runner() -> Any:
                return await coro_factory()

            return asyncio.run_coroutine_threadsafe(runner(), self._loop).result()
        finally:
            self._op_lock.release()

    def close(self) -> None:
        """Disconnect (if held) and stop the private loop."""
        if self._loop is None:
            return
        with suppress(Exception):
            self._run(self._disconnect)
        self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._loop = self._thread = None

    def _make_client(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory()
        from telethon import TelegramClient

        client = TelegramClient(
            str(self.session_path),
            self.api_id,
            self.api_hash,
            receive_updates=False,  # no update stream, no "online" side effects
            flood_sleep_threshold=0,  # surface every FloodWaitError to _retry
        )
        client.parse_mode = None  # send text verbatim, no markdown reinterpretation
        return client

    async def _limit(self, request: Awaitable[Any], timeout: float | None = None) -> Any:
        return await asyncio.wait_for(request, timeout or self.request_timeout)

    async def _each(self, items: AsyncIterable[Any]) -> AsyncIterator[Any]:
        """A Telethon iterator, with the time limit on each step (one request at most)."""
        iterator = items.__aiter__()
        while True:
            try:
                item = await self._limit(iterator.__anext__())
            except StopAsyncIteration:
                return
            yield item

    async def _disconnect(self) -> None:
        if self._client is not None:
            client, self._client = self._client, None
            await self._limit(client.disconnect())

    def _acquire_lock(self, deadline: float | None = None) -> Any:
        if not (self._use_lock and fcntl is not None):
            return None
        self.session_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.session_path.with_name(self.session_path.name + ".lock"), "a")  # noqa: SIM115
        if deadline is None:
            fcntl.flock(fh, fcntl.LOCK_EX)
            return fh
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fh
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    fh.close()
                    raise BridgeBusy("the Telegram session is in use by another process") from None
                time.sleep(0.05)

    async def _with_client(
        self, work: Callable[[Any], Awaitable[Any]], deadline: float | None = None
    ) -> Any:
        lock = self._acquire_lock(deadline)
        try:
            if self._client is None:
                if self._client_factory is None and not self.session_path.exists():
                    raise BridgeAuthError(
                        f"no Telegram session at {self.session_path}. "
                        "Fix: run `python -m shared.telegram_login` once."
                    )
                client = self._make_client()
                try:
                    await self._limit(client.connect())
                except BaseException as exc:  # the transport may be open already
                    with suppress(Exception):
                        await self._limit(client.disconnect())
                    if isinstance(exc, _flood_errors()):  # not slept on: we hold the lock
                        raise BridgeRateLimited(_flood_wait(exc)) from exc
                    raise
                self._client = client
            timed_out = False
            try:
                if not await self._limit(self._client.is_user_authorized()):
                    raise BridgeAuthError(
                        "Telegram session is not authorized (expired or revoked). "
                        "Fix: run `python -m shared.telegram_login` again."
                    )
                return await work(self._client)
            except TimeoutError:
                timed_out = True  # a held connection that went silent is dropped too
                raise
            finally:
                if timed_out or not self.keep_connected:
                    try:
                        await self._disconnect()
                    except Exception as exc:  # must not replace the result or the error
                        logger.warning("telegram.disconnect_failed", extra={"error": str(exc)})
        finally:
            if lock is not None:
                lock.close()  # releases the flock

    async def _retry(
        self, factory: Callable[[], Awaitable[Any]], max_wait: float | None = None
    ) -> Any:
        flood = _flood_errors()
        limit = self.max_flood_wait if max_wait is None else min(max_wait, self.max_flood_wait)
        attempt = 0
        slept = 0.0
        while True:
            try:
                return await factory()
            except flood as exc:
                wait = _flood_wait(exc)
                attempt += 1
                slept += wait
                if (
                    wait > limit
                    or attempt > self.max_flood_retries
                    or (max_wait is not None and slept > max_wait)  # a send: in total
                ):
                    raise BridgeRateLimited(wait) from exc
                logger.warning("telegram.flood_wait", extra={"seconds": wait, "attempt": attempt})
                await self._sleep(wait)

    # -- Bridge protocol ----------------------------------------------------------

    def poll(self, after: str | None) -> list[BridgeEvent]:
        cursor = parse_event_id(after) if after is not None else None
        return self._run(lambda: self._with_client(lambda c: self._poll(c, cursor)))

    def download_media(self, media_ref: str) -> bytes:
        m = _REF_RE.match(media_ref or "")
        if not m:
            raise ValueError(f"not a TelethonBridge media ref: {media_ref!r}")
        chat_id, message_id = int(m.group(1)), int(m.group(2))
        return self._run(
            lambda: self._with_client(lambda c: self._download(c, chat_id, message_id))
        )

    def send_text(self, chat_id: str, text: str) -> str:
        try:
            chat = int(chat_id)
        except (TypeError, ValueError):
            raise _InvalidSend(
                f"chat_id must be a numeric Telegram peer id, got {chat_id!r}"
            ) from None
        if not text or not text.strip():
            raise _InvalidSend("refusing to send an empty message")
        requested = threading.Event()  # set once the message may have left
        deadline = time.monotonic() + self.send_wait
        try:
            return self._run(
                lambda: self._with_client(
                    lambda c: self._send(c, chat, text, requested), deadline
                ),
                deadline,
            )
        except SendNotDelivered:
            raise
        except Exception as exc:
            if requested.is_set() and not _refused_by_server(exc):
                raise
            raise BridgeSendNotDelivered(f"{type(exc).__name__}: {exc}") from exc

    # -- implementations ------------------------------------------------------------

    async def _poll(self, client: Any, cursor: Key | None) -> list[BridgeEvent]:
        if cursor is None and self._first_since is None:
            # Fixed once: a start that moved with the clock would always stay ahead of
            # `newest` with `backfill_days=0`, and nothing would ever be returned.
            self._first_since = int(self._clock() - self.backfill_days * 86400)
        since = cursor[0] if cursor else self._first_since
        offset = datetime.fromtimestamp(since - 1, UTC)  # exclusive bound, keep same-second msgs
        # Read before the first request: nothing newer may move the cursor (see the docstring).
        newest = int(self._clock()) - self.settle_seconds

        async def list_dialogs() -> list[Any]:
            return [d async for d in self._each(client.iter_dialogs())]

        dialogs = await self._retry(list_dialogs)
        collected: list[tuple[Key, BridgeEvent]] = []
        horizon: Key | None = None  # lowest "last key" among chats that may hold more
        for dialog in dialogs:
            if dialog.id == SERVICE_CHAT_ID and not self.include_service_chat:
                continue  # login codes arrive here; never ingest them by default
            # Telethon says `is_channel` for a supergroup too, but `is_group` only for groups.
            is_group = bool(getattr(dialog, "is_group", False))
            is_channel = bool(getattr(dialog, "is_channel", False))
            if is_channel and not is_group and not self.include_channels:
                continue
            if dialog.date is not None and int(dialog.date.timestamp()) < since:
                continue
            chat_id = str(dialog.id)

            async def fetch(
                entity=dialog.entity, chat_id=chat_id, is_group=is_group or is_channel
            ) -> tuple[list[tuple[Key, BridgeEvent]], Key | None]:
                """The chat's new events, and the last key read if more may follow.

                Only new events count toward `per_chat_limit`: service and
                unsupported messages give none, and a run of them must not hold
                the cursor back. `wait_time=0`: without a `limit`, Telethon would
                sleep 1 s between requests with the session lock held. A page
                that gave no event is followed by a pause of our own.
                """
                events: list[tuple[Key, BridgeEvent]] = []
                read = before_page = 0
                messages = client.iter_messages(
                    entity, offset_date=offset, reverse=True, limit=None, wait_time=0
                )
                async for msg in self._each(messages):
                    read += 1
                    key: Key = (_msg_ts(msg), chat_id, int(msg.id))
                    if key[0] > newest:  # the rest is for the next poll
                        break
                    if cursor is None or key > cursor:
                        ev = message_to_event(msg, chat_id, is_group=is_group)
                        if ev is not None:
                            events.append((key, ev))
                            if len(events) >= self.per_chat_limit:
                                return events, key
                    if read % self.per_chat_limit == 0:
                        if len(events) == before_page:
                            await self._sleep(1.0)
                        before_page = len(events)
                return events, None  # read to the end: nothing to hold the others back for

            events, last_seen = await self._retry(fetch)
            collected += events
            if last_seen is not None:
                horizon = last_seen if horizon is None else min(horizon, last_seen)

        collected = sorted(collected, key=lambda kv: kv[0])
        if horizon is not None:  # a limited chat may have more: don't skip past its tail
            collected = [kv for kv in collected if kv[0] <= horizon]
        return [ev for _, ev in collected]

    async def _fetch_message(self, client: Any, chat_id: int, message_id: int) -> Any:
        async def get() -> Any:
            entity = await self._limit(client.get_input_entity(chat_id))
            return await self._limit(client.get_messages(entity, ids=message_id))

        msg = await self._retry(get)
        if msg is None:
            raise BridgeMediaUnavailable(
                "deleted", f"message {chat_id}.{message_id} not found (deleted?)"
            )
        return msg

    async def _download(self, client: Any, chat_id: int, message_id: int) -> bytes:
        msg = await self._fetch_message(client, chat_id, message_id)
        size = getattr(_file_obj(msg), "size", None)
        if size is not None and size > self.max_media_bytes:
            raise BridgeMediaUnavailable(
                "too large",
                f"media {chat_id}.{message_id} is {size} bytes, "
                f"over the {self.max_media_bytes} cap",
            )
        data = await self._retry(
            lambda: self._limit(client.download_media(msg, file=bytes), self.download_timeout)
        )
        if data is None:
            raise BridgeMediaUnavailable(
                "no media", f"message {chat_id}.{message_id} has no downloadable media"
            )
        return bytes(data)

    async def _send(
        self, client: Any, chat_id: int, text: str, requested: threading.Event
    ) -> str:
        async def send() -> Any:
            requested.clear()  # a flood-wait retry starts over
            entity = await self._limit(client.get_input_entity(chat_id))
            if _leads_elsewhere(entity, chat_id):
                raise BridgeSendNotDelivered(f"chat id {chat_id} resolves to another chat")
            requested.set()
            return await self._limit(client.send_message(entity, text, link_preview=False))

        # A flood-wait means "not sent", so retrying is safe; a long one is not slept on.
        sent = await self._retry(send, self.send_wait)
        if sent is None:  # Telethon found no message in the reply to its request
            raise BridgeError("Telegram accepted the request but returned no message")
        return make_event_id(_msg_ts(sent), str(chat_id), int(sent.id))
