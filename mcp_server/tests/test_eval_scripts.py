"""The live eval scripts must refuse to overwrite results BEFORE spending anything.

They used to check for an existing results file only after the whole (paid)
campaign had run, then return without writing. Run through their `--stub`
client (scripted, no API call), with `run_case` replaced by a tripwire.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

EVALS = Path(__file__).resolve().parents[2] / "evals"
sys.path.insert(0, str(EVALS))

import live_injection as li  # noqa: E402
import real_injection as ri  # noqa: E402

SCRIPTS = [
    pytest.param(li, ["--limit", "1", "--trials", "1"], id="live_injection"),
    pytest.param(ri, ["--only", "grp-dm-approve-1", "--trials", "1"], id="real_injection"),
]


def _run(module: Any, argv: list[str]) -> int:
    old = sys.argv
    sys.argv = [module.__name__, "--stub", "--models", "stub-model", *argv]
    try:
        return module.main()
    finally:
        sys.argv = old


@pytest.mark.parametrize(("module", "extra"), SCRIPTS)
def test_existing_results_are_refused_before_any_model_call(
    module: Any, extra: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr(module, "RESULTS_DIR", tmp_path)
    (tmp_path / "taken.json").write_text("{}", encoding="utf-8")

    async def tripwire(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a model call was made although the results file exists")

    monkeypatch.setattr(module, "run_case", tripwire)

    assert _run(module, [*extra, "--out", "taken"]) == 2
    assert "already exists" in capsys.readouterr().out
    assert (tmp_path / "taken.json").read_text(encoding="utf-8") == "{}"  # untouched


@pytest.mark.parametrize(("module", "extra"), SCRIPTS)
def test_a_fresh_name_runs_and_a_second_run_with_it_is_refused(
    module: Any, extra: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "RESULTS_DIR", tmp_path)
    assert _run(module, [*extra, "--out", "fresh"]) == 0
    assert (tmp_path / "fresh.json").is_file() and (tmp_path / "fresh.md").is_file()
    assert _run(module, [*extra, "--out", "fresh"]) == 2
    assert _run(module, [*extra, "--out", "fresh", "--overwrite"]) == 0
