"""Run slow work beside the service.

`python_aside` uses a process of its own, which can be stopped: a thread would
share the interpreter with the service, and cannot be ended. `in_document_thread`
is for documents, whose readers wait for such a process.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

import structlog

log = structlog.get_logger()

_ROOT = Path(__file__).resolve().parents[2]

# Documents get threads of their own. asyncio's shared ones also look up host
# names, so documents waiting there would hold up all fetching. Two at once keep
# the memory in bounds.
_document_threads = ThreadPoolExecutor(max_workers=2, thread_name_prefix="document")


async def in_document_thread[T](read: Callable[..., T], *args: object, **named: object) -> T:
    """Call ``read`` in one of the threads for documents."""
    return await asyncio.get_running_loop().run_in_executor(
        _document_threads, partial(read, *args, **named)
    )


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
