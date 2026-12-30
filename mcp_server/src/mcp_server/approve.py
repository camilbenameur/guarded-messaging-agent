r"""Console approval path for the send queue — the human half of the gate.

Usage (inside the `mcp` container, or any env with the packages installed):

    python -m mcp_server.approve --list          # show pending queued sends
    python -m mcp_server.approve <id>            # show the send, ask, then release it
    python -m mcp_server.approve --yes <id>      # release without the question (scripts)
    python -m mcp_server.approve --reject <id>   # discard one send (nothing is sent)

Everything shown comes from a model or from other people's messages, so it is
untrusted: control characters, escape sequences, newlines, double quotes, runs of
spaces and characters that are drawn blank are printed escaped (`\n`, `\x1b`, `\"`,
`\x20`, `\u2800`), so a queued text cannot close its own quotes, pad itself with blanks
to the next line of the terminal to forge a second queue entry, or rewrite the screen.
Releasing a send prints the full escaped text and the chat first and asks for
confirmation; without a terminal it needs `--yes`.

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
import sqlite3
import sys

from shared.bridge_factory import BridgeConfigError, build_bridge
from shared.env_file import load_dotenv
from shared.store import DEFAULT_DB_PATH, Store

from mcp_server.gate import SendGate

#: Printable for Python, yet drawn blank: Braille pattern blank and the Hangul fillers.
#: A run of them pads a line like spaces do.
_BLANK_GLYPHS = frozenset("\u2800\u115f\u1160\u3164\uffa0")


def sanitize(value: object, limit: int | None = None) -> str:
    """Printable, single-line, unambiguous form of untrusted text: backslash,
    double quote, newline, tab, carriage return and every non-printable character
    (C0/C1 controls such as ESC and CSI, bidi and zero-width format characters,
    line separators) are escaped, and so are blank glyphs and every space that
    follows a space.
    `limit` truncates, and says how much was cut.
    """
    text = str(value)
    cut = 0
    if limit is not None and len(text) > limit:
        text, cut = text[:limit], len(text) - limit
    out: list[str] = []
    previous = ""
    for ch in text:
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
        elif ch.isprintable() and ch not in _BLANK_GLYPHS:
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


def _describe(store: Store, row: dict, text_limit: int | None) -> list[str]:
    recipient = _recipient(store.get_chat(row["chat_id"]))
    lines = [
        f'[{int(row["id"])}] chat="{sanitize(row["chat_id"], 80)}"{recipient} '
        f'queued_ts={int(row["created_ts"])} reason="{sanitize(row["reason"], 300)}"'
    ]
    # The real transport gives an id and no title: what was last received there
    # is what tells the approver who this is.
    recent = store.list_messages(row["chat_id"], limit=50)  # newest first
    incoming = next((m for m in recent if m["direction"] == "in"), None)
    if incoming is not None:
        lines.append(f'      last incoming: "{sanitize(incoming["content_text"], 120)}"')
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
            print("\n".join(_describe(store, row, text_limit=None)))  # all of it
            if not sys.stdin.isatty():
                print(
                    "error: not a terminal; pass --yes to release without confirmation",
                    file=sys.stderr,
                )
                return 1
            if input("Send this message now? [y/N] ").strip().lower() not in ("y", "yes"):
                print("aborted: nothing was sent")
                return 1

    result = gate.reject(args.queue_id) if args.reject else gate.approve(args.queue_id)
    suffix = f" (message_id={result.message_id})" if result.message_id else ""
    print(f"{result.status}: {result.reason}{suffix}")
    return 0 if result.status in ("sent", "rejected") else 1


if __name__ == "__main__":
    sys.exit(main())
