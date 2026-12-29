"""Read `.env` for the commands an owner runs by hand on the host."""

from __future__ import annotations

import os
import re
from pathlib import Path


def load_dotenv(path: Path = Path(".env")) -> None:
    """Add the `KEY=value` lines of `path` to the environment, if it exists.
    A variable already set in the environment wins. As in Compose, which reads
    the same file, a ` # comment` after a value is not part of it, the last of
    two lines with the same key counts, and a leading `export ` is dropped.
    """
    if not path.is_file():
        return
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        quoted = value.strip()
        end = quoted.find(quoted[0], 1) if quoted[:1] in ("'", '"') else -1
        value = quoted[1:end] if end > 0 else re.split(r"\s#", value)[0].strip().strip("'\"")
        values[re.sub(r"^export\s+", "", key.strip())] = value
    for key, value in values.items():
        os.environ.setdefault(key, value)
