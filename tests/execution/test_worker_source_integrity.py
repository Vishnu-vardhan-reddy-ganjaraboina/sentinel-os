from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from sentinel.execution.worker import _read_pinned_source


def test_reads_exact_digest_pinned_regular_source(tmp_path: Path) -> None:
    source = tmp_path / "plugin.py"
    payload = b"def run():\n    return 'trusted'\n"
    source.write_bytes(payload)

    assert _read_pinned_source(source, hashlib.sha256(payload).hexdigest()) == payload


def test_rejects_source_with_wrong_digest(tmp_path: Path) -> None:
    source = tmp_path / "plugin.py"
    source.write_bytes(b"def run():\n    return 'changed'\n")

    with pytest.raises(ImportError, match="trusted content"):
        _read_pinned_source(source, hashlib.sha256(b"original").hexdigest())


def test_rejects_non_regular_source(tmp_path: Path) -> None:
    directory = tmp_path / "plugin.py"
    directory.mkdir()

    with pytest.raises(ImportError, match="regular file"):
        _read_pinned_source(directory, "0" * 64)


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unavailable")
def test_rejects_final_component_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target.py"
    target.write_text("value = 1\n", encoding="utf-8")
    link = tmp_path / "plugin.py"
    try:
        link.symlink_to(target)
    except (NotImplementedError, OSError):
        pytest.skip("Creating symlinks requires platform support or privileges")

    with pytest.raises(ImportError, match="regular file"):
        _read_pinned_source(link, hashlib.sha256(target.read_bytes()).hexdigest())


def test_rejects_source_replaced_during_descriptor_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "plugin.py"
    replacement = tmp_path / "replacement.py"
    original_bytes = b"x" * 128
    source.write_bytes(original_bytes)
    replacement.write_bytes(b"replacement")

    real_read = os.read
    replaced = False

    def replace_after_open(fd: int, count: int) -> bytes:
        nonlocal replaced
        result = real_read(fd, count)
        if not replaced:
            replaced = True
            os.replace(replacement, source)
        return result

    monkeypatch.setattr(os, "read", replace_after_open)

    with pytest.raises(ImportError, match="changed while reading"):
        _read_pinned_source(source, hashlib.sha256(original_bytes).hexdigest())
