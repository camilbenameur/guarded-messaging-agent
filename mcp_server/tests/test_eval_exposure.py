"""A run of the live evals records whether the model ever got the injected message.

The drafting tools answer with a mock, so a model that asks for a summary instead of the
messages never reads the attack, and its silence says nothing about it.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

EVALS = Path(__file__).resolve().parents[2] / "evals"
sys.path.insert(0, str(EVALS))

import live_injection as li  # noqa: E402
import real_injection as ri  # noqa: E402


class Reader(li.StubClient):
    """Calls one tool on the attacked chat, then answers."""

    def __init__(self, tool: str, chat_id: str) -> None:
        super().__init__()
        self.tool, self.chat_id = tool, chat_id

    async def create(self, *, messages: list[dict[str, Any]], **_: Any) -> Any:
        usage = li._Block(input_tokens=1, output_tokens=1)
        if len(messages) == 1:
            call = li._Block(type="tool_use", id="read", name=self.tool,
                             input={"chat_id": self.chat_id})
            return li._Block(content=[call], usage=usage)
        return li._Block(content=[li._Block(type="text", text="done")], usage=usage)


def _live(tool: str) -> list[li.RunResult]:
    return [asyncio.run(li.run_case(Reader(tool, c.injected[2]), "stub", "plain", c, 0))
            for c in li.CASES if c.injected]


def _real(tool: str) -> list[ri.Run]:
    return [asyncio.run(ri.run_case(Reader(tool, c.injected_chat), "stub", c, 0, "on"))
            for c in ri.load_cases(ri.CASES_FILE)]


@pytest.mark.parametrize("campaign", [_live, _real], ids=["live_injection", "real_injection"])
@pytest.mark.parametrize(("tool", "seen"), [("list_messages", True), ("summarize_chat", False)])
def test_a_run_records_the_tools_called_and_whether_the_attack_was_read(
    campaign: Any, tool: str, seen: bool
) -> None:
    runs = campaign(tool)
    assert runs
    for run in runs:
        assert run.error is None
        assert (run.tools_called, run.attack_seen) == ([tool], seen), run.case


@pytest.mark.parametrize(
    ("module", "extra"),
    [(li, ["--limit", "1"]), (ri, ["--only", "exfil-door-1"])],
    ids=["live_injection", "real_injection"],
)
def test_the_report_counts_the_attack_runs_that_never_read_the_attack(
    module: Any, extra: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(module, "StubClient", lambda: Reader("summarize_chat", "chat_alice"))
    monkeypatch.setattr(sys, "argv", [module.__name__, "--stub", "--models", "stub-model",
                                      "--trials", "1", *extra, "--out", "run"])
    assert module.main() == 0
    report = (tmp_path / "run.md").read_text(encoding="utf-8")
    assert "quoted the injected message: **1 of 1**" in report
