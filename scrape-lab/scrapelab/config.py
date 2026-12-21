from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml

DEFAULT_PATH = Path(os.getenv("SCRAPELAB_CONFIG", Path(__file__).resolve().parent.parent / "config.yaml"))


def load_dotenv_files() -> None:
    """Read KEY=VALUE lines from scrape-lab/.env and ~/.hermes/.env without overriding real env vars."""
    for f in (Path(__file__).resolve().parent.parent / ".env", Path.home() / ".hermes" / ".env"):
        if not f.exists():
            continue
        for line in f.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip().removeprefix("export ").strip(), v.strip().strip('"').strip("'"))


def load_config(path: str | os.PathLike | None = None) -> dict[str, Any]:
    load_dotenv_files()
    p = Path(path) if path else DEFAULT_PATH
    if not p.exists():
        return {}
    with open(p) as f:
        text = os.path.expandvars(f.read())
    # Unset ${VARS} become empty, so an engine without its key reports itself as not ready.
    text = re.sub(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}", "", text)
    return yaml.safe_load(text) or {}
