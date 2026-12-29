
import pytest

from sentinel.core.exceptions import ConfigurationError
from sentinel.infrastructure.configuration import Configuration


def test_load_configuration() -> None:
    config = Configuration()
    config.load("configs/development.yaml")

    assert config.get("logging.level") == "INFO"


def test_missing_file() -> None:
    config = Configuration()

    with pytest.raises(FileNotFoundError):
        config.load("missing.yaml")


def test_default_value() -> None:
    config = Configuration()

    assert config.get("unknown.key", "default") == "default"


def test_exists() -> None:
    config = Configuration()
    config.load("configs/development.yaml")

    assert config.exists("logging.level")

def test_validate_default_configuration() -> None:
    config = Configuration()

    config.validate()


def test_validate_memory_backend() -> None:
    config = Configuration.from_dict(
        {
            "knowledge": {
                "backend": "memory",
            },
        }
    )

    config.validate()


def test_validate_sqlite_backend() -> None:
    config = Configuration.from_dict(
        {
            "knowledge": {
                "backend": "sqlite",
                "database_path": "data/knowledge.db",
            },
        }
    )

    config.validate()


def test_validate_rejects_unknown_backend() -> None:
    config = Configuration.from_dict(
        {
            "knowledge": {
                "backend": "redis",
            },
        }
    )

    with pytest.raises(
        ConfigurationError,
        match="Unsupported knowledge backend",
    ):
        config.validate()


def test_validate_rejects_invalid_backend_type() -> None:
    config = Configuration.from_dict(
        {
            "knowledge": {
                "backend": 123,
            },
        }
    )

    with pytest.raises(
        ConfigurationError,
        match="knowledge.backend must be a string",
    ):
        config.validate()


def test_validate_rejects_invalid_database_path() -> None:
    config = Configuration.from_dict(
        {
            "knowledge": {
                "backend": "sqlite",
                "database_path": 123,
            },
        }
    )

    with pytest.raises(
        ConfigurationError,
        match="knowledge.database_path",
    ):
        config.validate()


def test_validate_rejects_empty_database_path() -> None:
    config = Configuration.from_dict(
        {
            "knowledge": {
                "backend": "sqlite",
                "database_path": "   ",
            },
        }
    )

    with pytest.raises(
        ConfigurationError,
        match="database_path cannot be empty",
    ):
        config.validate()

def test_from_dict_rejects_non_mapping() -> None:
    with pytest.raises(TypeError, match="dictionary"):
        Configuration.from_dict([])  # type: ignore[arg-type]


def test_get_returns_deep_copy() -> None:
    config = Configuration.from_dict(
        {
            "database": {
                "options": {
                    "timeout": 30,
                },
            },
        }
    )

    value = config.get("database.options")

    value["timeout"] = 999

    assert config.get("database.options")["timeout"] == 30


def test_exists_handles_none_value() -> None:
    config = Configuration.from_dict(
        {
            "feature": None,
        }
    )

    assert config.exists("feature") is True


def test_invalid_configuration_key() -> None:
    config = Configuration()

    with pytest.raises(ValueError):
        config.get("")

    with pytest.raises(ValueError):
        config.get("database..host")


def test_load_uses_copy() -> None:
    config = Configuration.from_dict(
        {
            "feature": {
                "enabled": True,
            },
        }
    )

    exported = config.as_dict()
    exported["feature"]["enabled"] = False

    assert config.get("feature.enabled") is True


def test_validate_accepts_disabled_control_plane_tls() -> None:
    config = Configuration.from_dict(
        {
            "control_plane": {
                "tls": {
                    "enabled": False,
                },
            },
        }
    )

    config.validate()


def test_validate_accepts_enabled_control_plane_tls() -> None:
    config = Configuration.from_dict(
        {
            "control_plane": {
                "tls": {
                    "enabled": True,
                    "certfile": "certs/server-cert.pem",
                    "keyfile": "certs/server-key.pem",
                },
            },
        }
    )

    config.validate()


def test_validate_rejects_non_mapping_control_plane_configuration() -> None:
    config = Configuration.from_dict(
        {
            "control_plane": [],
        }
    )

    with pytest.raises(
        ConfigurationError,
        match="control_plane",
    ):
        config.validate()


def test_validate_rejects_non_boolean_tls_enabled() -> None:
    config = Configuration.from_dict(
        {
            "control_plane": {
                "tls": {
                    "enabled": "true",
                },
            },
        }
    )

    with pytest.raises(
        ConfigurationError,
        match="enabled",
    ):
        config.validate()


def test_validate_rejects_enabled_tls_without_certificate_paths() -> None:
    config = Configuration.from_dict(
        {
            "control_plane": {
                "tls": {
                    "enabled": True,
                },
            },
        }
    )

    with pytest.raises(
        ConfigurationError,
        match="certfile|keyfile",
    ):
        config.validate()


def test_validate_rejects_empty_tls_certificate_path() -> None:
    config = Configuration.from_dict(
        {
            "control_plane": {
                "tls": {
                    "enabled": True,
                    "certfile": " ",
                    "keyfile": "certs/server-key.pem",
                },
            },
        }
    )

    with pytest.raises(
        ConfigurationError,
        match="certfile",
    ):
        config.validate()


def test_validate_accepts_authentication_with_tls() -> None:
    config = Configuration.from_dict(
        {
            "control_plane": {
                "tls": {
                    "enabled": True,
                    "certfile": "secrets/tls/server-cert.pem",
                    "keyfile": "secrets/tls/server-key.pem",
                },
                "authentication": {"enabled": True},
            },
        }
    )
    config.validate()


def test_authentication_requires_tls() -> None:
    config = Configuration.from_dict(
        {
            "control_plane": {
                "tls": {"enabled": False},
                "authentication": {"enabled": True},
            },
        }
    )
    with pytest.raises(ConfigurationError, match="requires TLS"):
        config.validate()


def test_authentication_enabled_must_be_boolean() -> None:
    config = Configuration.from_dict(
        {
            "control_plane": {
                "tls": {
                    "enabled": True,
                    "certfile": "certs/server.pem",
                    "keyfile": "certs/server-key.pem",
                },
                "authentication": {"enabled": "true"},
            },
        }
    )
    with pytest.raises(ConfigurationError, match="must be a Boolean"):
        config.validate()


def test_authentication_configuration_must_be_mapping() -> None:
    config = Configuration.from_dict(
        {"control_plane": {"authentication": []}}
    )
    with pytest.raises(ConfigurationError, match="authentication"):
        config.validate()


def test_validate_embedding_configuration_defaults() -> None:
    config = Configuration.from_dict({"knowledge": {}})
    config.validate()

    assert config.get("knowledge.embedding.provider", "dummy") == "dummy"


def test_validate_sentence_transformer_configuration() -> None:
    config = Configuration.from_dict(
        {
            "knowledge": {
                "embedding": {
                    "provider": "sentence-transformers",
                    "model": (
                        "sentence-transformers/"
                        "paraphrase-multilingual-MiniLM-L12-v2"
                    ),
                    "device": "cpu",
                    "batch_size": 32,
                },
            },
        }
    )

    config.validate()


@pytest.mark.parametrize("provider", ["unknown", "", 123])
def test_validate_rejects_invalid_embedding_provider(provider) -> None:
    config = Configuration.from_dict(
        {"knowledge": {"embedding": {"provider": provider}}}
    )

    with pytest.raises(ConfigurationError, match="embedding.provider"):
        config.validate()


@pytest.mark.parametrize("batch_size", [0, -1, True, "32"])
def test_validate_rejects_invalid_embedding_batch_size(batch_size) -> None:
    config = Configuration.from_dict(
        {"knowledge": {"embedding": {"batch_size": batch_size}}}
    )

    with pytest.raises(ConfigurationError, match="embedding.batch_size"):
        config.validate()


@pytest.mark.parametrize("field", ["model", "device"])
@pytest.mark.parametrize("value", ["", "   ", 123])
def test_validate_rejects_invalid_embedding_text_settings(field, value) -> None:
    config = Configuration.from_dict(
        {"knowledge": {"embedding": {field: value}}}
    )

    with pytest.raises(ConfigurationError, match=f"embedding.{field}"):
        config.validate()


def test_validate_rejects_non_mapping_embedding_configuration() -> None:
    config = Configuration.from_dict(
        {"knowledge": {"embedding": []}}
    )

    with pytest.raises(ConfigurationError, match="knowledge.embedding"):
        config.validate()

def test_sync_disabled_by_default() -> None:
    Configuration().validate()


def test_sync_enabled_requires_sqlite_tls_and_authentication() -> None:
    config = Configuration.from_dict(
        {
            "sync": {"enabled": True, "device_id": "device-local"},
            "storage": {"backend": "sqlite", "database": "data/sync.db"},
            "control_plane": {
                "tls": {
                    "enabled": True,
                    "certfile": "certs/server.pem",
                    "keyfile": "certs/server-key.pem",
                },
                "authentication": {"enabled": True},
            },
        }
    )
    config.validate()


@pytest.mark.parametrize("sync_value", [None, [], "enabled"])
def test_sync_configuration_must_be_mapping(sync_value) -> None:
    config = Configuration.from_dict({"sync": sync_value})
    with pytest.raises(ConfigurationError, match="sync.*mapping"):
        config.validate()


@pytest.mark.parametrize("enabled", ["true", 1, None])
def test_sync_enabled_must_be_boolean(enabled) -> None:
    config = Configuration.from_dict({"sync": {"enabled": enabled}})
    with pytest.raises(ConfigurationError, match="sync.enabled.*Boolean"):
        config.validate()


@pytest.mark.parametrize("device_id", ["", " ", "../device", "device with spaces", 123])
def test_sync_enabled_rejects_invalid_device_id(device_id) -> None:
    config = Configuration.from_dict(
        {
            "sync": {"enabled": True, "device_id": device_id},
            "storage": {"backend": "sqlite"},
            "control_plane": {
                "tls": {"enabled": True, "certfile": "cert.pem", "keyfile": "key.pem"},
                "authentication": {"enabled": True},
            },
        }
    )
    with pytest.raises(ConfigurationError, match="sync.device_id"):
        config.validate()


def test_sync_enabled_rejects_non_sqlite_storage() -> None:
    config = Configuration.from_dict(
        {
            "sync": {"enabled": True, "device_id": "device-local"},
            "storage": {"backend": "memory"},
            "control_plane": {
                "tls": {"enabled": True, "certfile": "cert.pem", "keyfile": "key.pem"},
                "authentication": {"enabled": True},
            },
        }
    )
    with pytest.raises(ConfigurationError, match="storage.backend.*sqlite"):
        config.validate()


def test_sync_enabled_requires_tls() -> None:
    config = Configuration.from_dict(
        {
            "sync": {"enabled": True, "device_id": "device-local"},
            "storage": {"backend": "sqlite"},
            "control_plane": {
                "tls": {"enabled": False},
                "authentication": {"enabled": False},
            },
        }
    )
    with pytest.raises(ConfigurationError, match="requires Control Plane TLS"):
        config.validate()


def test_sync_enabled_requires_authentication() -> None:
    config = Configuration.from_dict(
        {
            "sync": {"enabled": True, "device_id": "device-local"},
            "storage": {"backend": "sqlite"},
            "control_plane": {
                "tls": {"enabled": True, "certfile": "cert.pem", "keyfile": "key.pem"},
                "authentication": {"enabled": False},
            },
        }
    )
    with pytest.raises(
        ConfigurationError, match="requires Control Plane authentication"
    ):
        config.validate()

def test_load_rejects_python_object_construction_tag(tmp_path) -> None:
    path = tmp_path / "unsafe_tag.yaml"
    path.write_text(
        "!!python/object/apply:os.system ['echo unsafe']\\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigurationError, match="Invalid YAML"):
        Configuration().load(path)


def test_load_rejects_multiple_yaml_documents(tmp_path) -> None:
    path = tmp_path / "multiple_documents.yaml"
    path.write_text("first: 1\\n---\\nsecond: 2\\n", encoding="utf-8")

    with pytest.raises(ConfigurationError, match="Invalid YAML"):
        Configuration().load(path)


def test_load_rejects_duplicate_yaml_keys(tmp_path) -> None:
    path = tmp_path / "duplicate.yaml"
    path.write_text(
        "feature:\n  enabled: true\n  enabled: false\n",
        encoding="utf-8",
    )

    config = Configuration()

    with pytest.raises(ConfigurationError, match="Invalid YAML"):
        config.load(path)


def test_load_rejects_duplicate_nested_yaml_keys(tmp_path) -> None:
    path = tmp_path / "duplicate_nested.yaml"
    path.write_text(
        "outer:\n  inner:\n    value: first\n"
        "    value: second\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigurationError, match="Invalid YAML"):
        Configuration().load(path)


def test_load_rejects_configuration_over_one_mib(tmp_path) -> None:
    path = tmp_path / "large.yaml"
    path.write_bytes(b"a: " + b"x" * (1024 * 1024))

    with pytest.raises(ConfigurationError, match="maximum size"):
        Configuration().load(path)


def test_load_accepts_configuration_at_size_limit(tmp_path) -> None:
    path = tmp_path / "limit.yaml"
    content = b"a: " + b"x" * (1024 * 1024 - 3)
    assert len(content) == 1024 * 1024
    path.write_bytes(content)

    config = Configuration()
    config.load(path)

    assert config.get("a") == "x" * (1024 * 1024 - 3)


def test_duplicate_yaml_keys_preserve_previous_configuration(
    tmp_path,
) -> None:
    config = Configuration.from_dict({"stable": "original"})

    path = tmp_path / "duplicate.yaml"
    path.write_text("stable: first\nstable: second\n", encoding="utf-8")

    with pytest.raises(ConfigurationError):
        config.load(path)

    assert config.get("stable") == "original"


def test_load_rejects_yaml_excessive_nesting(tmp_path) -> None:
    path = tmp_path / "deep.yaml"
    path.write_text("[" * 65 + "0" + "]" * 65, encoding="utf-8")

    with pytest.raises(ConfigurationError, match="Invalid YAML"):
        Configuration().load(path)


def test_load_accepts_yaml_at_nesting_limit(tmp_path) -> None:
    path = tmp_path / "depth_limit.yaml"
    nested = "[" * 63 + "0" + "]" * 63
    path.write_text("root: " + nested, encoding="utf-8")

    config = Configuration()
    config.load(path)

    value = config.get("root")
    for _ in range(63):
        assert isinstance(value, list)
        value = value[0]
    assert value == 0

def test_load_rejects_yaml_excessive_event_count(tmp_path) -> None:
    path = tmp_path / "many_events.yaml"
    path.write_text("[" + ",".join(["0"] * 100_001) + "]", encoding="utf-8")

    with pytest.raises(ConfigurationError, match="Invalid YAML"):
        Configuration().load(path)



def test_load_rejects_self_referential_yaml_list(tmp_path) -> None:
    config_file = tmp_path / "cycle.yaml"
    config_file.write_text("root: &root [*root]\n", encoding="utf-8")

    with pytest.raises(ConfigurationError, match="cyclic references"):
        Configuration().load(config_file)


def test_load_rejects_self_referential_yaml_mapping(tmp_path) -> None:
    config_file = tmp_path / "cycle.yaml"
    config_file.write_text("root: &root {self: *root}\n", encoding="utf-8")

    with pytest.raises(ConfigurationError, match="cyclic references"):
        Configuration().load(config_file)


def test_load_accepts_shared_yaml_aliases(tmp_path) -> None:
    config_file = tmp_path / "aliases.yaml"
    config_file.write_text(
        "base: &base [1, 2, 3]\ncopy: [*base, *base]\n",
        encoding="utf-8",
    )

    config = Configuration()
    config.load(config_file)

    assert config.get("base") == [1, 2, 3]
    assert config.get("copy") == [[1, 2, 3], [1, 2, 3]]


def test_load_cycle_rejection_preserves_previous_configuration(tmp_path) -> None:
    config = Configuration.from_dict({"stable": "original"})

    config_file = tmp_path / "cycle.yaml"
    config_file.write_text("root: &root [*root]\n", encoding="utf-8")

    with pytest.raises(ConfigurationError, match="cyclic references"):
        config.load(config_file)

    assert config.get("stable") == "original"
    assert config.exists("stable")
    assert not config.exists("root")
