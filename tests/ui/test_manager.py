import pytest

from sentinel.ui.exceptions import NoNavigableViewsError, ViewNotFoundError
from sentinel.ui.manager import SentinelUIManager
from sentinel.ui.view import UIView
from sentinel.ui.window import UIWindow


def test_window_property():

    manager = SentinelUIManager()

    assert manager.window is None


def test_set_window():

    manager = SentinelUIManager()

    window = UIWindow("Sentinel")

    manager.set_window(window)

    assert manager.get_window() is window


def test_add_view():

    manager = SentinelUIManager()

    view = UIView("home")

    manager.add_view(view)

    assert len(manager) == 1


def test_get_view():

    manager = SentinelUIManager()

    view = UIView("home")

    manager.add_view(view)

    assert manager.get_view("home") is view


def test_remove_view():

    manager = SentinelUIManager()

    view = UIView("home")

    manager.add_view(view)

    manager.remove_view("home")

    assert len(manager) == 0


def test_missing_view():

    manager = SentinelUIManager()

    with pytest.raises(ViewNotFoundError):
        manager.get_view("missing")


def test_views():

    manager = SentinelUIManager()

    manager.add_view(UIView("one"))
    manager.add_view(UIView("two"))

    assert len(manager.views()) == 2


def test_clear():

    manager = SentinelUIManager()

    manager.add_view(UIView("home"))
    manager.set_window(UIWindow("Sentinel"))

    manager.clear()

    assert len(manager) == 0
    assert manager.window is None


def test_to_dict():

    manager = SentinelUIManager()

    manager.set_window(UIWindow("Sentinel"))
    manager.add_view(UIView("home"))

    data = manager.to_dict()

    assert data["window"]["title"] == "Sentinel"
    assert len(data["views"]) == 1

def test_activate_view_shows_selected_and_hides_others() -> None:
    manager = SentinelUIManager()
    home = UIView("home")
    settings = UIView("settings")
    manager.add_view(home)
    manager.add_view(settings)

    activated = manager.activate_view("settings")

    assert activated is settings
    assert settings.state.value == "active"
    assert home.state.value == "hidden"


def test_activate_missing_view_does_not_change_registered_views() -> None:
    manager = SentinelUIManager()
    home = UIView("home")
    manager.add_view(home)

    with pytest.raises(ViewNotFoundError):
        manager.activate_view("missing")

    assert home.state.value == "created"


def test_activate_view_moves_focus_and_hides_previous_view() -> None:
    manager = SentinelUIManager()
    home = UIView("home")
    settings = UIView("settings")
    manager.add_view(home)
    manager.add_view(settings)
    manager.activate_view("home")

    manager.activate_view("settings")

    assert home.state.value == "hidden"
    assert home.focused is False
    assert settings.state.value == "active"
    assert settings.focused is True


def test_clear_focus_clears_all_registered_views() -> None:
    manager = SentinelUIManager()
    home = UIView("home")
    settings = UIView("settings")
    manager.add_view(home)
    manager.add_view(settings)
    manager.activate_view("settings")

    manager.clear_focus()

    assert home.focused is False
    assert settings.focused is False
    assert settings.state.value == "active"


def test_navigate_forward_and_wraps() -> None:
    manager = SentinelUIManager()
    home = UIView("home")
    settings = UIView("settings")
    about = UIView("about")
    for view in (home, settings, about):
        manager.add_view(view)

    assert manager.navigate() is home
    assert manager.navigate() is settings
    assert manager.navigate() is about
    assert manager.navigate() is home
    assert home.focused is True
    assert about.state.value == "hidden"


def test_navigate_backward_and_wraps() -> None:
    manager = SentinelUIManager()
    home = UIView("home")
    settings = UIView("settings")
    about = UIView("about")
    for view in (home, settings, about):
        manager.add_view(view)

    assert manager.navigate(-1) is about
    assert manager.navigate(-1) is settings
    assert manager.navigate(-1) is home


@pytest.mark.parametrize("direction", [0, 2, -2])
def test_navigate_rejects_invalid_direction(direction: int) -> None:
    manager = SentinelUIManager()
    manager.add_view(UIView("home"))

    with pytest.raises(ValueError, match="direction"):
        manager.navigate(direction)


def test_navigate_without_views_raises_specific_error() -> None:
    from sentinel.ui.exceptions import NoNavigableViewsError

    manager = SentinelUIManager()

    with pytest.raises(NoNavigableViewsError):
        manager.navigate()


def test_navigation_history_back_and_forward() -> None:
    manager = SentinelUIManager()
    home = UIView("home")
    settings = UIView("settings")
    about = UIView("about")
    for view in (home, settings, about):
        manager.add_view(view)

    manager.activate_view("home")
    manager.activate_view("settings")
    manager.activate_view("about")

    assert manager.go_back() is settings
    assert settings.focused is True
    assert manager.go_back() is home
    assert manager.go_forward() is settings
    assert manager.go_forward() is about


def test_navigation_history_skips_removed_views() -> None:
    manager = SentinelUIManager()
    home = UIView("home")
    settings = UIView("settings")
    about = UIView("about")
    for view in (home, settings, about):
        manager.add_view(view)

    manager.activate_view("home")
    manager.activate_view("settings")
    manager.activate_view("about")
    manager.remove_view("settings")

    assert manager.go_back() is home


def test_navigation_history_new_activation_discards_forward_history() -> None:
    manager = SentinelUIManager()
    home = UIView("home")
    settings = UIView("settings")
    about = UIView("about")
    for view in (home, settings, about):
        manager.add_view(view)

    manager.activate_view("home")
    manager.activate_view("settings")
    manager.activate_view("about")
    manager.go_back()
    manager.activate_view("home")

    with pytest.raises(NoNavigableViewsError):
        manager.go_forward()


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("Tab", "settings"),
        ("Shift+Tab", "home"),
        ("Alt+Left", "home"),
        ("Alt+Right", "settings"),
    ],
)
def test_keyboard_shortcut_dispatch(key: str, expected: str) -> None:
    manager = SentinelUIManager()
    home = UIView("home")
    settings = UIView("settings")
    manager.add_view(home)
    manager.add_view(settings)

    if key == "Tab":
        manager.activate_view("home")
    elif key == "Shift+Tab":
        manager.activate_view("settings")
    elif key == "Alt+Left":
        manager.activate_view("home")
        manager.activate_view("settings")
    else:
        manager.activate_view("home")
        manager.activate_view("settings")
        manager.go_back()

    result = manager.handle_key(key)

    assert result is not None
    assert result.name == expected


def test_unknown_keyboard_shortcut_is_ignored() -> None:
    manager = SentinelUIManager()
    manager.add_view(UIView("home"))

    assert manager.handle_key("CTRL+Q") is None


def test_keyboard_shortcut_rejects_non_string_input() -> None:
    manager = SentinelUIManager()

    with pytest.raises(ValueError, match="key must be a string"):
        manager.handle_key(12)  # type: ignore[arg-type]


def test_navigation_state_snapshot_is_serializable_and_owner_scoped() -> None:
    manager = SentinelUIManager()
    home = UIView("home")
    settings = UIView("settings")
    manager.add_view(home)
    manager.add_view(settings)
    manager.activate_view("home")
    manager.activate_view("settings")

    snapshot = manager.navigation_state()

    assert snapshot == {
        "active_view": "settings",
        "history": ["home", "settings"],
        "history_index": 1,
    }
    assert manager.to_dict()["navigation"] == snapshot


def test_navigation_state_filters_removed_views() -> None:
    manager = SentinelUIManager()
    home = UIView("home")
    settings = UIView("settings")
    manager.add_view(home)
    manager.add_view(settings)
    manager.activate_view("home")
    manager.activate_view("settings")
    manager.remove_view("home")

    snapshot = manager.navigation_state()

    assert snapshot["active_view"] == "settings"
    assert snapshot["history"] == ["settings"]


def test_view_activation_emits_accessibility_announcement_once() -> None:
    manager = SentinelUIManager()
    view = UIView(
        "settings",
        accessible_name="Settings",
        description="Manage Sentinel preferences",
    )
    manager.add_view(view)

    manager.activate_view("settings")
    events = manager.drain_accessibility_events()

    assert events == [
        {
            "sequence": 1,
            "event": "view_activated",
            "role": "region",
            "name": "Settings",
            "description": "Manage Sentinel preferences",
        }
    ]
    assert manager.drain_accessibility_events() == []


def test_history_navigation_emits_accessibility_announcement() -> None:
    manager = SentinelUIManager()
    home = UIView("home")
    settings = UIView("settings", accessible_name="Settings")
    manager.add_view(home)
    manager.add_view(settings)
    manager.activate_view("home")
    manager.activate_view("settings")
    manager.drain_accessibility_events()

    manager.go_back()

    events = manager.drain_accessibility_events()
    assert len(events) == 1
    assert events[0]["name"] == "home"
    assert events[0]["sequence"] == 3


def test_clear_discards_pending_accessibility_events() -> None:
    manager = SentinelUIManager()
    manager.add_view(UIView("home"))
    manager.activate_view("home")

    manager.clear()

    assert manager.drain_accessibility_events() == []


def test_navigation_state_preserves_cursor_with_repeated_views() -> None:
    manager = SentinelUIManager()
    home = UIView("home")
    settings = UIView("settings")
    manager.add_view(home)
    manager.add_view(settings)

    manager.activate_view("home")
    manager.activate_view("settings")
    manager.activate_view("home")

    snapshot = manager.navigation_state()

    assert snapshot == {
        "active_view": "home",
        "history": ["home", "settings", "home"],
        "history_index": 2,
    }

    assert manager.go_back() is settings
    assert manager.navigation_state()["history_index"] == 1
    assert manager.go_forward() is home
    assert manager.navigation_state()["history_index"] == 2


def test_removing_active_view_clears_its_focus() -> None:
    manager = SentinelUIManager()
    home = UIView("home")
    settings = UIView("settings")
    manager.add_view(home)
    manager.add_view(settings)
    manager.activate_view("home")
    manager.activate_view("settings")

    manager.remove_view("settings")

    assert settings.focused is False
    assert manager.navigation_state()["active_view"] is None
    assert manager.navigation_state()["history"] == ["home"]
    assert manager.go_back() is home


def test_removed_view_history_is_not_restored_when_name_is_reused() -> None:
    manager = SentinelUIManager()
    home = UIView("home")
    settings = UIView("settings")
    manager.add_view(home)
    manager.add_view(settings)
    manager.activate_view("home")
    manager.activate_view("settings")

    manager.remove_view("settings")
    replacement = UIView("settings")
    manager.add_view(replacement)

    assert manager.go_back() is home
    with pytest.raises(NoNavigableViewsError):
        manager.go_forward()

def test_removing_first_active_view_preserves_back_fallback() -> None:
    manager = SentinelUIManager()
    home = UIView("home")
    settings = UIView("settings")
    manager.add_view(home)
    manager.add_view(settings)

    manager.activate_view("home")
    manager.remove_view("home")

    assert manager.navigation_state() == {
        "active_view": None,
        "history": ["settings"],
        "history_index": -1,
    }
    assert manager.go_back() is settings
    assert settings.state.value == "active"
    assert settings.focused is True


def test_removing_only_active_view_leaves_no_back_destination() -> None:
    manager = SentinelUIManager()
    home = UIView("home")
    manager.add_view(home)
    manager.activate_view("home")

    manager.remove_view("home")

    assert manager.navigation_state() == {
        "active_view": None,
        "history": [],
        "history_index": -1,
    }
    with pytest.raises(NoNavigableViewsError):
        manager.go_back()

