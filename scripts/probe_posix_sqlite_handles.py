"""POSIX retained-descriptor primitive probe for SQLite VFS research.

This is NOT a SQLite VFS and does not implement SQLite locking, WAL shared
memory, sidecar policy, or Windows handle-relative traversal. It only proves
that a descriptor opened relative to a trusted directory descriptor continues
to address the original regular file after its pathname is replaced.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path


def open_regular_at(directory_fd: int, name: str, *, create: bool = False) -> int:
    """Open one regular-file leaf relative to a retained directory descriptor."""
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        raise ValueError("Only a single path-component filename is allowed")

    flags = os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    if create:
        flags |= os.O_CREAT | os.O_EXCL

    descriptor = os.open(name, flags, 0o600, dir_fd=directory_fd)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise OSError("Opened target is not a regular file")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def write_all_at(descriptor: int, data: bytes, offset: int = 0) -> None:
    """Write all bytes at an absolute offset, handling partial writes."""
    view = memoryview(data)
    written = 0
    while written < len(view):
        try:
            count = os.pwrite(descriptor, view[written:], offset + written)
        except InterruptedError:
            continue
        if count <= 0:
            raise OSError("Short write while exercising retained descriptor")
        written += count


def read_exact_at(descriptor: int, amount: int, offset: int = 0) -> bytes:
    """Read exactly amount bytes from an absolute offset."""
    chunks: list[bytes] = []
    remaining = amount
    while remaining:
        try:
            chunk = os.pread(
                descriptor, remaining, offset + amount - remaining
            )
        except InterruptedError:
            continue
        if not chunk:
            raise OSError("Unexpected EOF while exercising retained descriptor")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)



def truncate_descriptor(descriptor: int, size: int) -> None:
    """Set a retained regular file descriptor to an exact byte length."""
    if size < 0:
        raise ValueError("File size cannot be negative")
    os.ftruncate(descriptor, size)


def descriptor_size(descriptor: int) -> int:
    """Return the current size of the opened file, not a pathname target."""
    metadata = os.fstat(descriptor)
    if not stat.S_ISREG(metadata.st_mode):
        raise OSError("Opened target is not a regular file")
    return metadata.st_size


def sync_descriptor(descriptor: int) -> None:
    """Synchronize file data and metadata through the retained descriptor."""
    os.fsync(descriptor)



def try_lock_region(
    descriptor: int, start: int, length: int, *, exclusive: bool
) -> bool:
    """Try a non-blocking POSIX byte-range lock on a retained descriptor.

    This is a primitive probe only. It does not implement SQLite's complete
    locking protocol or its platform-specific lock ownership semantics.
    """
    if os.name != "posix":
        raise RuntimeError("POSIX byte-range locks are required")
    if start < 0 or length < 0:
        raise ValueError("Lock range start and length must be non-negative")

    import fcntl

    operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    try:
        fcntl.lockf(
            descriptor,
            operation | fcntl.LOCK_NB,
            length,
            start,
            os.SEEK_SET,
        )
    except BlockingIOError:
        return False
    return True


def unlock_region(descriptor: int, start: int, length: int) -> None:
    """Release a POSIX byte-range lock held through a retained descriptor."""
    if os.name != "posix":
        raise RuntimeError("POSIX byte-range locks are required")
    if start < 0 or length < 0:
        raise ValueError("Lock range start and length must be non-negative")

    import fcntl

    fcntl.lockf(descriptor, fcntl.LOCK_UN, length, start, os.SEEK_SET)


def exercise_retained_descriptor(directory: str | Path) -> dict[str, object]:
    """Demonstrate descriptor identity surviving a leaf-name replacement."""
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        raise RuntimeError("This probe requires POSIX O_NOFOLLOW support")
    if not hasattr(os, "pread") or not hasattr(os, "pwrite"):
        raise RuntimeError("This probe requires positional descriptor I/O")

    root = Path(directory)
    directory_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    descriptor = -1
    try:
        descriptor = open_regular_at(
            directory_fd, "sentinel-handle-probe.db", create=True
        )
        write_all_at(descriptor, b"original", 0)
        os.rename(
            "sentinel-handle-probe.db",
            "sentinel-handle-probe.original",
            src_dir_fd=directory_fd,
            dst_dir_fd=directory_fd,
        )
        replacement_fd = os.open(
            "sentinel-handle-probe.db",
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=directory_fd,
        )
        try:
            os.write(replacement_fd, b"replacement")
        finally:
            os.close(replacement_fd)

        write_all_at(descriptor, b"-held", len(b"original"))
        held_contents = read_exact_at(descriptor, len(b"original-held"), 0)
        replacement_fd = os.open(
            "sentinel-handle-probe.db", os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=directory_fd,
        )
        try:
            replacement_contents = os.read(replacement_fd, 64)
        finally:
            os.close(replacement_fd)

        return {
            "platform": os.name,
            "directory_descriptor_retained": True,
            "file_descriptor_retained": True,
            "opened_file_contents_after_rename": held_contents.decode("ascii"),
            "replacement_file_contents": replacement_contents.decode("ascii"),
            "replacement_untouched": replacement_contents == b"replacement",
            "sqlite_vfs_implemented": False,
            "sqlite_locking_implemented": False,
            "wal_shared_memory_implemented": False,
            "windows_protection": False,
        }
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(directory_fd)
