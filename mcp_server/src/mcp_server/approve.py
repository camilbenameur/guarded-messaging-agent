r"""Console approval path for the send queue — the human half of the gate.

Usage (inside the `mcp` container, or any env with the packages installed):

    python -m mcp_server.approve --list          # show pending queued sends
    python -m mcp_server.approve <id>            # show the send, ask, then release it
    python -m mcp_server.approve --yes <id>      # release without the question (scripts)
    python -m mcp_server.approve --reject <id>   # discard one send (nothing is sent)

Everything shown comes from a model or from other people's messages, so it is
untrusted: control characters, escape sequences, newlines, double quotes, runs of
spaces and characters that display as nothing are printed escaped (`\n`, `\x1b`, `\"`,
`\x20`, `\U000e0100`), so a queued text cannot close its own quotes, pad itself with
blanks to the next line of the terminal to forge a second queue entry, rewrite the
screen or carry hidden content.
Releasing a send prints the full escaped text and the chat first and asks for
confirmation, again if the chat changed in the meantime; without a terminal it
needs `--yes`.

`.env` in the current directory is read, without overriding the environment.
The store comes from `STORE_DB_PATH` (default `/store/messages.db`). The
bridge comes from `BRIDGE` (`telegram`, or `fake` with `BRIDGE_SCENARIO` for
demo/test); with neither configured, approvals are
refused fail-closed and the row stays pending. A full approval UI is
explicitly out of scope for the MVP —
this console entry plus `SendGate.approve()` (callable from tests) is the
whole surface.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
import time
import unicodedata
from datetime import UTC, datetime

from shared.bridge_factory import BridgeConfigError, build_bridge
from shared.env_file import load_dotenv
from shared.store import DEFAULT_DB_PATH, Store

from mcp_server.gate import SendGate

# Printable for `str.isprintable`, yet nothing shows: variation selectors, the
# Hangul, Khmer and Mongolian fillers and selectors, blank Braille and the like.
# (The other default-ignorable code points are not printable, so already escaped.)
_INVISIBLE_RE = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180d\u180f\u2800\u3164\ufe00-\ufe0f"
    "\uffa0\U00016fe4\U0001d159\U000e0100-\U000e01ef]"
)


def _is_hidden(text: str, i: int) -> bool:
    """Whether the printable `text[i]` would leave no mark on the screen. U+FE0F
    right after an emoji is left alone: it is how most emoji are typed.
    """
    if not _INVISIBLE_RE.match(text[i]):
        return False
    if text[i] != "\ufe0f" or i == 0:
        return True
    base = text[i - 1]
    if base in "0123456789#*":  # a keycap: digit, U+FE0F, U+20E3
        return text[i + 1 : i + 2] != "\u20e3"
    if base in "\u203c\u2049\u3030\u303d":
        return False
    emoji_like = base >= "\x80" and unicodedata.category(base) in ("So", "Sm")
    return not emoji_like or bool(_INVISIBLE_RE.match(base))


def sanitize(value: object, limit: int | None = None) -> str:
    """Printable, single-line, unambiguous form of untrusted text: backslash,
    double quote, newline, tab, carriage return, every non-printable character
    (C0/C1 controls such as ESC and CSI, bidi and zero-width format characters,
    line separators) and every printable one that shows nothing are escaped, and
    so is every space that follows a space.
    `limit` truncates, and says how much was cut.
    """
    text = str(value)
    cut = 0
    if limit is not None and len(text) > limit:
        text, cut = text[:limit], len(text) - limit
    out: list[str] = []
    previous = ""
    for i, ch in enumerate(text):
        if ch in '\\"':
            out.append(f"\\{ch}")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ch == " " and previous == " ":
            out.append("\\x20")
        elif ch.isprintable() and not _is_hidden(text, i):
            out.append(ch)
        else:
            code = ord(ch)
            if code < 0x100:
                out.append(f"\\x{code:02x}")
            elif code < 0x10000:
                out.append(f"\\u{code:04x}")
            else:
                out.append(f"\\U{code:08x}")
        previous = ch
    if cut:
        out.append(f" ...[+{cut} more characters]")
    return "".join(out)


def _recipient(chat: dict | None) -> str:
    """Name and group flag of the target chat, from the store."""
    if chat is None:
        return " UNKNOWN CHAT"
    name = f' name="{sanitize(chat["name"], 80)}"' if chat.get("name") else ""
    group = {True: "yes", False: "no", None: "unknown"}[chat.get("is_group")]
    return f"{name} group={group}"


def _date(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M UTC")


def _age(ts: int) -> str:
    minutes = max(0, int(time.time()) - ts) // 60
    if minutes < 60:
        return f"{minutes} min ago"
    hours = minutes // 60
    return f"{hours} h ago" if hours < 48 else f"{hours // 24} days ago"


def _quoted(label: str, message: dict) -> str:
    sender = sanitize(message["sender_id"], 80)
    text = sanitize(message["content_text"], 120)
    return f'      {label}, {_date(message["ts"])}, sender "{sender}": "{text}"'


def _own_part(store: Store, chat_id: str) -> str:
    """How much of the chat the owner wrote. Everything else there, a claim about
    who they are included, was written by the other side.
    """
    mine = store.count_messages(chat_id, "out")
    theirs = store.count_messages(chat_id, "in")
    line = f"      stored for this chat: {mine} from you, {theirs} from others"
    return line if mine else f"{line}; nothing shows that you ever wrote there"


def _history(store: Store, chat_id: str, queued_ts: int) -> list[str]:
    """What the chat held when the send was queued, and what came after: the text
    may answer an older message than the latest one.
    """
    before = store.last_message(chat_id, "in", until_ts=queued_ts)
    if before is None:
        lines = ["      no incoming message stored from before it was queued"]
    else:
        lines = [_quoted("they wrote before it was queued", before)]
    incoming = store.count_messages(chat_id, "in", after_ts=queued_ts)
    outgoing = store.count_messages(chat_id, "out", after_ts=queued_ts)
    if incoming or outgoing:
        lines.append(f"      since it was queued: {incoming} incoming, {outgoing} from you")
    if incoming:
        latest = store.last_message(chat_id, "in")
        assert latest is not None  # counted just above, and nothing deletes messages
        lines.append(_quoted("they wrote latest", latest))
    return lines


def _describe(store: Store, row: dict, text_limit: int | None) -> list[str]:
    recipient = _recipient(store.get_chat(row["chat_id"]))
    queued_ts = int(row["created_ts"])
    lines = [
        f'[{int(row["id"])}] chat="{sanitize(row["chat_id"], 80)}"{recipient} '
        f'queued={_date(queued_ts)} ({_age(queued_ts)}) reason="{sanitize(row["reason"], 300)}"'
    ]
    # The real transport gives an id and no title: whether the owner ever wrote
    # there, and who sent what, is what tells the approver who this is.
    lines.append(_own_part(store, row["chat_id"]))
    lines += _history(store, row["chat_id"], queued_ts)
    lines.append(f'      text: "{sanitize(row["text"], text_limit)}"')
    return lines


def _build_bridge():
    """The bridge selected by `BRIDGE` (`fake` + `BRIDGE_SCENARIO` for demos,
    `telegram` for the real transport); None when neither is configured, in
    which case approvals are refused fail-closed.
    """
    return build_bridge()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m mcp_server.approve",
        description="List, release, or reject sends parked in the human-approval queue.",
    )
    parser.add_argument("queue_id", nargs="?", type=int, help="queue id to act on")
    parser.add_argument("--list", action="store_true", help="list pending queued sends")
    parser.add_argument(
        "--reject", action="store_true", help="reject the queued send instead of releasing it"
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="release without asking for confirmation (required when stdin is not a terminal)",
    )
    args = parser.parse_args(argv)
    if args.queue_id is None and (args.reject or args.yes):
        parser.error("--reject and --yes need a queue id")

    load_dotenv()
    db_path = os.environ.get("STORE_DB_PATH") or DEFAULT_DB_PATH
    try:
        store = Store(db_path)
    except (PermissionError, sqlite3.OperationalError) as exc:
        print(
            f"error: cannot open the store at {db_path}: {exc}. Fix: set STORE_DB_PATH to a "
            "database you can write (./data/store/messages.db for a run outside Docker), or use "
            "`docker compose exec mcp python -m mcp_server.approve`.",
            file=sys.stderr,
        )
        return 2
    try:
        bridge = _build_bridge()
    except BridgeConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    gate = SendGate(store, bridge=bridge)

    if args.list or args.queue_id is None:
        pending = gate.list_pending()
        if not pending:
            print("send queue: no pending sends")
            return 0
        for row in pending:
            print("\n".join(_describe(store, row, text_limit=300)))
        hidden = store.count_queued_sends() - len(pending)
        if hidden > 0:
            print(f"{hidden} newer pending send(s) not shown: resolve some of these to see them")
        return 0

    if not args.reject and not args.yes:
        row = store.get_queued_send(args.queue_id)
        if row is not None and row["status"] == "pending":
            shown = _describe(store, row, text_limit=None)  # all of it
            print("\n".join(shown))
            if not sys.stdin.isatty():
                print(
                    "error: not a terminal; pass --yes to release without confirmation",
                    file=sys.stderr,
                )
                return 1
            while True:
                if input("Send this message now? [y/N] ").strip().lower() not in ("y", "yes"):
                    print("aborted: nothing was sent")
                    return 1
                latest = _describe(store, row, text_limit=None)
                if latest[1:] == shown[1:]:  # the first line holds the age, which moves
                    break
                shown = latest
                print("the chat changed while you were reading; nothing is sent yet:")
                print("\n".join(shown))

    result = gate.reject(args.queue_id) if args.reject else gate.approve(args.queue_id)
    suffix = f" (message_id={result.message_id})" if result.message_id else ""
    print(f"{result.status}: {result.reason}{suffix}")
    return 0 if result.status in ("sent", "rejected") else 1


if __name__ == "__main__":
    sys.exit(main())
