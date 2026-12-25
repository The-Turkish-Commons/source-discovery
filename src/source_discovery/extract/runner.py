"""Run document extraction in a separate, resource-limited process."""

from __future__ import annotations

import asyncio
import json
import sys
import weakref
from pathlib import Path

import source_discovery
from source_discovery.extract.documents import Extracted, extract_document

# The worker is started from the directory that holds the package, so that the module
# search path starts with trusted code, never with the caller's working directory.
_PACKAGE_ROOT = str(Path(source_discovery.__file__).resolve().parent.parent)
_SLOTS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()


def _slots(concurrency: int) -> asyncio.Semaphore:
    """One limit on parallel extractions per event loop (shared by all sources of a run)."""
    loop = asyncio.get_running_loop()
    slots = _SLOTS.get(loop)
    if slots is None:
        slots = _SLOTS[loop] = asyncio.Semaphore(max(1, concurrency))
    return slots


async def extract_isolated(
    name: str,
    data: bytes,
    *,
    max_chars: int = 40_000,
    max_pages: int = 30,
    timeout: float = 60.0,
    memory_mb: int = 1024,
    isolate: bool = True,
    concurrency: int = 2,
) -> Extracted:
    """Extract the text of a document; with *isolate*, in a child process with limits.

    The child may use *memory_mb* of address space and ``timeout`` seconds of CPU and is
    killed after *timeout* seconds of wall time. Without *isolate* (or on Windows) the
    extraction runs in a thread of this process, with the readers' own size caps only.
    At most *concurrency* extractions run at once.
    """
    async with _slots(concurrency):
        return await _extract(name, data, max_chars, max_pages, timeout, memory_mb, isolate)


async def _extract(
    name: str, data: bytes, max_chars: int, max_pages: int, timeout: float, memory_mb: int, isolate: bool
) -> Extracted:
    if not isolate or sys.platform == "win32":
        return await asyncio.to_thread(extract_document, name, data, max_chars=max_chars, max_pages=max_pages)
    request = {
        "name": name,
        "max_chars": max_chars,
        "max_pages": max_pages,
        "memory_mb": memory_mb,
        "cpu_seconds": max(1, int(timeout)),
    }
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "source_discovery.extract.worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=_PACKAGE_ROOT,
        )
    except OSError as exc:
        return Extracted(error=f"could not start the extraction worker: {exc}")
    payload = json.dumps(request).encode("utf-8") + b"\n" + data
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(payload), timeout=timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return Extracted(error=f"extraction took longer than {timeout:g} s")
    if process.returncode != 0 or not stdout:
        reason = stderr.decode("utf-8", errors="replace").strip().splitlines()[-1:] or [f"exit {process.returncode}"]
        if process.returncode and process.returncode < 0:
            reason = [f"stopped by signal {-process.returncode} (memory or CPU limit)"]
        return Extracted(error=f"extraction failed: {reason[0][:200]}")
    try:
        return Extracted.from_dict(json.loads(stdout.decode("utf-8")))
    except ValueError as exc:
        return Extracted(error=f"extraction failed: {exc}")
