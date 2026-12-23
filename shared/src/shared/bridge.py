"""Bridge protocol: the transport-agnostic seam between the messaging transport
(Telegram/Telethon) and the ingestion worker.

This is a deliberately small interface: both transports and every test suite
depend on it, so extend it with care.

Implementations:
- `FakeBridge` (`shared.fake_bridge`) — fixture replay, used by every
  test suite in this repo.
- `TelethonBridge` — real Telegram transport (not implemented yet).

`send_text` is only ever called from the gated send path (`mcp_server.gate`); nothing else
in this codebase should import it directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol


@dataclass(frozen=True)
class BridgeEvent:
    """One inbound or outbound message, normalized to a transport-agnostic shape."""

    id: str  # transport message id (unique)
    chat_id: str
    sender_id: str
    ts: int  # epoch seconds
    direction: Literal["in", "out"]
    modality: Literal["text", "audio", "image", "doc", "video"]
    text: str | None  # set for text messages
    media_ref: str | None  # opaque ref the bridge can resolve to bytes
    media_meta: dict  # duration, mime, dims... best-effort from transport
    # True for a group or supergroup, False for a one-to-one chat, None when the
    # transport does not know. The ingest worker stores it on the chat row, and the
    # send gate's `never_when.is_group` rule reads it from there.
    is_group: bool | None = None


class PermanentMediaError(RuntimeError):
    """A message's media can never be fetched (over the size cap, no
    downloadable data): retrying the same ref cannot succeed. `reason` is a short
    label the ingest worker puts in the stored row.
    """

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class SendOutcomeUnknown(RuntimeError):
    """`send_text` failed in a way that does not say whether the message was
    delivered: it must not be sent again without a human looking at the chat.
    Any other error from `send_text` means it did not leave.
    """


class Bridge(Protocol):
    """The interface the ingestion worker (and gated send path) code against.

    Never call a transport SDK (Telethon, etc.) directly outside an
    implementation of this protocol.
    """

    def poll(self, after: str | None) -> list[BridgeEvent]: ...

    def download_media(self, media_ref: str) -> bytes: ...

    def send_text(self, chat_id: str, text: str) -> str: ...  # returns sent message id
