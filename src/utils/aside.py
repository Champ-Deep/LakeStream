"""Run slow work on a page in a process of its own, which can be stopped.

A thread would share the interpreter with the service, and cannot be ended.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import structlog

log = structlog.get_logger()

_ROOT = Path(__file__).resolve().parents[2]


async def python_aside(*args: str, text: str, seconds: float) -> tuple[int | None, str]:
    """Run Python with ``args`` and give it ``text``: its exit code and what it printed.

    The code is None when it was stopped because its time was over.
    """
    process = await asyncio.create_subprocess_exec(
        sys.executable, *args, cwd=_ROOT,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(seconds):
            printed, _ = await process.communicate(text.encode("utf-8", "replace"))
    except TimeoutError:
        return None, ""
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    return process.returncode, printed.decode("utf-8", "replace")
