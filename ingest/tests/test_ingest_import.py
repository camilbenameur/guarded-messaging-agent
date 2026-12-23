import tomllib
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[2]


def test_ingest_import() -> None:
    """Placeholder: asserts the `ingest` package installs and imports cleanly."""
    import ingest

    assert ingest.__version__


def test_shared_dependency_only_matches_the_sibling_package() -> None:
    """PyPI has an unrelated `shared` (0.0.x): an unbounded name installs it."""

    def project(name: str) -> dict:
        return tomllib.loads((ROOT / name / "pyproject.toml").read_text("utf-8"))["project"]

    requirements = map(Requirement, project("ingest")["dependencies"])
    shared = next(r for r in requirements if r.name == "shared")
    assert shared.specifier.contains(project("shared")["version"])
    assert not shared.specifier.contains("0.0.32")
