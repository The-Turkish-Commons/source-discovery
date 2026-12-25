"""An advisory lock that keeps two runs from working on one workspace at once.

A run started by hand while the systemd timer's run is still going would verify the
same sources twice and interleave their evidence. The lock is advisory (``flock``):
it is released when the process ends, however it ends, so a crashed run never leaves
the workspace locked. On platforms without ``fcntl`` runs are not serialised.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from source_discovery.core.errors import WorkspaceBusy

LOCK_FILE = "run.lock"


@contextmanager
def workspace_lock(workspace: Path) -> Iterator[None]:
    """Hold the workspace's run lock, or raise :class:`WorkspaceBusy` at once."""
    if sys.platform == "win32":  # pragma: no cover - no flock on Windows
        yield
        return
    import fcntl

    path = workspace / LOCK_FILE
    with open(path, "a+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.seek(0)
            holder = handle.read().strip() or "?"
            raise WorkspaceBusy(
                f"another run (process {holder}) is using the workspace {workspace}; try again when it has finished"
            ) from None
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        try:
            yield
        finally:
            handle.seek(0)
            handle.truncate()
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
