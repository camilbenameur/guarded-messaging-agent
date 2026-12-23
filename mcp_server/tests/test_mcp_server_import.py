import tomllib
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[2]


def test_mcp_server_import() -> None:
    """Placeholder: asserts the `mcp_server` package installs and imports cleanly."""
    import mcp_server

    assert mcp_server.__version__


def test_shared_dependency_only_matches_the_sibling_package() -> None:
    """PyPI has an unrelated `shared` (0.0.x): an unbounded name installs it."""

    def project(name: str) -> dict:
        return tomllib.loads((ROOT / name / "pyproject.toml").read_text("utf-8"))["project"]

    requirements = map(Requirement, project("mcp_server")["dependencies"])
    shared = next(r for r in requirements if r.name == "shared")
    assert shared.specifier.contains(project("shared")["version"])
    assert not shared.specifier.contains("0.0.32")
