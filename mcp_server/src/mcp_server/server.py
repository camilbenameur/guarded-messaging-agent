"""MCP server exposing the store to MCP clients over streamable HTTP.

Transport: streamable HTTP on port 8808 (stdio doesn't fit a
container). Built with the official Python MCP SDK (`mcp` package,
`mcp.server.mcpserver.MCPServer`). The MCPServer-produced ASGI app is extended with
a plain `/health` route so the DoD's `curl localhost:8808/health` has
something to hit even though the MCP SDK's app doesn't expose one natively.

Tool classes:
- read (no side effects): `list_chats`, `list_messages`, `search_messages`,
  `get_message_context`, `get_media`.
- propose (no side effects, return text): `draft_reply`, `analyze_conversation`,
  `summarize_chat` — backed by a `DraftClient` (see `mcp_server.draft_client`).
- act (gated, always): `send_message` — every call flows through the
  `mcp_server.gate.SendGate` (policy evaluation + allowlist + rate limit +
  human approval queue + kill switch + audit). Nothing else in this package
  touches the gate's send path or `Bridge.send_text` — the gate module is
  the only sanctioned caller of the bridge.

`create_mcp_server` takes `store`/`draft_client`/`bridge` as constructor-style
arguments (dependency injection) so
tests can bind a fresh `Store` + `MockDraft` + `FakeBridge` per run instead of
touching a process-global. With `bridge=None` (no `BRIDGE` configured) the gate
fails closed: nothing can auto-send, and queued sends can't be released.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from shared.bridge import Bridge
from shared.bridge_factory import build_bridge
from shared.store import DEFAULT_DB_PATH, Store
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mcp_server.draft_client import DraftClient, IncompleteAnswer, build_default_draft_client
from mcp_server.gate import KILL_SWITCH_ENV, SendGate, kill_switch_on

logger = logging.getLogger(__name__)

SERVER_NAME = "messaging-agent-mcp"
STREAMABLE_HTTP_PATH = "/mcp"
#: Longest text Telegram takes as one message.
MAX_MESSAGE_CHARS = 4096


def _is_peer_id(chat_id: str) -> bool:
    """Whether `TelethonBridge` could address `chat_id` (a numeric peer id)."""
    try:
        int(chat_id)
    except ValueError:
        return False
    return True


@contextmanager
def _incomplete_is_a_tool_error() -> Iterator[None]:
    """Show the client why there is no text (the SDK hides other exceptions)."""
    try:
        yield
    except IncompleteAnswer as exc:
        raise ToolError(str(exc)) from exc


def create_mcp_server(
    store: Store,
    draft_client: DraftClient | None = None,
    bridge: Bridge | None = None,
) -> MCPServer:
    """Build the `MCPServer` instance with every tool bound to `store` (and
    `draft_client`, defaulting to the env-selected client when omitted) via closure.
    `bridge` feeds the send gate only — no other tool can reach it.
    """
    if draft_client is None:
        draft_client = build_default_draft_client()
    send_gate = SendGate(store, bridge=bridge)

    def is_known_chat(chat_id: str) -> bool:
        return store.get_chat(chat_id) is not None or bool(
            store.list_messages(chat_id, limit=1)
        )

    def require_chat(chat_id: str) -> None:
        if not is_known_chat(chat_id):
            raise ToolError(f"unknown chat_id {chat_id!r}: use one from list_chats")

    def unsendable(chat_id: str, text: str) -> str | None:
        """Why this request could never be sent, or None. An unknown numeric id
        is not a reason: a first contact goes to the queue like any send.
        """
        if not text.strip():
            return "the text is empty"
        if len(text) > MAX_MESSAGE_CHARS:
            return f"the text is {len(text)} characters, over the {MAX_MESSAGE_CHARS} limit"
        if not is_known_chat(chat_id) and not _is_peer_id(chat_id):
            return f"unknown chat_id {chat_id!r}: use one from list_chats"
        return None

    def thread_for_draft(chat_id: str, limit: int) -> list[dict[str, Any]]:
        """The last `limit` messages in reading order: the store lists them
        newest first, and a model reads a conversation top to bottom.
        """
        return list(reversed(store.list_messages(chat_id, limit=limit)))

    mcp = MCPServer(SERVER_NAME)

    # -- read tools (no side effects) ----------------------------------------

    @mcp.tool()
    def list_chats() -> list[dict[str, Any]]:
        """List every known chat (chat_id, name, is_group, policy). Call this
        first when you don't already have a chat_id — e.g. to let a user pick
        which conversation to work on, or to enumerate chats for a digest.
        """
        return store.list_chats()

    @mcp.tool()
    def list_messages(
        chat_id: str,
        before: int | None = None,
        limit: int = 50,
        before_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch the most recent messages in one chat, newest first. Call this
        to read/catch up on a conversation once you have its chat_id (e.g.
        from list_chats or a search hit). To page further back into history,
        pass `before_id`, the id of the oldest message you got. `before` (a
        ts) jumps to messages older than that second. `limit` is capped at 200.
        """
        require_chat(chat_id)
        if before_id is not None:
            anchor = store.get_message(before_id)
            if anchor is None or anchor["chat_id"] != chat_id:
                raise ToolError(f"no message with id {before_id!r} in chat {chat_id!r}")
        return store.list_messages(chat_id, before=before, limit=limit, before_id=before_id)

    @mcp.tool()
    def search_messages(
        query: str, chat_id: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        """Full-text search over every ingested message (raw text, voice-note
        transcripts, and image captions alike). Call this when you need to
        find where a topic, name, or keyword was mentioned — across all chats,
        or scoped to one via `chat_id` — instead of paging through
        list_messages looking for it by hand.
        """
        if chat_id is not None:
            require_chat(chat_id)
        return store.search(query, chat_id=chat_id, limit=limit)

    @mcp.tool()
    def get_message_context(message_id: str, radius: int = 3) -> list[dict[str, Any]]:
        """Fetch `radius` messages immediately before and after one message in
        its chat, chronologically ordered. Call this right after
        search_messages or list_messages surfaces a message whose meaning
        depends on what was said around it (e.g. a bare "yes" or "confirmed").
        """
        return store.get_context(message_id, radius=radius)

    @mcp.tool()
    def get_media(message_id: str) -> dict[str, Any]:
        """Return where the server stored one message's media, with best-effort
        metadata (duration, mime, dims). Only voice notes and images are
        downloaded; documents and videos are not, so for them there is only the
        name and metadata already in the message. The result is a path on the
        server, not the file's content.
        """
        message = store.get_message(message_id)
        if message is None:
            raise ToolError(f"no message with id {message_id!r}")
        media_path = message.get("media_path")
        if media_path is None:
            modality = message["modality"]
            if modality == "text":
                raise ToolError(f"message {message_id!r} has no attached media")
            raise ToolError(
                f"the {modality} file of message {message_id!r} was not downloaded "
                "(only voice notes and images within the size cap are)"
            )
        return {
            "message_id": message_id,
            "media_path": media_path,
            "media_meta": message.get("media_meta") or {},
        }

    # -- propose tools (no side effects, return text) ------------------------

    @mcp.tool()
    def draft_reply(chat_id: str, instructions: str, limit: int = 20) -> str:
        """Propose a reply for a chat WITHOUT sending it. Call this when asked
        to suggest, compose, or draft a response that a human will review and
        send themselves — never as a way to actually deliver a message (that
        is send_message, which is gated). Returns the proposed text only; the
        attempt is recorded in the audit log.
        """
        require_chat(chat_id)
        thread = thread_for_draft(chat_id, limit)
        with _incomplete_is_a_tool_error():
            draft = draft_client.draft_reply(thread, instructions)
        store.append_audit(
            "draft", chat_id, {"instructions": instructions, "draft": draft.text}
        )
        return draft.text

    @mcp.tool()
    def analyze_conversation(chat_id: str, limit: int = 30) -> str:
        """Assess a chat's tone, urgency, and open questions/action items
        WITHOUT taking any action. Call this when asked to judge how a
        conversation is going, or whether it needs attention, before deciding
        whether to draft a reply, summarize it, or escalate.
        """
        require_chat(chat_id)
        thread = thread_for_draft(chat_id, limit)
        with _incomplete_is_a_tool_error():
            analysis = draft_client.analyze(thread)
        store.append_audit("analyze", chat_id, {"analysis": analysis.text})
        return analysis.text

    @mcp.tool()
    def summarize_chat(chat_id: str, limit: int = 50) -> str:
        """Summarize a chat's recent history into a short digest. Call this
        for "what did I miss" or daily-digest style requests instead of
        re-reading every message from list_messages yourself.
        """
        require_chat(chat_id)
        thread = thread_for_draft(chat_id, limit)
        with _incomplete_is_a_tool_error():
            summary = draft_client.summarize(thread)
        store.append_audit("summarize", chat_id, {"summary": summary.text})
        return summary.text

    # -- act tools (gated, always) -------------------------------------------

    @mcp.tool()
    def send_message(chat_id: str, text: str) -> str:
        """Send a text message to a chat. GATED — every call flows through
        the send gate: per-chat policy (mode + allow_when/never_when),
        allowlist, rate limit, kill switch, and a human approval queue. Only
        an explicit auto-mode policy pass sends immediately; anything else is
        parked for a human to release via `python -m mcp_server.approve <id>`
        — a queued result is success ("awaiting approval"), not an error.
        Every outcome is audit-logged inside the gate. This is the ONLY
        sanctioned path to sending; never try to reach the bridge directly.
        """
        reason = unsendable(chat_id, text)
        if reason is None:
            result = send_gate.request_send(chat_id, text)
        else:
            result = send_gate.refuse_request(chat_id, text, reason)
        if result.status == "sent":
            return f"sent: message_id={result.message_id}"
        if result.status == "queued":
            return (
                f"queued for human approval: queue_id={result.queue_id} "
                f"(reason: {result.reason})"
            )
        # ToolError, not a bare exception: the SDK hides the text of any other
        # exception from the client, and the model must see why a send was denied.
        raise ToolError(f"send denied: {result.reason}")

    return mcp


def _log_kill_switch() -> None:
    """Say at startup which way the switch is for this process: it does not read
    `.env`, so a switch set there, or on the approval console, does not reach it.
    A warning, because uvicorn's log setup drops this module's INFO lines.
    """
    if kill_switch_on():
        logger.warning("%s is on: this server refuses every send", KILL_SWITCH_ENV)
    else:
        logger.warning(
            "%s is off in this server's environment: chats in auto mode send without approval",
            KILL_SWITCH_ENV,
        )


def build_asgi_app(
    store: Store | None = None,
    draft_client: DraftClient | None = None,
    bridge: Bridge | None = None,
) -> Starlette:
    """Build the full ASGI app: the MCP streamable-HTTP app plus a `/health`
    route. Used both by tests (with an injected tmp `Store`/`MockDraft`) and
    by the real entrypoint (`build_asgi_app` with no args, run via
    `uvicorn mcp_server.server:build_asgi_app --factory` — see the
    Dockerfile). Building lazily behind a factory, rather than a module-level
    `app` object, avoids touching the store's default `/store` path as a
    side effect of merely importing this module (e.g. during test collection).
    """
    if store is None:
        store = Store(os.environ.get("STORE_DB_PATH") or DEFAULT_DB_PATH)
        if bridge is None:  # real entrypoint only: tests inject their own store/bridge
            bridge = build_bridge()

    _log_kill_switch()
    mcp = create_mcp_server(store, draft_client, bridge)
    app = mcp.streamable_http_app(
        stateless_http=True,
        streamable_http_path=STREAMABLE_HTTP_PATH,
    )

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    # Inserted ahead of the MCP app's own routes so it's matched first.
    app.router.routes.insert(0, Route("/health", health, methods=["GET"]))
    return app
