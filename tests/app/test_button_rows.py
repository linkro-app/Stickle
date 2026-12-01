"""Tab goes through a dialog's buttons as their row is laid out, and Enter presses the
one made default, on every desktop."""

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QDialog,
    QDialogButtonBox,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)
from pytestqt.qtbot import QtBot
from screen_checks import out_of_order
from test_master_password import GnomeButtonBox

from stickle.app import password_dialog, recovery_key_dialog
from stickle.app.button_rows import ButtonRow, laid_out
from stickle.app.password_dialog import PasswordDialog
from stickle.app.recovery_key_dialog import EnterRecoveryKeyDialog

Role = QDialogButtonBox.ButtonRole


def _window(qtbot: QtBot, row: ButtonRow) -> tuple[QDialog, QLineEdit]:
    """A window with a field above the row (kept by the caller: Qt deletes it otherwise)."""
    dialog = QDialog()
    qtbot.addWidget(dialog)
    layout = QVBoxLayout(dialog)
    field = QLineEdit(dialog)
    layout.addWidget(field)
    layout.addWidget(row)
    return dialog, field


def _show(qtbot: QtBot, field: QLineEdit) -> None:
    window = field.window()
    window.show()
    qtbot.waitExposed(window)
    window.activateWindow()
    field.setFocus()
    QApplication.processEvents()


def _tabbed(field: QLineEdit, times: int, key: Qt.Key = Qt.Key.Key_Tab) -> list[str]:
    """The buttons Tab (or Shift+Tab) comes to from the field, one key at a time."""
    window = field.window()
    went: list[str] = []
    for _ in range(times):
        here = window.focusWidget() or field
        QTest.keyClick(here, key)
        now = window.focusWidget()
        went.append(now.text() if isinstance(now, QAbstractButton) else type(now).__name__)
    return went


def _texts(buttons: list[QAbstractButton]) -> list[str]:
    return [button.text() for button in buttons if button.isVisible()]


def test_on_gnome_tab_goes_through_the_row_left_to_right(qtbot: QtBot) -> None:
    row = GnomeButtonBox()
    acting = row.addButton("Open notes", Role.AcceptRole)
    back = row.addButton("Back", Role.RejectRole)
    _kept, field = _window(qtbot, row)
    acting.setDefault(True)
    _show(qtbot, field)

    assert laid_out(row) == [back, acting]  # laid out as GNOME does: Back first
    assert _tabbed(field, 2) == ["Back", "Open notes"]
    assert _tabbed(field, 1, Qt.Key.Key_Backtab) == ["Back"]


@pytest.mark.parametrize("gnome", [False, True], ids=["this system's row", "a row as on GNOME"])
def test_tab_goes_as_the_row_is_laid_out_on_any_desktop(qtbot: QtBot, gnome: bool) -> None:
    row = GnomeButtonBox() if gnome else ButtonRow()
    row.addButton("OK", Role.AcceptRole)
    row.addButton("Cancel", Role.RejectRole)
    row.addButton("Help", Role.HelpRole)
    _kept, field = _window(qtbot, row)
    _show(qtbot, field)

    assert _tabbed(field, 3) == _texts(laid_out(row))


def test_a_button_added_once_the_row_shows_is_reached_in_its_place(qtbot: QtBot) -> None:
    row = GnomeButtonBox()
    row.addButton("Open notes", Role.AcceptRole)
    row.addButton("Back", Role.RejectRole)
    _kept, field = _window(qtbot, row)
    _show(qtbot, field)

    row.addButton("Use the master password", Role.ActionRole)
    QApplication.processEvents()

    assert _tabbed(field, 3) == _texts(laid_out(row))


def test_a_button_shown_later_is_reached_in_its_place(qtbot: QtBot) -> None:
    row = GnomeButtonBox()
    row.addButton("Open notes", Role.AcceptRole)
    row.addButton("Back", Role.RejectRole)
    later = row.addButton("Use the master password", Role.ActionRole)
    later.hide()
    _kept, field = _window(qtbot, row)
    _show(qtbot, field)

    later.show()
    QApplication.processEvents()

    assert _tabbed(field, 3) == _texts(laid_out(row))


def test_enter_presses_the_button_made_default_before_the_row_was_in_its_window(
    qtbot: QtBot,
) -> None:
    # As the dialogs do: the row is filled, and its default set, before the window
    # has it. On showing, Qt gave Enter to the first button Tab reaches: Back here.
    row = GnomeButtonBox()
    acting = row.addButton("Open notes", Role.AcceptRole)
    back = row.addButton("Back", Role.RejectRole)
    assert isinstance(acting, QPushButton)
    acting.setDefault(True)
    pressed: list[str] = []
    acting.clicked.connect(lambda: pressed.append("Open notes"))
    back.clicked.connect(lambda: pressed.append("Back"))
    _kept, field = _window(qtbot, row)
    _show(qtbot, field)

    assert laid_out(row) == [back, acting]  # Back first, as on GNOME
    QTest.keyClick(field, Qt.Key.Key_Return)

    assert pressed == ["Open notes"]


def test_the_unlock_window_on_gnome_takes_the_password_with_enter(
    qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Found in a VM: the password typed and Enter said "I forgot the password".
    monkeypatch.setattr(password_dialog, "ButtonRow", GnomeButtonBox)
    given: list[str] = []

    def submit(password: str) -> str | None:
        given.append(password)
        return None

    dialog = PasswordDialog(False, submit, can_recover=True, portable=True)
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitExposed(dialog)
    QApplication.processEvents()

    assert _texts(laid_out(dialog.buttons))[0] == dialog.forgot_button.text()  # first, as on GNOME
    QTest.keyClicks(dialog.password, "the round's password")
    QTest.keyClick(dialog.password, Qt.Key.Key_Return)

    assert given == ["the round's password"]
    assert not dialog.forgot


def test_the_recovery_key_window_on_gnome_opens_with_enter(
    qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recovery_key_dialog, "ButtonRow", GnomeButtonBox)
    given: list[str] = []

    def submit(typed: str) -> str | None:
        given.append(typed)
        return None

    dialog = EnterRecoveryKeyDialog(submit)
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitExposed(dialog)
    QApplication.processEvents()

    QTest.keyClicks(dialog.key, "B1P9")
    QTest.keyClick(dialog.key, Qt.Key.Key_Return)

    assert given == ["B1P9"]  # Open notes, not Back


def test_the_recovery_key_window_on_gnome_goes_as_it_reads(
    qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recovery_key_dialog, "ButtonRow", GnomeButtonBox)
    dialog = EnterRecoveryKeyDialog(lambda _typed: None)
    qtbot.addWidget(dialog)
    dialog.ask_for_the_one_before_sync()
    dialog.show()
    qtbot.waitExposed(dialog)
    QApplication.processEvents()

    shown: list[QWidget] = [b for b in laid_out(dialog.buttons) if b.isVisible()]
    assert shown[0] is dialog.cancel_button  # Back before Open notes, as on GNOME
    assert out_of_order(dialog) == []
