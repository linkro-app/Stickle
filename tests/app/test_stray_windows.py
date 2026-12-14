"""Building a window shows none of its parts as a window of its own.

A widget made with no parent and made visible before a layout takes it comes up
as a window of its own: an empty little window on screen for a moment, gone as
the layout takes it (on a slow first start, several one after another).
"""

from collections.abc import Iterator
from pathlib import Path
from typing import override

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject
from PySide6.QtWidgets import QWidget
from pytestqt.qtbot import QtBot
from test_accessibility import RECOVERY_KEY, close

from stickle.app.first_run import FirstRunDialog
from stickle.app.i18n import Translations
from stickle.app.master_password import MasterPasswords
from stickle.app.recovery_dialog import KINDS, Problem, RecoveryDialog
from stickle.app.recovery_key_dialog import RecoveryKeyDialog
from stickle.app.secret_dialogs import SecretTitleDialog
from stickle.data.export import ExportResult
from stickle.data.schema import NotesDiff


class ShownAlone(QObject):
    """The widgets shown as windows of their own while it watches."""

    def __init__(self) -> None:
        super().__init__()
        self.shown: list[str] = []

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Show and isinstance(watched, QWidget) and watched.isWindow():
            self.shown.append(type(watched).__name__)
        return False


@pytest.fixture
def shown_alone(qtbot: QtBot) -> Iterator[list[str]]:
    app = QCoreApplication.instance()
    assert app is not None
    watch = ShownAlone()
    app.installEventFilter(watch)
    yield watch.shown
    app.removeEventFilter(watch)


def master() -> MasterPasswords:
    return MasterPasswords(
        exists=lambda: False,
        set=lambda _: None,
        change=lambda _current, _new: None,
        check=lambda _: True,
        opens_notes=lambda _: False,
        recovery_key_opens=lambda _: True,
    )


def no_export(_folder: Path) -> ExportResult:
    raise AssertionError("not exported here")


def test_no_part_of_a_window_comes_up_on_its_own(shown_alone: list[str], tmp_path: Path) -> None:
    # Every part these show only at times, here shown.
    diff = NotesDiff(missing=["회의록"], changed=[""], added=["새 메모"])
    windows: list[QWidget] = [
        FirstRunDialog(
            RECOVERY_KEY,
            True,
            True,
            Translations(tmp_path / "no translations"),
            login_may_be_blocked=True,
            master=master(),
        ),
        *(
            RecoveryDialog(
                Problem(kind, diff=diff),
                tmp_path,
                export=no_export,
                can_recover=True,
                can_use_master=True,
            )
            for kind in KINDS
        ),
        RecoveryKeyDialog(RECOVERY_KEY, reason="Your notes are protected with a password."),
        SecretTitleDialog(making=True),
    ]
    try:
        assert shown_alone == []
    finally:
        close(*windows)
