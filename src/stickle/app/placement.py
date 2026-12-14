"""The connected monitors as stickle.core.layout sees them, and noticing when they
change; and where one of Stickle's windows comes up beside another."""

from PySide6.QtCore import QObject, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QScreen
from PySide6.QtWidgets import QWidget

from stickle.core.apart import clear_of
from stickle.core.layout import Monitor, Rect

SETTLE_MS = 500  # monitors come and go in several steps: wait for the last


def rect(value: QRect) -> Rect:
    return Rect(value.x(), value.y(), value.width(), value.height())


def qrect(value: Rect) -> QRect:
    return QRect(value.x, value.y, value.width, value.height)


def _name(screen: QScreen) -> str:
    # Windows gives the model here, Linux the connector (HDMI-1); both help to
    # find the same monitor again. Serial numbers are never used.
    return " ".join(part for part in (screen.name(), screen.model()) if part).strip()


def monitors() -> list[Monitor]:
    primary = QGuiApplication.primaryScreen()
    return [
        Monitor(
            name=_name(screen),
            geometry=rect(screen.geometry()),
            available=rect(screen.availableGeometry()),
            primary=screen == primary,
        )
        for screen in QGuiApplication.screens()
    ]


def can_place_windows() -> bool:
    """Wayland lets no application know or choose where its windows are."""
    return QGuiApplication.platformName() != "wayland"


def place_clear_of(window: QWidget, other: QWidget) -> None:
    """window, about to be shown in front of other, moved where it does not hide
    other whole (stickle.core.apart), inside the work area of other's monitor;
    left alone if it is shown already, other is not, or it would not hide it."""
    if window.isVisible() or not other.isVisible() or other.isMinimized():
        return
    if not can_place_windows():
        return
    inner, outer = other.geometry(), other.frameGeometry()
    if window.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
        front = rect(window.frameGeometry())  # where it was last shown
    else:
        if not window.testAttribute(Qt.WidgetAttribute.WA_Resized):
            window.adjustSize()  # as showing it the first time would
        # No smaller than its layout lets it be, once that takes hold as it is shown.
        size = window.size().expandedTo(window.minimumSizeHint())
        # Its frame is not known before it is shown: other's, the same kind of window.
        left, top = inner.left() - outer.left(), inner.top() - outer.top()
        right, bottom = outer.right() - inner.right(), outer.bottom() - inner.bottom()
        width, height = size.width() + left + right, size.height() + top + bottom
        if window.testAttribute(Qt.WidgetAttribute.WA_Moved):
            front = Rect(window.x(), window.y(), width, height)  # where its frame goes
        else:
            # Shown the first time, Qt centres it on its monitor's work area.
            client = QRect(0, 0, size.width(), size.height())
            client.moveCenter(window.screen().availableGeometry().center())
            front = Rect(client.x() - left, client.y() - top, width, height)
    area = rect(other.screen().availableGeometry())
    placed = clear_of(front, rect(outer), area)
    if placed != front:
        window.move(placed.x, placed.y)  # a window's position is its frame's


class MonitorWatch(QObject):
    """Says once, after things settle, that monitors were connected, removed or changed."""

    changed = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._settle = QTimer(self)
        self._settle.setSingleShot(True)
        self._settle.setInterval(SETTLE_MS)
        self._settle.timeout.connect(self.changed)
        app = QGuiApplication.instance()
        assert isinstance(app, QGuiApplication)
        app.screenAdded.connect(self._screen_added)
        app.screenRemoved.connect(self._settle.start)
        app.primaryScreenChanged.connect(self._settle.start)
        for screen in QGuiApplication.screens():
            self._watch(screen)

    @property
    def changing(self) -> bool:
        """Monitors changed a moment ago and notes are still to be placed again."""
        return self._settle.isActive()

    def _screen_added(self, screen: QScreen) -> None:
        self._watch(screen)
        self._settle.start()

    def _watch(self, screen: QScreen) -> None:
        screen.geometryChanged.connect(self._settle.start)
        screen.availableGeometryChanged.connect(self._settle.start)
