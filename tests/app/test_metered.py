"""Whether the connection is metered, as the system tells (here: by hand)."""

from pytestqt.qtbot import QtBot

from stickle.app import metered
from stickle.app.metered import Metered


def test_until_told_it_is_not_known_nor_metered() -> None:
    told = Metered(system=False)
    assert not told.known and not told.metered


def test_what_it_is_told_first_is_said_even_if_not_metered(qtbot: QtBot) -> None:
    told = Metered(system=False)
    with qtbot.waitSignal(told.changed, timeout=100):
        told.tell(False)
    assert told.known and not told.metered


def test_it_says_when_that_changes_and_only_then(qtbot: QtBot) -> None:
    told = Metered(system=False)
    told.tell(False)
    with qtbot.waitSignal(told.changed, timeout=100):
        told.tell(True)
    assert told.metered
    with qtbot.assertNotEmitted(told.changed):
        told.tell(True)


def test_the_app_has_one_for_every_connection_it_makes() -> None:
    assert metered.shared() is metered.shared()
    assert not metered.shared().known  # the tests' own, told by hand
