"""Run document extraction in a separate, resource-limited process."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sys
import weakref
from pathlib import Path

import source_discovery
from source_discovery.extract.documents import Extracted, extract_document
from source_discovery.extract.ocr import OcrPlan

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
    ocr: OcrPlan | None = None,
) -> Extracted:
    """Extract the text of a document; with *isolate*, in a child process with limits.

    The child may use *memory_mb* of address space and ``timeout`` seconds of CPU and is
    killed, with the programs it started, after *timeout* seconds of wall time (plus
    ``ocr.timeout`` when scanned pages may be read). Without *isolate* (or on Windows) the
    extraction runs in a thread of this process, with the readers' own size caps only.
    At most *concurrency* extractions run at once.
    """
    async with _slots(concurrency):
        return await _extract(name, data, max_chars, max_pages, timeout, memory_mb, isolate, ocr)


async def _extract(
    name: str,
    data: bytes,
    max_chars: int,
    max_pages: int,
    timeout: float,
    memory_mb: int,
    isolate: bool,
    ocr: OcrPlan | None,
) -> Extracted:
    if not isolate or sys.platform == "win32":
        return await asyncio.to_thread(extract_document, name, data, max_chars=max_chars, max_pages=max_pages, ocr=ocr)
    request = {
        "name": name,
        "max_chars": max_chars,
        "max_pages": max_pages,
        "memory_mb": memory_mb,
        "cpu_seconds": max(1, int(timeout)),
        "ocr": ocr.to_dict() if ocr else None,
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
            start_new_session=True,  # its own process group: killed with the OCR programs it runs
        )
    except OSError as exc:
        return Extracted(error=f"could not start the extraction worker: {exc}")
    payload = json.dumps(request).encode("utf-8") + b"\n" + data
    limit = timeout + (ocr.timeout if ocr else 0.0)
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(payload), timeout=limit)
    except asyncio.TimeoutError:
        _kill_group(process)
        await process.wait()
        return Extracted(error=f"extraction took longer than {limit:g} s")
    except asyncio.CancelledError:
        _kill_group(process)
        # Reap it before passing the cancellation on: its pipes are then closed while the
        # event loop still runs (else "Event loop is closed" when the loop ends first).
        with contextlib.suppress(asyncio.CancelledError):
            await process.wait()
        raise
    if process.returncode != 0 or not stdout:
        reason = stderr.decode("utf-8", errors="replace").strip().splitlines()[-1:] or [f"exit {process.returncode}"]
        if process.returncode and process.returncode < 0:
            reason = [f"stopped by signal {-process.returncode} (memory or CPU limit)"]
        return Extracted(error=f"extraction failed: {reason[0][:200]}")
    try:
        return Extracted.from_dict(json.loads(stdout.decode("utf-8")))
    except ValueError as exc:
        return Extracted(error=f"extraction failed: {exc}")


def _kill_group(process: asyncio.subprocess.Process) -> None:
    """Kill the worker and every program it started (they share its process group)."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, AttributeError):
        with contextlib.suppress(ProcessLookupError):
            process.kill()
