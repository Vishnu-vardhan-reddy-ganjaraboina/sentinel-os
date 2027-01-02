"""Adversarial tests for the POSIX retained-descriptor research probe.

These tests validate only the descriptor primitive. They do not claim to
validate SQLite locking, WAL/SHM behavior, or a production SQLite VFS.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from scripts.probe_posix_sqlite_handles import (
    open_regular_at,
    read_exact_at,
    write_all_at,
)


pytestmark = pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "O_NOFOLLOW"),
    reason="POSIX O_NOFOLLOW descriptor semantics required",
)


def test_open_regular_at_rejects_symlink_leaf(tmp_path: Path) -> None:
    target = tmp_path / "target.db"
    target.write_bytes(b"trusted")
    link = tmp_path / "link.db"
    link.symlink_to(target.name)

    directory_fd = os.open(tmp_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        with pytest.raises(OSError):
            open_regular_at(directory_fd, link.name)
    finally:
        os.close(directory_fd)

    assert target.read_bytes() == b"trusted"


def test_retained_descriptor_is_not_redirected_by_leaf_replacement(
    tmp_path: Path,
) -> None:
    directory_fd = os.open(tmp_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    descriptor = -1
    try:
        descriptor = open_regular_at(directory_fd, "database.db", create=True)
        write_all_at(descriptor, b"trusted-original", 0)

        os.rename(
            "database.db",
            "database.original",
            src_dir_fd=directory_fd,
            dst_dir_fd=directory_fd,
        )
        replacement_fd = os.open(
            "database.db",
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )
        try:
            os.write(replacement_fd, b"attacker-replacement")
        finally:
            os.close(replacement_fd)

        write_all_at(descriptor, b"-continued", len(b"trusted-original"))
        assert read_exact_at(descriptor, len(b"trusted-original-continued")) == (
            b"trusted-original-continued"
        )
        assert (tmp_path / "database.db").read_bytes() == b"attacker-replacement"
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(directory_fd)


def test_open_regular_at_rejects_non_leaf_paths(tmp_path: Path) -> None:
    directory_fd = os.open(tmp_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        for name in ("", ".", "..", "../escape.db", "nested/database.db", r"nested\\database.db"):
            with pytest.raises(ValueError):
                open_regular_at(directory_fd, name)
    finally:
        os.close(directory_fd)
