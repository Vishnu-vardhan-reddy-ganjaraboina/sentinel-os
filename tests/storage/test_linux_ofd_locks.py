"""Linux-only tests for the isolated OFD lock research probe."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.probe_linux_ofd_locks import (
    ofd_locks_supported,
    try_ofd_lock,
    unlock_ofd_region,
)

pytestmark = pytest.mark.skipif(
    not ofd_locks_supported(), reason="Linux OFD locks are unavailable"
)


def _child_lock(path: Path, *, exclusive: bool) -> bool:
    code = (
        "import os, sys; "
        "from scripts.probe_linux_ofd_locks import try_ofd_lock; "
        "fd=os.open(sys.argv[1], os.O_RDWR); "
        "print(try_ofd_lock(fd, 12288, 1, exclusive=sys.argv[2]=='x')); "
        "os.close(fd)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(path), "x" if exclusive else "s"],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip() == "True"


def test_independent_open_descriptions_conflict(tmp_path: Path) -> None:
    path = tmp_path / "ofd-independent"
    first = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    second = os.open(path, os.O_RDWR)
    try:
        assert try_ofd_lock(first, 12288, 1, exclusive=True)
        assert try_ofd_lock(second, 12288, 1, exclusive=True) is False
    finally:
        os.close(second)
        os.close(first)


def test_duplicated_descriptor_shares_open_description(tmp_path: Path) -> None:
    path = tmp_path / "ofd-dup"
    first = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    duplicate = os.dup(first)
    try:
        assert try_ofd_lock(first, 12288, 1, exclusive=True)
        assert try_ofd_lock(duplicate, 12288, 1, exclusive=True)
        os.close(first)
        first = -1
        assert _child_lock(path, exclusive=True) is False
    finally:
        if first >= 0:
            os.close(first)
        os.close(duplicate)


def test_last_duplicate_close_releases_ofd_lock(tmp_path: Path) -> None:
    path = tmp_path / "ofd-last-close"
    first = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    duplicate = os.dup(first)
    try:
        assert try_ofd_lock(first, 12288, 1, exclusive=True)
        os.close(first)
        first = -1
        assert _child_lock(path, exclusive=True) is False
        os.close(duplicate)
        duplicate = -1
        assert _child_lock(path, exclusive=True) is True
    finally:
        if first >= 0:
            os.close(first)
        if duplicate >= 0:
            os.close(duplicate)


def test_ofd_locks_conflict_with_traditional_record_locks(tmp_path: Path) -> None:
    import fcntl

    path = tmp_path / "ofd-posix-interaction"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        assert try_ofd_lock(descriptor, 12288, 1, exclusive=True)
        with pytest.raises(BlockingIOError):
            fcntl.lockf(
                descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 12288, os.SEEK_SET
            )
        unlock_ofd_region(descriptor, 12288, 1)
        assert fcntl.lockf(
            descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 12288, os.SEEK_SET
        ) is None
    finally:
        os.close(descriptor)


def test_child_process_cannot_take_conflicting_independent_ofd_lock(
    tmp_path: Path,
) -> None:
    path = tmp_path / "ofd-cross-process"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        assert try_ofd_lock(descriptor, 12288, 1, exclusive=True)
        assert _child_lock(path, exclusive=True) is False
        unlock_ofd_region(descriptor, 12288, 1)
        assert _child_lock(path, exclusive=True) is True
    finally:
        os.close(descriptor)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
def test_fork_inherits_ofd_lock_but_new_open_description_conflicts(
    tmp_path: Path,
) -> None:
    path = tmp_path / "ofd-fork"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    read_fd, write_fd = os.pipe()
    try:
        assert try_ofd_lock(descriptor, 12288, 1, exclusive=True)
        child = os.fork()
        if child == 0:
            try:
                os.close(read_fd)
                inherited_result = try_ofd_lock(
                    descriptor, 12288, 1, exclusive=True
                )
                independent = os.open(path, os.O_RDWR)
                try:
                    independent_result = try_ofd_lock(
                        independent, 12288, 1, exclusive=True
                    )
                finally:
                    os.close(independent)
                os.write(
                    write_fd,
                    b"1" if inherited_result and not independent_result else b"0",
                )
            finally:
                os.close(write_fd)
                os._exit(0)
        os.close(write_fd)
        write_fd = -1
        result = os.read(read_fd, 1)
        _, status = os.waitpid(child, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        assert result == b"1"
    finally:
        os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)
        os.close(descriptor)


def test_shared_ofd_locks_coexist_and_exclusive_waits(tmp_path: Path) -> None:
    path = tmp_path / "ofd-shared"
    first = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    second = os.open(path, os.O_RDWR)
    try:
        assert try_ofd_lock(first, 12288, 1, exclusive=False)
        assert try_ofd_lock(second, 12288, 1, exclusive=False)
        assert try_ofd_lock(second, 12288, 1, exclusive=True) is False
        unlock_ofd_region(first, 12288, 1)
        assert try_ofd_lock(second, 12288, 1, exclusive=True)
    finally:
        os.close(second)
        os.close(first)


def test_invalid_lock_ranges_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "ofd-invalid-range"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with pytest.raises(ValueError, match="non-negative"):
            try_ofd_lock(descriptor, -1, 1, exclusive=True)
        with pytest.raises(ValueError, match="non-negative"):
            try_ofd_lock(descriptor, 0, -1, exclusive=True)
        with pytest.raises(ValueError, match="non-negative"):
            unlock_ofd_region(descriptor, -1, 1)
    finally:
        os.close(descriptor)
