"""Durable single-file replacement without changing serialization or state."""
from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path


def atomic_write_bytes(path: Path | str, data: bytes) -> int:
    """Preserve exact bytes when promoting a complete checkpoint or its mirrors."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=destination.parent, prefix="." + destination.name + ".", suffix=".atlas-tmp")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            written = stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if destination.exists():
            temporary.chmod(stat.S_IMODE(destination.stat().st_mode))
        os.replace(temporary, destination)
        if hasattr(os, "O_DIRECTORY"):
            try:
                directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError:
                pass
        return written
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def atomic_write_text(path: Path | str, text: str, *, encoding: str = "utf-8") -> int:
    """Keep the old file intact until the complete replacement has been synced.

    This is atomic for one file, not a transaction across the seven accounts.
    Orphan temporary files after process termination are deliberately ignored
    by Git; they are never promoted to account state automatically.
    """
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=destination.parent, prefix="." + destination.name + ".",
        suffix=".atlas-tmp",
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding=encoding) as stream:
            written = stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if destination.exists():
            temporary.chmod(stat.S_IMODE(destination.stat().st_mode))
        os.replace(temporary, destination)
        # Best-effort directory durability after a successful replacement.
        # A directory fsync failure must not turn a completed write into a
        # reported failure and cause the engine to repeat its successful work.
        if hasattr(os, "O_DIRECTORY"):
            directory_fd = None
            try:
                directory_fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
                os.fsync(directory_fd)
            except OSError:
                pass
            finally:
                if directory_fd is not None:
                    try:
                        os.close(directory_fd)
                    except OSError:
                        pass
        return written
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
