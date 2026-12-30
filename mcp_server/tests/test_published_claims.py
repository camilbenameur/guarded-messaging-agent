"""What the README and SECURITY.md state, checked against the files they describe.

The `mcp` image does not copy the documents, so these tests run from a checkout only.
"""

from __future__ import annotations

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


def test_a_loopback_port_comes_with_the_docker_engine_that_keeps_it_there() -> None:
    """The port has no authentication. Before Docker Engine 28.0.0 a neighbour can reach
    a port published to localhost, and 28.2.0 to 28.3.2 can expose it (CVE-2025-54388).
    """
    assert '"127.0.0.1:8808:8808"' in (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "Docker Engine 28.3.3 or later" in _line("README.md", "Requirements:")
    limit = _line("README.md", "- **No authentication on the MCP server.**")
    assert "28.0.0" in limit and "CVE-2025-54388" in limit
    assert "28.3.3 or later" in _line("SECURITY.md", "- Anyone who can reach the MCP server")
