# Development guide

## Requirements

- Python 3.13 or newer.
- Git.
- The development dependencies declared in `pyproject.toml`.

## Set up a local environment

From the repository root, create and activate a virtual environment, then install the project in editable mode with its development dependencies:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

On macOS or Linux, activate with `source .venv/bin/activate`.

## Validate changes

Run the same core checks used by the CI workflow:

```powershell
python -m ruff check .
python -m mypy sentinel
python -m pytest -q
```

The security workflow additionally runs Bandit and `pip-audit`; the documentation workflow checks local Markdown links. For a full local security check, install those tools and run `bandit -r sentinel --severity-level medium` and `pip-audit`.

On Windows, if pytest reports a permission error while cleaning a shared `pytest-current` temporary directory after tests have completed, rerun with a unique base directory:

```powershell
$Base = Join-Path $env:TEMP ("sentinel-pytest-" + (Get-Date -Format "yyyyMMdd-HHmmss"))
New-Item -ItemType Directory -Path $Base | Out-Null
python -m pytest -q --basetemp $Base
```

A test run is successful only when pytest reports its summary and exits with code zero. Platform-specific skips (for example POSIX-only process assertions or Windows symlink privilege limitations) should be reported as skips, not as passes.

## Configuration

When `sentinel start` runs from the Sentinel source repository root, it defaults to `configs/development.yaml`. Installed CLI deployments use the packaged resource `sentinel/configs/development.yaml` as their default configuration.

For an installed deployment, supply an explicit configuration path:

```powershell
sentinel start --config "C:\Sentinel\config\production.yaml"
```

The production example is `configs/production.yaml`; it requires deployment-specific TLS certificate paths and administrator credentials supplied through the documented environment variables. Do not copy production secrets into the repository. Installed deployments never fall back to the development configuration.

## Project boundaries

The current repository is a Python application/platform foundation, not a bootable replacement for Windows, Linux, Android, or iOS. Device, communication, vision, and cross-device capabilities should be described according to their implemented interfaces and runtime support, not the long-term product vision.
