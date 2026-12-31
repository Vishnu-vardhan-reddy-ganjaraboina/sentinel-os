import pytest

from sentinel.ui.exceptions import ViewNotFoundError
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
