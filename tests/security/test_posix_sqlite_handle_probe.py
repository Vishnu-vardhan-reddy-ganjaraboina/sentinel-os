"""Adversarial tests for the POSIX retained-descriptor research probe.

These tests validate only descriptor and byte-range-lock primitives. They do
not claim to validate SQLite's complete locking protocol, WAL/SHM behavior,
sidecar policy, or a production SQLite VFS.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.probe_posix_sqlite_handles import (
    open_regular_at,
    read_exact_at,
    try_lock_region,
    unlock_region,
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
        for name in (
            "",
            ".",
            "..",
            "../escape.db",
            "nested/database.db",
            r"nested\\database.db",
        ):
            with pytest.raises(ValueError):
                open_regular_at(directory_fd, name)
    finally:
        os.close(directory_fd)


def test_byte_range_lock_contends_across_processes(tmp_path: Path) -> None:
    database = tmp_path / "database.db"
    database.touch()
    child_code = """
import fcntl
import os
import sys

fd = os.open(sys.argv[1], os.O_RDWR)
fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 0, os.SEEK_SET)
print("LOCKED", flush=True)
sys.stdin.readline()
fcntl.lockf(fd, fcntl.LOCK_UN, 1, 0, os.SEEK_SET)
os.close(fd)
"""
    child = subprocess.Popen(
        [sys.executable, "-c", child_code, str(database)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    descriptor = os.open(database, os.O_RDWR)
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "LOCKED"
        assert try_lock_region(descriptor, 0, 1, exclusive=True) is False

        assert child.stdin is not None
        child.stdin.write("\\n")
        child.stdin.flush()
        assert child.wait(timeout=10) == 0

        assert try_lock_region(descriptor, 0, 1, exclusive=True) is True
        unlock_region(descriptor, 0, 1)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)
        os.close(descriptor)
