"""A window the user called up, kept above the others until they move on from it.

Opened by a second start or from the tray, a window may not be handed the
keyboard by the window manager, and pinned notes stay above every ordinary
window: kept above them until the user moves on from it, it is at least seen.
The windows it opens (its dialogs, the system's file chooser) are kept above it
by the system, so it stays above while the keyboard is in any of them. Where
Stickle itself takes the user to another program, it is let go of before that
program comes forward (going_elsewhere).
"""

import time
import weakref
from typing import cast, override

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QWidget

from stickle.app import file_dialogs
from stickle.app.window_flags import (
    below_the_window_in_front,
    keep_stays_on_top,
    keep_up_with_owner,
    kept_up_by_owner,
    set_stays_on_top,
    stays_on_top,
)

# Windows of their own, with no parent, and the window each was opened from.
_openers: weakref.WeakKeyDictionary[QWidget, QWidget] = weakref.WeakKeyDictionary()

# When each window was last called up (time.monotonic).
_called_up: weakref.WeakKeyDictionary[QWidget, float] = weakref.WeakKeyDictionary()

# For this long after a window is called up, the keyboard going elsewhere before
# it has been in the window is not the user moving on: the window manager may
# still be handing it around.
SETTLING_S = 1.0


def opened_from(window: QWidget, opener: QWidget) -> None:
    """A window of its own (no parent, so with its own taskbar button) counted
    as one of opener's: while the keyboard is in it, opener is still in use."""
    _openers[window] = opener


def _opener(window: QWidget) -> QWidget | None:
    return window.parentWidget() or _openers.get(window)


def call_up(window: QWidget) -> None:
    """Above pinned notes until the user moves on from it (with an
    OnTopWhileInUse), unless the window it belongs to is shown above them,
    which keeps it there: called up from the tray or a note."""
    owner = window.parentWidget()
    if owner is None or not (owner.isVisible() and stays_on_top(owner)):
        set_stays_on_top(window, True)
    _called_up[window] = time.monotonic()


class OnTopWhileInUse(QObject):
    """Takes a window out of the top once the user has been in it and moved on
    from it and the windows it opened; it is put there with set_stays_on_top as
    it is called up."""

    # Whether the keyboard has been in it since it was last let go. Before that,
    # the keyboard going elsewhere just after it was called up is not the user
    # moving on from it: the keys at a glance, closing for the settings, had the
    # window manager hand the keyboard back to their note first, which sent the
    # settings below the pinned notes. Later it is: Windows may show a window
    # called up without the keyboard, and it stayed above the program the user
    # went to. On the class too: still read once the garbage collector has
    # cleared this one's attributes.
    _entered = False

    def __init__(self, window: QWidget) -> None:
        super().__init__(window)
        window.installEventFilter(self)
        app = QGuiApplication.instance()
        assert isinstance(app, QGuiApplication)
        # From one of its windows to another app: it is not told itself.
        app.focusWindowChanged.connect(self._let_go_soon)

    @property
    def _window(self) -> QWidget:
        # Its parent, not an attribute: the garbage collector, taking the window
        # and this apart, clears their attributes before Qt's last events for
        # the window come here.
        return cast(QWidget, self.parent())

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        window = self._window
        if watched is window:
            # Hidden for real: Ubuntu also said so as the window came up, still on screen.
            if event.type() == QEvent.Type.Hide and not window.isVisible():
                self._entered = False
                if stays_on_top(window):
                    set_stays_on_top(window, False)
            elif event.type() == QEvent.Type.WindowActivate:
                self._entered = True
            elif event.type() == QEvent.Type.WindowDeactivate and stays_on_top(window):
                self._let_go_soon()
            elif event.type() == QEvent.Type.Show and not event.spontaneous():
                # Once shown, not on activation (that can be reported before the
                # window is in front): Qt may have put back an on-top state since changed.
                QTimer.singleShot(0, self, self._keep)
        return False

    def _keep(self) -> None:
        """Above the others or not, as meant. Windows takes the window this one
        belongs to out of the top along with it (a window shown from Stickle
        Manager sent it below the pinned notes): that one is put back, and its
        windows with it."""
        if kept_up_by_owner(self._window):
            # Not taken out at all, so its owner stays where it is.
            keep_up_with_owner(self._window)
            return
        keep_stays_on_top(self._window)
        owner = self._window.parentWidget()
        if owner is not None and stays_on_top(owner.window()):
            keep_stays_on_top(owner.window())

    def _let_go_soon(self) -> None:
        # Once the keyboard has landed, not on the way: in one of its own
        # windows, it stays.
        if stays_on_top(self._window):
            QTimer.singleShot(0, self, self._let_go_unless_in_use)

    def _let_go_unless_in_use(self) -> None:
        """No longer above the others once the user has moved on from it and
        the windows it opened: those stay above pinned notes only with it."""
        if not stays_on_top(self._window):
            return
        # Where the keyboard is. A file chooser of the system has no Qt window,
        # but it is open for one. A window of its own that waits for an answer
        # does not count once the keyboard is elsewhere: left open while the user
        # signed in in the browser, it kept this window over the sign-in page.
        widget = file_dialogs.asking_for() or QApplication.activeWindow()
        while widget is not None:
            if widget is self._window:
                self._entered = True  # in one of its windows, if not in it
                return
            widget = _opener(widget)
        called_up = _called_up.get(self._window, 0.0)
        if not self._entered and time.monotonic() - called_up < SETTLING_S:
            return
        self.let_go()
        owner = self._window.parentWidget()
        if owner is None or not stays_on_top(owner.window()):
            below_the_window_in_front(self._window)

    def let_go(self) -> None:
        """Out of the top now, as when the user has moved on from it."""
        self._entered = False
        set_stays_on_top(self._window, False)
        self._keep()  # left for the window it belongs to, which is still above


def going_elsewhere() -> None:
    """Stickle is taking the user to another program (a page opened in the
    browser, say): every window called up is let go of now, ahead of it, and
    pinned notes are left as they are. Under X11 a window above the others
    stayed over the program brought forward; let go of only once the keyboard
    had gone there, it was put back over that program, the keyboard with it
    (GNOME)."""
    for widget in QApplication.topLevelWidgets():
        watcher = widget.findChild(
            OnTopWhileInUse, options=Qt.FindChildOption.FindDirectChildrenOnly
        )
        if watcher is not None and stays_on_top(widget):
            watcher.let_go()
