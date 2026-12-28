from __future__ import annotations

import hashlib
from pathlib import Path
from types import ModuleType

import pytest

from sentinel.execution.worker import _PinnedSourceLoader
from sentinel.plugins.manifest import (
    PluginManifest,
    PluginTrustStore,
    TrustedPluginRecord,
)


def test_trust_store_rejects_a_changed_pinned_dependency(monkeypatch) -> None:
    manifest = PluginManifest(
        "dependency-test",
        "Dependency Test",
        "1.0.0",
        {"load": "tests.execution.worker_fixtures:plugin_hook"},
    )
    trust = PluginTrustStore(
        (
            TrustedPluginRecord(
                "dependency-test",
                "1.0.0",
                dict(manifest.hooks),
                {"load": "a" * 64},
                {"trusted_dependency": "b" * 64},
            ),
        )
    )
    monkeypatch.setattr(
        "sentinel.plugins.manifest.hash_module_source",
        lambda _module: "c" * 64,
    )

    with pytest.raises(PermissionError, match="dependency"):
        trust.verify_dependencies(manifest)


def test_worker_rejects_dependency_replaced_after_resolution(tmp_path: Path) -> None:
    source = tmp_path / "dependency.py"
    admitted_bytes = b"VALUE = 'admitted'\n"
    source.write_bytes(admitted_bytes)
    loader = _PinnedSourceLoader(
        str(source), hashlib.sha256(admitted_bytes).hexdigest()
    )
    source.write_bytes(b"VALUE = 'substituted'\n")
    module = ModuleType("dependency")

    with pytest.raises(ImportError, match="trusted content"):
        loader.exec_module(module)

    assert not hasattr(module, "VALUE")
