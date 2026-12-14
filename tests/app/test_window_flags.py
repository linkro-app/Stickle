"""Keeping a window above others, or not, as it is shown again."""

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtWidgets import QWidget
from pytestqt.qtbot import QtBot

from stickle.app.window_flags import set_stays_on_top


def window(qtbot: QtBot) -> QWidget:
    made = QWidget()
    qtbot.addWidget(made)
    made.resize(400, 300)
    return made


def test_closed_and_opened_again_it_comes_back_where_its_inside_was(qtbot: QtBot) -> None:
    # Put back by its frame's corner, a frame measured in whole pixels of the
    # screen, a window placed by the app came back a pixel lower each time on a
    # screen scaled to 125%. Off screen the frame is whole pixels at any scale,
    # so what is checked is what Qt goes by: where the inside goes.
    shown = window(qtbot)
    shown.show()
    qtbot.waitExposed(shown)
    shown.setGeometry(300, 200, 400, 300)  # placed by the app, by its inside
    assert shown.frameGeometry().topLeft() != shown.geometry().topLeft()  # it has a frame
    shown.close()  # lets go of its native window, keeps where it was
    assert not shown.testAttribute(Qt.WidgetAttribute.WA_WState_Created)

    set_stays_on_top(shown, True)

    assert shown.geometry() == QRect(300, 200, 400, 300)
    shown.show()
    qtbot.waitExposed(shown)
    assert shown.geometry() == QRect(300, 200, 400, 300)


def test_placed_but_never_sized_it_is_still_sized_by_what_it_holds(qtbot: QtBot) -> None:
    shown = QWidget()
    qtbot.addWidget(shown)
    shown.show()
    qtbot.waitExposed(shown)
    shown.move(300, 200)
    shown.close()
    assert not shown.testAttribute(Qt.WidgetAttribute.WA_Resized)

    set_stays_on_top(shown, True)

    assert not shown.testAttribute(Qt.WidgetAttribute.WA_Resized)


def test_moved_by_its_frame_before_it_is_shown_it_comes_up_there(qtbot: QtBot) -> None:
    hidden = window(qtbot)
    hidden.move(150, 80)  # where its frame goes

    set_stays_on_top(hidden, True)
    hidden.show()
    qtbot.waitExposed(hidden)

    assert hidden.frameGeometry().topLeft() == QPoint(150, 80)


def test_never_placed_it_is_still_placed_by_the_system(qtbot: QtBot) -> None:
    hidden = window(qtbot)
    resized = hidden.testAttribute(Qt.WidgetAttribute.WA_Resized)

    set_stays_on_top(hidden, True)

    assert not hidden.testAttribute(Qt.WidgetAttribute.WA_Moved)  # Qt centres it as it shows
    assert hidden.testAttribute(Qt.WidgetAttribute.WA_Resized) == resized
