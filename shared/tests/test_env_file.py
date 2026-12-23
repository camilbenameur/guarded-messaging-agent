import os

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
