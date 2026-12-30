"""Tests for the POSIX retained-descriptor SQLite research probe."""

from __future__ import annotations

import os

import pytest

from scripts.probe_posix_sqlite_handles import (
    exercise_retained_descriptor,
    open_regular_at,
)


@pytest.mark.skipif(os.name != "posix", reason="POSIX descriptor-relative probe")
def test_retained_descriptor_is_not_redirected_by_leaf_replacement(
    tmp_path,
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
def test_open_regular_at_rejects_symlink(tmp_path) -> None:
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
@pytest.mark.parametrize("name", ["", ".", "..", "../escape", "subdir/file", "a\\\\b"])
def test_open_regular_at_rejects_non_leaf_names(tmp_path, name: str) -> None:
    directory_fd = os.open(tmp_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        with pytest.raises(ValueError):
            open_regular_at(directory_fd, name)
    finally:
        os.close(directory_fd)

@pytest.mark.skipif(os.name != "posix", reason="POSIX descriptor-relative probe")
def test_retained_directory_descriptor_survives_parent_path_replacement(
    tmp_path,
) -> None:
    original_directory = tmp_path / "database-root"
    moved_directory = tmp_path / "database-root-moved"
    original_directory.mkdir()
    directory_fd = os.open(
        original_directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    )
    descriptor = -1
    try:
        descriptor = open_regular_at(
            directory_fd, "sentinel.db", create=True
        )
        os.write(descriptor, b"original")
        os.rename(original_directory, moved_directory)
        original_directory.mkdir()

        os.lseek(descriptor, 0, os.SEEK_SET)
        assert os.read(descriptor, 64) == b"original"

        replacement = original_directory / "sentinel.db"
        replacement.write_bytes(b"replacement")
        os.lseek(descriptor, 0, os.SEEK_END)
        os.write(descriptor, b"-held")

        assert (moved_directory / "sentinel.db").read_bytes() == b"original-held"
        assert replacement.read_bytes() == b"replacement"
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(directory_fd)
