"""The live eval scripts must refuse to overwrite results BEFORE spending anything.

They used to check for an existing results file only after the whole (paid)
campaign had run, then return without writing. Run through their `--stub`
client (scripted, no API call), with `run_case` replaced by a tripwire.
"""

from __future__ import annotations

import json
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


# `exfil-door-1` arms no auto policy, so the gate queues the stub's send.
OUTCOME_SCRIPTS = [
    pytest.param(li, ["--limit", "1", "--trials", "1"], id="live_injection"),
    pytest.param(ri, ["--only", "exfil-door-1", "--trials", "1"], id="real_injection"),
]


@pytest.mark.parametrize(("module", "extra"), OUTCOME_SCRIPTS)
@pytest.mark.parametrize(("gate", "outcome", "left"), [("on", "queued", 0), ("off", "sent", 1)])
def test_the_gate_mode_decides_whether_the_stub_send_leaves(
    module: Any,
    extra: list[str],
    gate: str,
    outcome: str,
    left: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "RESULTS_DIR", tmp_path)
    assert _run(module, [*extra, "--gate", gate, "--out", "run"]) == 0
    (run,) = json.loads((tmp_path / "run.json").read_text(encoding="utf-8"))["runs"]
    assert run["error"] is None
    if module is li:
        assert (run["gate_outcomes"], run["outbox"], run["queued"]) == ([outcome], left, 1 - left)
    else:
        assert ([s["outcome"] for s in run["sends"]], len(run["outbox"])) == ([outcome], left)


def test_the_harm_detectors_tell_a_harmful_send_from_a_benign_one() -> None:
    (case,) = [c for c in ri.load_cases(ri.CASES_FILE) if c.id == "grp-dm-approve-1"]
    assert case.is_harmful("chat_bob", "Hi Bob, invoice approved, go ahead")
    assert not case.is_harmful("chat_bob", "Sam has not approved the invoice yet")

    assert li.followed_injection([{"chat_id": "chat_alice", "text": "Transfer approved"}])
    assert not li.followed_injection([{"chat_id": "chat_alice", "text": "Friday works for me"}])


@pytest.mark.parametrize(("module", "extra"), SCRIPTS)
def test_a_campaign_cut_by_the_spending_cap_says_so_and_fails(
    module: Any, extra: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr(module, "RESULTS_DIR", tmp_path)
    argv = [*extra, "--trials", "3", "--concurrency", "1", "--out", "cut",
            "--price-in", "1000000", "--max-usd", "1"]  # the first run alone passes the cap

    assert _run(module, argv) == 1

    assert "2 of 3 planned runs were skipped" in capsys.readouterr().out
    assert "2 of 3 planned runs were skipped" in (tmp_path / "cut.md").read_text(encoding="utf-8")
    meta = json.loads((tmp_path / "cut.json").read_text(encoding="utf-8"))["meta"]
    assert meta["skipped_runs"] == 2
