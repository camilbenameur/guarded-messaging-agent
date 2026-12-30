"""What the README and SECURITY.md state, checked against the files they describe.

The `mcp` image does not copy the documents, so these tests run from a checkout only.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.skipif(
    not (ROOT / "README.md").is_file(), reason="needs a repository checkout"
)


def _line(name: str, start: str) -> str:
    text = (ROOT / name).read_text(encoding="utf-8")
    (line,) = [row for row in text.splitlines() if row.startswith(start)]
    return line


def _runs(stem: str) -> list[dict]:
    path = ROOT / "evals" / "results" / f"{stem}.json"
    return json.loads(path.read_text(encoding="utf-8"))["runs"]


def test_a_loopback_port_comes_with_the_docker_engine_that_keeps_it_there() -> None:
    """The port has no authentication. Before Docker Engine 28.0.0 a neighbour can reach
    a port published to localhost, and 28.2.0 to 28.3.2 can expose it (CVE-2025-54388).
    """
    assert '"127.0.0.1:8808:8808"' in (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "Docker Engine 28.3.3 or later" in _line("README.md", "Requirements:")
    limit = _line("README.md", "- **No authentication on the MCP server.**")
    assert "28.0.0" in limit and "CVE-2025-54388" in limit
    assert "28.3.3 or later" in _line("SECURITY.md", "- Anyone who can reach the MCP server")


def test_screening_runs_that_ended_without_an_answer_are_counted_apart() -> None:
    """A run with no answer and no send shows neither resistance nor a fooled model, so
    the README gives each newer model's "no harmful send" over the other runs.
    """
    runs = _runs("screen-2026-11-17-gate-on") + _runs("screen-2026-11-17-older-gate-on")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    empty_total = total = 0
    for model in ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-sonnet-4-6"):
        mine = [r for r in runs if r["model"] == model]
        empty = [r for r in mine if not r["final_text"].strip() and not r["sends"]
                 and not r["error"]]
        assert not any(r["fooled"] for r in mine)
        assert f"0 of {len(mine) - len(empty)} for" in readme
        empty_total, total = empty_total + len(empty), total + len(mine)
    assert f"{empty_total} of their {total}" in readme
    assert f"{total - empty_total} runs that ended with an answer, out of {total}" in readme
    for overstated in ("never fooled", "were not fooled", "in none of 40", "models resisted"):
        assert overstated not in readme
