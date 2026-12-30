import os

import pytest

from shared.env_file import load_dotenv


def test_comments_after_a_value_are_dropped_as_compose_does(tmp_path, monkeypatch):
    lines = {
        "GMA_T_PLAIN": ("1   # stop all sends", "1"),
        "GMA_T_QUOTED": ('"a # b" # note', "a # b"),
        "GMA_T_HASH": ("pa#ss", "pa#ss"),
        "GMA_T_EMPTY": ("   # nothing set", ""),
    }
    env = tmp_path / ".env"
    env.write_text("".join(f"{k}={raw}\n" for k, (raw, _) in lines.items()), "utf-8")
    for key in lines:
        monkeypatch.setenv(key, "")  # restored (removed) after the test
        monkeypatch.delenv(key)
    load_dotenv(env)
    assert {k: os.environ[k] for k in lines} == {k: want for k, (_, want) in lines.items()}


@pytest.mark.parametrize(
    "lines",
    [
        "GMA_T_SWITCH=\nGMA_T_SWITCH=1\n",  # appended to a copy of .env.example
        "GMA_T_SWITCH=0\nexport GMA_T_SWITCH=1\n",
        "export GMA_T_SWITCH=1\n",
    ],
)
def test_a_line_added_to_the_file_takes_effect_as_in_compose(tmp_path, monkeypatch, lines):
    (tmp_path / ".env").write_text(lines, "utf-8")
    monkeypatch.setenv("GMA_T_SWITCH", "")  # restored (removed) after the test
    monkeypatch.delenv("GMA_T_SWITCH")
    load_dotenv(tmp_path / ".env")
    assert os.environ["GMA_T_SWITCH"] == "1"


@pytest.mark.parametrize("in_file", ["", "0"])
def test_a_variable_already_set_wins(tmp_path, monkeypatch, in_file):
    (tmp_path / ".env").write_text(f"GMA_T_SWITCH={in_file}\n", "utf-8")
    monkeypatch.setenv("GMA_T_SWITCH", "1")
    load_dotenv(tmp_path / ".env")
    assert os.environ["GMA_T_SWITCH"] == "1"
