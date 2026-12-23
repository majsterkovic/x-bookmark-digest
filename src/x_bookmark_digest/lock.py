"""Non-blocking cross-process file lock for sync concurrency protection."""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from x_bookmark_digest.errors import LockedError


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Acquire an exclusive non-blocking lock on `path`, raising LockedError if busy."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockedError(f"Another sync process holds lock {path}") from exc
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
