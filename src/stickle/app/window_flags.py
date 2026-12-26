"""Changing whether a window stays above others, while it is on screen."""

import sys
from typing import cast, override

from PySide6.QtCore import QEvent, QObject, QRect, Qt, QTimer
from PySide6.QtGui import QGuiApplication, QWindow
from PySide6.QtWidgets import QWidget


def stays_on_top(widget: QWidget) -> bool:
    return bool(widget.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)


def set_stays_on_top(widget: QWidget, on_top: bool) -> None:
    """Keep a window above others, or not, without it blinking."""
    if on_top == stays_on_top(widget):
        return
    if not widget.testAttribute(Qt.WidgetAttribute.WA_WState_Created):  # not on screen
        inside = widget.geometry()
        # Where its inside goes, known apart from its frame's corner: it was on
        # screen, or placed by its inside, and not moved by its frame since.
        by_inside = (
            widget.testAttribute(Qt.WidgetAttribute.WA_Moved) and widget.pos() != inside.topLeft()
        )
        resized = widget.testAttribute(Qt.WidgetAttribute.WA_Resized)
        widget.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, on_top)
        if by_inside:
            # Qt puts it back by the corner of its frame, a frame measured in
            # whole pixels of the screen: scaled to 125%, a window closed and
            # opened again came back a pixel lower each time.
            widget.setGeometry(QRect(inside.topLeft(), widget.size()))
            widget.setAttribute(Qt.WidgetAttribute.WA_Resized, resized)
        return
    # Changed on the window as it is: setWindowFlag would destroy and recreate
    # it, which hides it for a moment.
    flags = widget.windowFlags()
    if on_top:
        flags |= Qt.WindowType.WindowStaysOnTopHint
    else:
        # Not with ~: Python's inverse of a Qt flag leaves out the bits it holds
        # for aliases, the close button hint among them. Windows makes the window
        # again from these flags once it is closed, and it came back with no
        # working close button.
        flags = Qt.WindowType(flags.value & ~Qt.WindowType.WindowStaysOnTopHint.value)
    widget.overrideWindowFlags(flags)
    # sys.platform first, spelled out: type checkers on other systems then skip
    # the Windows-only module.
    if sys.platform == "win32" and _native_windows():
        # Only the stacking order: Qt would restyle the window, and a see-through
        # one lost what was drawn in it (see platform/windows/topmost.py).
        from stickle.platform.windows.topmost import set_topmost

        set_topmost(int(widget.winId()), on_top)
    else:
        widget.windowHandle().setFlags(flags)


def _native_windows() -> bool:
    """Real Windows windows (not, say, the off-screen ones of tests)."""
    return QGuiApplication.platformName() == "windows"


def below_the_window_in_front(widget: QWidget) -> None:
    """Windows: a window just taken out of the top, put right below the window in
    front, the one the user went to. Taken out of the top, Windows puts a window
    above every ordinary one, and so above the program the user just clicked."""
    if (
        sys.platform == "win32"
        and _native_windows()
        and widget.testAttribute(Qt.WidgetAttribute.WA_WState_Created)
    ):
        from stickle.platform.windows.foreground import foreground_window
        from stickle.platform.windows.topmost import put_below

        front = foreground_window()
        window = int(widget.winId())
        if front and front != window:
            put_below(window, front)


def keep_stays_on_top(widget: QWidget) -> None:
    """After a window is shown again: as it is meant to be, whatever Qt restored."""
    if (
        sys.platform == "win32"
        and _native_windows()
        and widget.testAttribute(Qt.WidgetAttribute.WA_WState_Created)
    ):
        from stickle.platform.windows.topmost import set_topmost

        # Qt shows a window with the flags it last applied itself, which the
        # stacking-order change above leaves as they were.
        set_topmost(int(widget.winId()), stays_on_top(widget))


# The windows a window opened over another is kept with: not menus, tooltips and
# the like, which Qt places itself.
_OWNED_KINDS = (Qt.WindowType.Window, Qt.WindowType.Dialog, Qt.WindowType.Sheet)


def keep_with_owner(window: QWidget) -> None:
    """A window opened over another (a dialog over a note) belongs to it each time
    it is shown. Qt 6.12 no longer makes it so when the other is a tool window,
    as notes are outside X11. On Windows it also stays above others while its
    owner does: Windows keeps a window made with a topmost owner in the topmost
    band, but not one given its owner later, and a note's dialogs showed below
    the pinned notes. Not by its own on-top flag (see keep_up_with_owner): a
    pinned note left the band as its Earlier versions window closed."""
    if window.windowType() not in _OWNED_KINDS:
        return
    if window.findChild(_Owned, options=Qt.FindChildOption.FindDirectChildrenOnly) is None:
        _Owned(window)


class _Owned(QObject):
    """Watches a window kept with its owner (see keep_with_owner)."""

    def __init__(self, window: QWidget) -> None:
        super().__init__(window)
        window.installEventFilter(self)

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            watched is self.parent()
            and event.type() == QEvent.Type.Show
            and not event.spontaneous()
        ):
            _belong(cast(QWidget, watched))
        return False


def _belong(window: QWidget) -> None:
    parent = window.parentWidget()
    # Each may be missing, whatever the type hints say: a window not made yet.
    handle = cast("QWindow | None", window.windowHandle())
    if parent is None or handle is None:
        return
    owner = parent.window()
    owner_handle = cast("QWindow | None", owner.windowHandle())
    if owner_handle is not None and cast("QWindow | None", handle.transientParent()) is None:
        handle.setTransientParent(owner_handle)
    if sys.platform == "win32" and kept_up_by_owner(window):
        # Once shown: Qt shows it with the flags it last applied itself.
        QTimer.singleShot(0, window, lambda: keep_up_with_owner(window))


def kept_up_by_owner(window: QWidget) -> bool:
    """Whether a window not above others by itself is there with the window it
    belongs to."""
    parent = window.parentWidget()
    return parent is not None and stays_on_top(parent.window()) and not stays_on_top(window)


def keep_up_with_owner(window: QWidget) -> None:
    """Windows: a window kept up by its owner (see kept_up_by_owner), put in the
    topmost band by its place in the stacking order alone, above its owner. Its
    own flag stays off: taking an owned window out of the band takes its owner
    out too. Putting the owner in again instead left the owner above it."""
    if (
        sys.platform == "win32"
        and _native_windows()
        and window.testAttribute(Qt.WidgetAttribute.WA_WState_Created)
        and kept_up_by_owner(window)
    ):
        from stickle.platform.windows.topmost import put_on_top

        put_on_top(int(window.winId()))
