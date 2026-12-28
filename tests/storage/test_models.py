from dataclasses import fields

from sentinel.storage.models import StorageItem


def test_storage_item_retains_key_and_value() -> None:
    item = StorageItem(key="profile", value={"active": True})
    assert item.key == "profile"
    assert item.value == {"active": True}


def test_storage_item_is_a_slotted_dataclass() -> None:
    item = StorageItem(key="x", value=1)
    assert [field.name for field in fields(StorageItem)] == ["key", "value"]
    assert not hasattr(item, "extra")
