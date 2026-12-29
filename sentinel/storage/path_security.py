"""Filesystem path checks shared by SQLite-backed Sentinel stores."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path


def validate_database_parent(path: Path, *, require_existing: bool) -> None:
    """Reject linked or non-directory parent components without resolving links.

    This is a defensive preflight check. It does not eliminate races with a
    same-user process that can replace a checked directory before SQLite opens
    the database pathname.
    """
    absolute = Path(os.path.abspath(os.fspath(path)))
    # macOS exposes /var and /tmp as system-managed symlink aliases. Map
    # these documented aliases to canonical locations before checking
    # user-controlled components; do not resolve arbitrary ancestors.
    if sys.platform == "darwin" and absolute.parts[:2] in (
        ("/", "var"),
        ("/", "tmp"),
    ):
        absolute = Path("/private") / absolute.relative_to("/")
    parent = absolute.parent
    current = Path(parent.anchor)

    for component in parent.parts[1:]:
        current = current / component
        try:
            info = current.lstat()
        except FileNotFoundError:
            if require_existing:
                raise ValueError("database parent directory does not exist") from None
            continue
        except OSError as exc:
            raise ValueError("database parent path cannot be inspected safely") from exc

        attributes = getattr(info, "st_file_attributes", 0)
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
        if stat.S_ISLNK(info.st_mode) or attributes & reparse_flag:
            raise ValueError("database parent path contains a symlink or reparse point")
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("database parent path contains a non-directory component")
