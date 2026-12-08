"""The one-command demo (`uvx --from <repo> gma-demo`) must stay runnable.

`gma-demo` installs only the root package's runtime dependencies. An earlier
version bundled the whole `mcp_server/tests` directory, so pytest collected
`test_gate_properties.py` (needs `hypothesis`) and `test_openai_adapter.py`
(needs `evals/`) and died with `ModuleNotFoundError` before the demo ran.

These checks are offline and cheap: every bundled test file may import only the
standard library, the packages bundled in the wheel and the root dependencies.
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ROOT_PYPROJECT = ROOT / "pyproject.toml"

pytestmark = pytest.mark.skipif(
    not ROOT_PYPROJECT.is_file(), reason="root pyproject.toml is not part of the service image"
)

# Importable name of each root dependency that a bundled test may use.
_IMPORT_NAMES = {
    "mcp": "mcp",
    "anthropic": "anthropic",
    "starlette": "starlette",
    "uvicorn": "uvicorn",
    "pytest": "pytest",
    "anyio": "anyio",
    "httpx": "httpx",
}


def _config() -> dict:
    return tomllib.loads(ROOT_PYPROJECT.read_text(encoding="utf-8"))


def _bundled_test_files() -> list[Path]:
    force = _config()["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    files: list[Path] = []
    for src in force:
        path = ROOT / src
        if "tests" in path.parts and "fixtures" not in path.parts:
            assert path.is_file(), f"{src}: bundle test files one by one, not whole directories"
            files.append(path)
    return files


def test_root_dependencies_are_the_ones_the_import_check_assumes() -> None:
    deps = {re.split(r"[<>=!~ ]", d, maxsplit=1)[0] for d in _config()["project"]["dependencies"]}
    assert deps == set(_IMPORT_NAMES), "update _IMPORT_NAMES when the root dependencies change"


def test_bundled_test_files_import_only_what_the_wheel_provides() -> None:
    allowed = (
        set(sys.stdlib_module_names)
        | set(_IMPORT_NAMES.values())
        | {
            "shared",
            "mcp_server",
            "__future__",
        }
    )
    files = _bundled_test_files()
    assert any(f.name == "test_redteam.py" for f in files)
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                assert top in allowed, f"{path.name} imports {name!r}, not shipped in the wheel"


def test_gma_demo_runs_only_the_redteam_file() -> None:
    source = (ROOT / "gma_demo" / "__init__.py").read_text(encoding="utf-8")
    assert '"test_redteam.py"' in source
    assert 'str(_REPO / "mcp_server" / "tests")' not in source
