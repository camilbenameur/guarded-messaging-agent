"""MCP tool layer, in process, with a bridge wired in.

`test_server.py` talks to the server over HTTP but builds it without a bridge,
so a message can never actually leave there. These tests call the tools of
`create_mcp_server(store, draft, bridge)` directly (the same call path the SDK
uses) and check what the tool layer adds on top of the store and the gate:
the `sent` / `queued` / `denied` mapping, the bridge wiring, the audit rows of
the propose tools and the arguments of the read tools.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from shared.fake_bridge import FakeBridge
from shared.store import Message, Store

from mcp_server.draft_client import IncompleteAnswer, MockDraft
from mcp_server.gate import KILL_SWITCH_ENV
from mcp_server.server import create_mcp_server

SCENARIO = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "scenario.json"


def call(mcp: MCPServer, name: str, **arguments: Any) -> list[str]:
    """Text of every content block the tool returned (one block per list item)."""
    result = asyncio.run(mcp.call_tool(name, arguments))
    return [block.text for block in result.content]


def rows(mcp: MCPServer, name: str, **arguments: Any) -> list[dict[str, Any]]:
    return [json.loads(text) for text in call(mcp, name, **arguments)]


def _msg(i: int, chat: str = "chat-1", text: str | None = None, **kw: Any) -> Message:
    return Message(
        id=f"m{i}",
        chat_id=chat,
        sender_id="alice",
        ts=1_700_000_000 + i * 10,
        direction="in",
        modality=kw.pop("modality", "text"),
        content_text=text if text is not None else f"message number {i}",
        processed=1,
        **kw,
    )


@pytest.fixture
def store(tmp_path: Path) -> Store:
    s = Store(tmp_path / "messages.db")
    s.upsert_chat("chat-1", name="Alice", is_group=False)
    s.upsert_chat("chat-2", name="Team", is_group=True)
    for i in range(1, 8):
        s.upsert_message(_msg(i))
    s.upsert_message(_msg(20, chat="chat-2", text="message number 3 in the team chat"))
    return s


@pytest.fixture
def bridge() -> FakeBridge:
    return FakeBridge(SCENARIO)


@pytest.fixture
def mcp(store: Store, bridge: FakeBridge) -> MCPServer:
    return create_mcp_server(store, MockDraft(), bridge)


AUTO = {
    "mode": "auto",
    "auto_reply": {"enabled": True},
    "rate_limit": {"max_auto_per_hour": 5},
}


# -- send_message: the mapping from gate results to tool results -------------------


def test_auto_policy_send_goes_through_the_bridge_and_reports_the_message_id(
    mcp: MCPServer, store: Store, bridge: FakeBridge
) -> None:
    store.set_policy("chat-1", AUTO)
    (out,) = call(mcp, "send_message", chat_id="chat-1", text="see you at noon")

    assert out == "sent: message_id=fake-out-1"
    assert bridge.outbox == [{"id": "fake-out-1", "chat_id": "chat-1", "text": "see you at noon"}]
    audit = [r for r in store.list_audit(chat_id="chat-1") if r["action"] == "send"]
    assert [r["approved_by"] for r in audit] == ["auto-policy"]


def test_queued_send_is_a_success_result_and_never_reaches_the_bridge(
    mcp: MCPServer, store: Store, bridge: FakeBridge
) -> None:
    (out,) = call(mcp, "send_message", chat_id="chat-1", text="needs a human")
    assert out.startswith("queued for human approval: queue_id=")
    assert bridge.outbox == []
    assert len(store.list_queued_sends()) == 1


def test_kill_switch_makes_the_tool_fail_instead_of_looking_like_a_success(
    mcp: MCPServer, store: Store, bridge: FakeBridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.set_policy("chat-1", AUTO)
    monkeypatch.setenv(KILL_SWITCH_ENV, "1")

    with pytest.raises(ToolError, match="send denied"):
        call(mcp, "send_message", chat_id="chat-1", text="hello")
    assert bridge.outbox == []
    assert [r["action"] for r in store.list_audit(chat_id="chat-1")] == ["send_denied"]


def test_malformed_policy_makes_the_tool_fail(
    mcp: MCPServer, store: Store, bridge: FakeBridge
) -> None:
    store.set_policy("chat-1", {"mode": "banana"})
    with pytest.raises(ToolError, match="send denied"):
        call(mcp, "send_message", chat_id="chat-1", text="hello")
    assert bridge.outbox == []


def test_server_without_a_bridge_queues_even_an_auto_policy_send(
    store: Store, bridge: FakeBridge
) -> None:
    store.set_policy("chat-1", AUTO)
    (out,) = call(
        create_mcp_server(store, MockDraft(), None), "send_message", chat_id="chat-1", text="hello"
    )
    assert out.startswith("queued for human approval")
    assert bridge.outbox == []


# -- propose tools: no send, one audit row each ---------------------------------------


@pytest.mark.parametrize(
    ("tool", "action", "key"),
    [
        ("draft_reply", "draft", "draft"),
        ("analyze_conversation", "analyze", "analysis"),
        ("summarize_chat", "summarize", "summary"),
    ],
)
def test_propose_tools_write_one_audit_row_and_send_nothing(
    mcp: MCPServer, store: Store, bridge: FakeBridge, tool: str, action: str, key: str
) -> None:
    args = {"instructions": "be brief"} if tool == "draft_reply" else {}
    (out,) = call(mcp, tool, chat_id="chat-1", **args)

    audit = [r for r in store.list_audit(chat_id="chat-1") if r["action"] == action]
    assert len(audit) == 1 and audit[0]["payload"][key] == out
    assert bridge.outbox == [] and store.list_queued_sends() == []


class _RecordingDraft(MockDraft):
    def __init__(self) -> None:
        self.threads: list[list[str]] = []

    def _record(self, thread: list[dict[str, Any]]) -> None:
        self.threads.append([m["id"] for m in thread])

    def draft_reply(self, thread, instructions):
        self._record(thread)
        return super().draft_reply(thread, instructions)

    def analyze(self, thread):
        self._record(thread)
        return super().analyze(thread)

    def summarize(self, thread):
        self._record(thread)
        return super().summarize(thread)


def test_propose_tools_hand_the_model_the_latest_messages_oldest_first(store: Store) -> None:
    draft = _RecordingDraft()
    mcp = create_mcp_server(store, draft, None)
    call(mcp, "draft_reply", chat_id="chat-1", instructions="x", limit=3)
    call(mcp, "analyze_conversation", chat_id="chat-1", limit=3)
    call(mcp, "summarize_chat", chat_id="chat-1", limit=3)
    assert draft.threads == [["m5", "m6", "m7"]] * 3


def test_an_unfinished_answer_fails_the_tool_and_is_not_audited(store: Store) -> None:
    class Cut(MockDraft):
        def draft_reply(self, thread, instructions):
            raise IncompleteAnswer("stop_reason=max_tokens")

    with pytest.raises(ToolError, match="max_tokens"):
        mcp = create_mcp_server(store, Cut(), None)
        call(mcp, "draft_reply", chat_id="chat-1", instructions="x")
    assert store.list_audit(chat_id="chat-1") == []


# -- read tools: every argument is honoured -------------------------------------------


def test_list_chats_returns_every_chat_with_its_group_flag(mcp: MCPServer) -> None:
    chats = {c["chat_id"]: c for c in rows(mcp, "list_chats")}
    assert chats["chat-1"]["is_group"] is False and chats["chat-2"]["is_group"] is True


def test_list_messages_honours_before_and_limit(mcp: MCPServer) -> None:
    newest = rows(mcp, "list_messages", chat_id="chat-1", limit=3)
    assert [m["id"] for m in newest] == ["m7", "m6", "m5"]

    older = rows(mcp, "list_messages", chat_id="chat-1", before=newest[-1]["ts"], limit=3)
    assert [m["id"] for m in older] == ["m4", "m3", "m2"]

    by_id = rows(mcp, "list_messages", chat_id="chat-1", before_id="m5", limit=3)
    assert by_id == older


def test_list_messages_pages_within_one_second(mcp: MCPServer, store: Store) -> None:
    for i in (40, 41, 42):
        store.upsert_message(
            Message(f"m{i}", "chat-3", "alice", 1_700_000_000, "in", "text", "album", processed=1)
        )
    first = rows(mcp, "list_messages", chat_id="chat-3", limit=2)
    last = first[-1]
    rest = rows(
        mcp, "list_messages", chat_id="chat-3", before=last["ts"], before_id=last["id"], limit=2
    )
    assert [m["id"] for m in first + rest] == ["m42", "m41", "m40"]


def test_search_messages_can_be_scoped_to_one_chat(mcp: MCPServer) -> None:
    everywhere = {m["id"] for m in rows(mcp, "search_messages", query="number 3")}
    assert everywhere == {"m3", "m20"}
    scoped = rows(mcp, "search_messages", query="number 3", chat_id="chat-2")
    assert [m["id"] for m in scoped] == ["m20"]


def test_get_message_context_honours_radius(mcp: MCPServer) -> None:
    narrow = [m["id"] for m in rows(mcp, "get_message_context", message_id="m4", radius=1)]
    assert narrow == ["m3", "m4", "m5"]
    wide = [m["id"] for m in rows(mcp, "get_message_context", message_id="m4", radius=3)]
    assert wide == ["m1", "m2", "m3", "m4", "m5", "m6", "m7"]


def test_get_media_returns_path_and_meta_or_a_clear_error(mcp: MCPServer, store: Store) -> None:
    store.upsert_message(
        _msg(30, modality="image", media_path="/data/media/m30", media_meta={"mime": "image/png"})
    )
    (out,) = call(mcp, "get_media", message_id="m30")
    assert json.loads(out) == {
        "message_id": "m30",
        "media_path": "/data/media/m30",
        "media_meta": {"mime": "image/png"},
    }
    with pytest.raises(ToolError, match="no attached media"):
        call(mcp, "get_media", message_id="m1")
    with pytest.raises(ToolError, match="no message"):
        call(mcp, "get_media", message_id="nope")


@pytest.mark.parametrize("modality", ["doc", "video", "image"])
def test_get_media_says_when_a_file_was_not_downloaded(
    mcp: MCPServer, store: Store, modality: str
) -> None:
    store.upsert_message(_msg(31, modality=modality))
    with pytest.raises(ToolError, match="not downloaded"):
        call(mcp, "get_media", message_id="m31")


@pytest.mark.parametrize(
    ("chat_id", "text", "why"),
    [
        ("Alice", "yes", "unknown chat_id"),
        ("chat-1", "  \n ", "empty"),
        ("chat-1", "x" * 4097, "4096"),
    ],
)
def test_a_send_that_could_never_leave_is_denied_instead_of_queued(
    mcp: MCPServer, store: Store, bridge: FakeBridge, chat_id: str, text: str, why: str
) -> None:
    store.set_policy("chat-1", AUTO)
    with pytest.raises(ToolError, match=f"send denied: .*{why}"):
        call(mcp, "send_message", chat_id=chat_id, text=text)
    assert bridge.outbox == [] and store.list_queued_sends() == []
    assert [r["action"] for r in store.list_audit(chat_id=chat_id)] == ["send_denied"]


def test_a_first_contact_by_peer_id_is_still_queued(mcp: MCPServer, store: Store) -> None:
    (out,) = call(mcp, "send_message", chat_id="+33600000000", text="x" * 4096)
    assert out.startswith("queued for human approval")


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("list_messages", {}),
        ("search_messages", {"query": "message"}),
        ("draft_reply", {"instructions": "be brief"}),
        ("analyze_conversation", {}),
        ("summarize_chat", {}),
    ],
)
def test_read_and_propose_tools_refuse_an_unknown_chat(
    mcp: MCPServer, store: Store, tool: str, args: dict[str, str]
) -> None:
    with pytest.raises(ToolError, match="unknown chat_id"):
        call(mcp, tool, chat_id="Alice", **args)
    assert store.list_audit(chat_id="Alice") == []


def test_propose_tools_give_the_latest_messages_in_reading_order(store: Store) -> None:
    draft = _RecordingDraft()
    mcp = create_mcp_server(store, draft, None)
    call(mcp, "draft_reply", chat_id="chat-1", instructions="be brief", limit=3)
    call(mcp, "analyze_conversation", chat_id="chat-1", limit=3)
    call(mcp, "summarize_chat", chat_id="chat-1", limit=3)

    assert draft.threads == [["m5", "m6", "m7"]] * 3


def test_list_messages_pages_by_id_within_one_chat(mcp: MCPServer) -> None:
    older = rows(mcp, "list_messages", chat_id="chat-1", before_id="m5", limit=3)
    assert [m["id"] for m in older] == ["m4", "m3", "m2"]
    for unknown in ("nope", "m20"):  # m20 belongs to chat-2
        with pytest.raises(ToolError, match="no message with id"):
            call(mcp, "list_messages", chat_id="chat-1", before_id=unknown)


@pytest.mark.parametrize("asked, got", [(-1, 0), (0, 0), (10**9, 200)])
def test_tool_limits_are_bounded(
    mcp: MCPServer, store: Store, monkeypatch: pytest.MonkeyPatch, asked: int, got: int
) -> None:
    """SQLite reads a negative LIMIT as "all rows", and the model picks the number."""
    for i in range(100, 320):
        store.upsert_message(_msg(i))
    read: list[int] = []
    list_messages = store.list_messages

    def spy(chat_id: str, **kw: Any) -> list[dict[str, Any]]:
        found = list_messages(chat_id, **kw)
        read.append(len(found))
        return found

    monkeypatch.setattr(store, "list_messages", spy)
    listed = rows(mcp, "list_messages", chat_id="chat-1", limit=asked)
    assert len([r for r in listed if r != []]) == got  # an empty list comes as one "[]"
    hits = rows(mcp, "search_messages", query="message", limit=asked)
    assert len([r for r in hits if r != []]) == got
    call(mcp, "draft_reply", chat_id="chat-1", instructions="yes", limit=asked)
    call(mcp, "analyze_conversation", chat_id="chat-1", limit=asked)
    call(mcp, "summarize_chat", chat_id="chat-1", limit=asked)
    assert read == [got] * 4


@pytest.mark.parametrize("asked, got", [(-1, 1), (10**9, 101)])
def test_context_radius_is_bounded(mcp: MCPServer, store: Store, asked: int, got: int) -> None:
    for i in range(100, 320):
        store.upsert_message(_msg(i))
    assert len(rows(mcp, "get_message_context", message_id="m200", radius=asked)) == got
