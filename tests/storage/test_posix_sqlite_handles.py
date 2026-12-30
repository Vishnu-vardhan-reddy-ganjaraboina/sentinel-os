"""Tests for the POSIX retained-descriptor SQLite research probe."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.probe_posix_sqlite_handles import (
    descriptor_size,
    exercise_retained_descriptor,
    open_regular_at,
    read_exact_at,
    sync_descriptor,
    truncate_descriptor,
    try_lock_region,
    unlock_region,
    write_all_at,
)


@pytest.mark.skipif(os.name != "posix", reason="POSIX descriptor-relative probe")
def test_retained_descriptor_is_not_redirected_by_leaf_replacement(
    tmp_path: Path,
) -> None:
    report = exercise_retained_descriptor(tmp_path)

    assert report["directory_descriptor_retained"] is True
    assert report["file_descriptor_retained"] is True
    assert report["opened_file_contents_after_rename"] == "original-held"
    assert report["replacement_file_contents"] == "replacement"
    assert report["replacement_untouched"] is True
    assert report["sqlite_vfs_implemented"] is False
    assert report["sqlite_locking_implemented"] is False
    assert report["wal_shared_memory_implemented"] is False


@pytest.mark.skipif(os.name != "posix", reason="POSIX descriptor-relative probe")
def test_open_regular_at_rejects_symlink(tmp_path: Path) -> None:
    if not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("O_NOFOLLOW is unavailable")

    (tmp_path / "target").write_bytes(b"target")
    (tmp_path / "link").symlink_to(tmp_path / "target")
    directory_fd = os.open(tmp_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        with pytest.raises(OSError):
            open_regular_at(directory_fd, "link")
    finally:
        os.close(directory_fd)


@pytest.mark.skipif(os.name != "posix", reason="POSIX descriptor-relative probe")
@pytest.mark.parametrize("name", ["", ".", "..", "../escape", "subdir/file", r"a\b"])
def test_open_regular_at_rejects_non_leaf_names(tmp_path: Path, name: str) -> None:
    directory_fd = os.open(tmp_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        with pytest.raises(ValueError):
            open_regular_at(directory_fd, name)
    finally:
        os.close(directory_fd)


@pytest.mark.skipif(os.name != "posix", reason="POSIX descriptor-relative probe")
def test_retained_directory_descriptor_survives_parent_path_replacement(
    tmp_path: Path,
) -> None:
    original_directory = tmp_path / "database-root"
    moved_directory = tmp_path / "database-root-moved"
    original_directory.mkdir()
    (original_directory / "sentinel.db").write_bytes(b"original")
    directory_fd = os.open(
        original_directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    )
    descriptor = -1
    try:
        os.rename(original_directory, moved_directory)
        original_directory.mkdir()
        replacement = original_directory / "sentinel.db"
        replacement.write_bytes(b"replacement")

        descriptor = open_regular_at(directory_fd, "sentinel.db")
        assert os.read(descriptor, 64) == b"original"
        os.lseek(descriptor, 0, os.SEEK_END)
        os.write(descriptor, b"-held")

        assert (moved_directory / "sentinel.db").read_bytes() == b"original-held"
        assert replacement.read_bytes() == b"replacement"
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(directory_fd)


@pytest.mark.skipif(os.name != "posix", reason="POSIX positional descriptor I/O")
def test_write_all_at_retries_interruptions_and_partial_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    descriptor = os.open(tmp_path / "write-probe", os.O_CREAT | os.O_RDWR, 0o600)
    original_pwrite = os.pwrite
    calls = 0

    def partial_pwrite(fd: int, data: bytes, offset: int) -> int:
        nonlocal calls
        if calls == 0:
            calls += 1
            raise InterruptedError
        calls += 1
        return original_pwrite(fd, data[:2], offset)

    monkeypatch.setattr(os, "pwrite", partial_pwrite)
    try:
        write_all_at(descriptor, b"abcdef")
        assert os.fstat(descriptor).st_size == 6
        assert os.pread(descriptor, 6, 0) == b"abcdef"
        assert calls >= 4
    finally:
        os.close(descriptor)


@pytest.mark.skipif(os.name != "posix", reason="POSIX positional descriptor I/O")
def test_read_exact_at_retries_interruptions_and_partial_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "read-probe"
    path.write_bytes(b"abcdef")
    descriptor = os.open(path, os.O_RDONLY)
    original_pread = os.pread
    calls = 0

    def partial_pread(fd: int, amount: int, offset: int) -> bytes:
        nonlocal calls
        if calls == 0:
            calls += 1
            raise InterruptedError
        calls += 1
        return original_pread(fd, min(amount, 2), offset)

    monkeypatch.setattr(os, "pread", partial_pread)
    try:
        assert read_exact_at(descriptor, 6) == b"abcdef"
        assert calls >= 4
    finally:
        os.close(descriptor)

@pytest.mark.skipif(os.name != "posix", reason="POSIX descriptor-relative probe")
def test_open_regular_at_rejects_directory_target(tmp_path: Path) -> None:
    (tmp_path / "directory").mkdir()
    directory_fd = os.open(tmp_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        with pytest.raises(OSError):
            open_regular_at(directory_fd, "directory")
    finally:
        os.close(directory_fd)


@pytest.mark.skipif(os.name != "posix", reason="POSIX descriptor-relative probe")
def test_open_regular_at_create_is_exclusive(tmp_path: Path) -> None:
    (tmp_path / "existing").write_bytes(b"keep")
    directory_fd = os.open(tmp_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        with pytest.raises(FileExistsError):
            open_regular_at(directory_fd, "existing", create=True)
        assert (tmp_path / "existing").read_bytes() == b"keep"
    finally:
        os.close(directory_fd)

@pytest.mark.skipif(os.name != "posix", reason="POSIX positional descriptor I/O")
def test_write_all_at_fails_closed_on_zero_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    descriptor = os.open(tmp_path / "zero-write", os.O_CREAT | os.O_RDWR, 0o600)
    monkeypatch.setattr(os, "pwrite", lambda _fd, _data, _offset: 0)
    try:
        with pytest.raises(OSError, match="Short write"):
            write_all_at(descriptor, b"must-not-succeed")
    finally:
        os.close(descriptor)


@pytest.mark.skipif(os.name != "posix", reason="POSIX positional descriptor I/O")
def test_read_exact_at_fails_closed_on_unexpected_eof(tmp_path: Path) -> None:
    descriptor = os.open(tmp_path / "empty-read", os.O_CREAT | os.O_RDONLY, 0o600)
    try:
        with pytest.raises(OSError, match="Unexpected EOF"):
            read_exact_at(descriptor, 1)
    finally:
        os.close(descriptor)

@pytest.mark.skipif(os.name != "posix", reason="POSIX descriptor-relative probe")
def test_retained_descriptor_size_truncate_and_sync(tmp_path: Path) -> None:
    path = tmp_path / "metadata-probe"
    directory_fd = os.open(tmp_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    descriptor = -1
    try:
        descriptor = open_regular_at(directory_fd, path.name, create=True)
        write_all_at(descriptor, b"abcdefgh", 0)
        assert descriptor_size(descriptor) == 8

        truncate_descriptor(descriptor, 3)
        assert descriptor_size(descriptor) == 3
        assert read_exact_at(descriptor, 3) == b"abc"

        write_all_at(descriptor, b"defgh", 3)
        sync_descriptor(descriptor)
        assert descriptor_size(descriptor) == 8
        assert path.read_bytes() == b"abcdefgh"
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(directory_fd)


@pytest.mark.skipif(os.name != "posix", reason="POSIX descriptor-relative probe")
@pytest.mark.parametrize("size", [-1, -10])
def test_truncate_descriptor_rejects_negative_size(
    tmp_path: Path, size: int
) -> None:
    descriptor = os.open(tmp_path / "negative-size", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with pytest.raises(ValueError, match="File size cannot be negative"):
            truncate_descriptor(descriptor, size)
    finally:
        os.close(descriptor)




@pytest.mark.skipif(os.name != "posix", reason="POSIX byte-range lock probe")
def test_byte_range_lock_contention_across_processes(tmp_path: Path) -> None:
    path = tmp_path / "lock-probe"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    child_code = (
        "import os, sys; "
        "from scripts.probe_posix_sqlite_handles import try_lock_region; "
        "fd=os.open(sys.argv[1], os.O_RDWR); "
        "print(try_lock_region(fd, 4096, 1, exclusive=sys.argv[2]=='exclusive')); "
        "os.close(fd)"
    )

    def child_attempt(mode: str) -> bool:
        result = subprocess.run(
            [sys.executable, "-c", child_code, str(path), mode],
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout.strip() == "True"

    try:
        assert try_lock_region(descriptor, 4096, 1, exclusive=True)
        assert child_attempt("shared") is False
        unlock_region(descriptor, 4096, 1)
        assert child_attempt("shared") is True

        assert try_lock_region(descriptor, 4096, 1, exclusive=False)
        assert child_attempt("exclusive") is False
        unlock_region(descriptor, 4096, 1)
        assert child_attempt("exclusive") is True
    finally:
        os.close(descriptor)



@pytest.mark.skipif(os.name != "posix", reason="POSIX process-associated record locks")
def test_record_locks_are_not_per_descriptor_within_one_process(
    tmp_path: Path,
) -> None:
    path = tmp_path / "same-process-lock"
    first = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    second = os.open(path, os.O_RDWR)
    child_code = (
        "import os, sys; "
        "from scripts.probe_posix_sqlite_handles import try_lock_region; "
        "fd=os.open(sys.argv[1], os.O_RDWR); "
        "print(try_lock_region(fd, 4096, 1, exclusive=True)); "
        "os.close(fd)"
    )

    def child_can_lock() -> bool:
        result = subprocess.run(
            [sys.executable, "-c", child_code, str(path)],
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout.strip() == "True"

    try:
        assert try_lock_region(first, 4096, 1, exclusive=True)
        # Traditional POSIX record locks belong to the process, not each fd.
        assert try_lock_region(second, 4096, 1, exclusive=True)
        assert child_can_lock() is False

        # Closing any descriptor for this file releases this process's locks.
        os.close(second)
        second = -1
        assert child_can_lock() is True
    finally:
        if second >= 0:
            os.close(second)
        os.close(first)


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-associated record locks")
def test_closing_unrelated_descriptor_releases_process_lock(tmp_path: Path) -> None:
    path = tmp_path / "close-any-fd-lock"
    lock_descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    unrelated_descriptor = os.open(path, os.O_RDWR)
    child_code = (
        "import os, sys; "
        "from scripts.probe_posix_sqlite_handles import try_lock_region; "
        "fd=os.open(sys.argv[1], os.O_RDWR); "
        "print(try_lock_region(fd, 8192, 1, exclusive=True)); "
        "os.close(fd)"
    )

    def child_can_lock() -> bool:
        result = subprocess.run(
            [sys.executable, "-c", child_code, str(path)],
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout.strip() == "True"

    try:
        assert try_lock_region(lock_descriptor, 8192, 1, exclusive=True)
        assert child_can_lock() is False

        # POSIX traditional record locks are process-associated: closing any
        # descriptor for this inode releases all record locks held by process.
        os.close(unrelated_descriptor)
        unrelated_descriptor = -1
        assert child_can_lock() is True
    finally:
        if unrelated_descriptor >= 0:
            os.close(unrelated_descriptor)
        os.close(lock_descriptor)
