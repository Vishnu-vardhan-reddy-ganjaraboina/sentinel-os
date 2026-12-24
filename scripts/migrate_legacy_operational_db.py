"""Command-line entry point for the legacy operational DB migration."""

import sys
from pathlib import Path


def main() -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from sentinel.migrations.legacy_operational import main as migration_main

    return migration_main()


if __name__ == "__main__":
    raise SystemExit(main())
