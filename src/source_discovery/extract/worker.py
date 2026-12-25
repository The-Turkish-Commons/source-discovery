"""Extraction worker: ``python -m source_discovery.extract.worker`` (started by the runner).

Reads one JSON line with the request (``name``, ``max_chars``, ``max_pages``,
``memory_mb``, ``cpu_seconds`` and, to read scanned pages, ``ocr``: an
:class:`~source_discovery.extract.ocr.OcrPlan`) and then the document bytes from stdin,
limits its own memory and CPU time, and writes the
:class:`~source_discovery.extract.documents.Extracted` result as JSON to stdout. A
document that makes the parser exhaust a limit kills only this process; the OCR programs
it starts inherit the limits. When the machine (or the service's cgroup) runs out of
memory, the kernel ends this process first, not the engine.
"""

from __future__ import annotations

import json
import sys


def _limit(memory_mb: int, cpu_seconds: int) -> None:
    try:
        import resource
    except ImportError:  # pragma: no cover - not on POSIX
        return
    if memory_mb > 0:
        limit = memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    if cpu_seconds > 0:
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 1))


def _expendable() -> None:
    """Be the first process the kernel ends when memory runs out, not the engine (Linux).

    The OCR programs this worker starts inherit it. Raising one's own score needs no
    privilege; elsewhere, or when /proc is not writable, nothing changes.
    """
    try:
        with open("/proc/self/oom_score_adj", "w", encoding="ascii") as handle:
            handle.write("1000")
    except OSError:
        pass


def main() -> int:
    _expendable()
    stream = sys.stdin.buffer
    request = json.loads(stream.readline().decode("utf-8"))
    data = stream.read()
    _limit(int(request.get("memory_mb") or 0), int(request.get("cpu_seconds") or 0))
    from source_discovery.extract.documents import extract_document
    from source_discovery.extract.ocr import OcrPlan

    result = extract_document(
        str(request.get("name") or ""),
        data,
        max_chars=int(request.get("max_chars") or 40_000),
        max_pages=int(request.get("max_pages") or 30),
        ocr=OcrPlan.from_dict(request.get("ocr")),
    )
    sys.stdout.write(json.dumps(result.to_dict(), ensure_ascii=False))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
