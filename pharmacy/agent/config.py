"""Settings for the assistant: the model name and the ``.env`` file.

The rest of the application uses only the standard library, so the small
``.env`` reader below is written by hand instead of depending on python-dotenv.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

# The model is read when a chat starts, so changing OPENAI_MODEL needs no code change.
# gpt-5.5 was chosen by trying the models this key can use on the same pharmacy conversations:
# it answered in 2-6 seconds and followed the rules (confirm before writing, refuse out-of-role
# requests) as well as the slower gpt-6.x models, which took 10-25 seconds per message.
DEFAULT_MODEL = "gpt-5.5"

# Where the secrets file lives: the repository root (next to README.md).
ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


def model_name() -> str:
    return os.environ.get("OPENAI_MODEL", "").strip() or DEFAULT_MODEL


def parse_env(text: str) -> dict[str, str]:
    """Parse ``KEY=value`` lines. Blank lines and ``#`` comments are skipped,
    a leading ``export`` is allowed, and matching quotes around a value are removed."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def load_env(path: Path | str | None = None) -> bool:
    """Copy the values of a ``.env`` file into ``os.environ``.

    A variable that is already set in the real environment wins, so a
    deployment can override the file. Returns True if the file was read.
    """
    target = Path(path) if path else ENV_FILE
    try:
        # utf-8-sig also accepts the byte-order mark that some Windows editors add.
        text = target.read_text(encoding="utf-8-sig")
    except OSError:
        return False
    except UnicodeError:
        logging.getLogger("pharmacy.agent").warning(
            "%s could not be read: save it as plain UTF-8 text (not UTF-16)", target.name)
        return False
    for key, value in parse_env(text).items():
        os.environ.setdefault(key, value)
    return True
