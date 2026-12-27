"""A single sticky note window."""

import logging
import math
import sys
import time
from collections.abc import Callable
from typing import cast, override

from PySide6.QtCore import (
    QChildEvent,
    QCoreApplication,
    QEvent,
    QEventLoop,
    QLocale,
    QMimeData,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QAccessible,
    QAccessibleAnnouncementEvent,
    QAction,
    QActionGroup,
    QCloseEvent,
    QColor,
    QContextMenuEvent,
    QDesktopServices,
    QFocusEvent,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QHelpEvent,
    QIcon,
    QInputMethodEvent,
    QKeyEvent,
    QKeySequence,
    QMouseEvent,
    QMoveEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPalette,
    QPen,
    QPixmap,
    QResizeEvent,
    QScreen,
    QShowEvent,
    QTextCursor,
    QWindow,
)
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QSizeGrip,
    QStackedWidget,
    QTextEdit,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import Shiboken

from stickle.app.conflict_bar import ConflictBar, CopyOf, explained
from stickle.app.labels import CategoryTag, MarksBadge, mark_name
from stickle.app.note_highlight import MarkdownHighlighter
from stickle.app.note_view import NoteView, from_utf16, utf16_length
from stickle.app.palette import color_name, own_color_name, qcolor, swatch_icon
from stickle.app.reminder_bar import ReminderBar
from stickle.app.shortcut_guide import KEYS as GUIDE_KEYS
from stickle.app.titles import secret_name
from stickle.app.window_flags import (
    keep_stays_on_top,
    keep_with_owner,
    set_stays_on_top,
    stays_on_top,
)
from stickle.core.colors import DARK_TEXT, DEFAULT_COLOR, PALETTE, note_colors
from stickle.core.editing import on_close_bracket, on_enter, on_tab
from stickle.core.labels import Category, Mark
from stickle.core.markdown import note_title, task_box
from stickle.core.paste import pasted_text
from stickle.platform.linux.x11 import activate, keep_off_taskbar

log = logging.getLogger(__name__)

CORNER_RADIUS = 6
TITLE_BAR_HEIGHT = 22  # also the height of a folded note
BUTTON_SIZE = 20
ICON_SIZE = 12
STROKE = 1.1  # line width of drawn icons, in logical pixels
# Screen scales drawn for, so icons stay crisp at 125 %, 150 %, 175 % too.
ICON_SCALES = (1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0)
MAX_HEIGHT = 16_777_215  # Qt's QWIDGETSIZE_MAX: no limit
DEFAULT_SIZE = (260, 240)
HELD_LINE_SCALE = 0.85  # the held line's letters, as much of the text's
# How long an input method has to commit a character after the focus left.
DROP_CHECK_MS = 150
# Where an input method may drop the character being composed when the focus
# leaves (ibus on Linux). Elsewhere they commit it, sometimes a moment later: a
# character put in for them there came out twice.
DROPPING_INPUT_METHODS = sys.platform.startswith("linux")
# A composition that ended this shortly before the focus left was dropped by the
# input method, not erased by the user (too quick for Backspace and a click).
JUST_DROPPED_S = 0.3
# Moving and resizing report a stream of positions: the place is kept once they stop.
SETTLE_MS = 500
DRAG_WATCH_MS = 30  # how often the button and Alt are looked at during a drag
AFTER_DROP_MS = 300  # and for how long Alt still counts once the button is up
# Brought forward on X11: raised again this long after, once the keyboard is there.
RAISE_AGAIN_MS = 150
# Moving and resizing with the keyboard: how far each arrow press goes (Shift: 1 pixel).
MOVE, RESIZE = "move", "resize"
KEYBOARD_STEP = 10
FOUND_BORDER = 3  # the border of a note chosen among those found
LOCKED_FACE_MARGIN = 12
ARROWS: dict[int, tuple[int, int]] = {
    Qt.Key.Key_Left.value: (-1, 0),
    Qt.Key.Key_Right.value: (1, 0),
    Qt.Key.Key_Up.value: (0, -1),
    Qt.Key.Key_Down.value: (0, 1),
}
# How see-through a note may be while another window is in use (1.0: not at all).
OPACITIES = (1.0, 0.9, 0.8, 0.7, 0.6)


# Links a note may open: web pages and mail. A note from someone else must
# not be able to open a program or file on this computer.
OPENABLE_SCHEMES = ("http", "https", "mailto")


def _open_url(url: QUrl) -> bool:
    return QDesktopServices.openUrl(url)


open_url: Callable[[QUrl], bool] = _open_url  # replaced in tests


def open_link(href: str) -> bool:
    """Open a link from a note with the system's browser or mail app, if it is one of
    OPENABLE_SCHEMES; False (and nothing opened) otherwise."""
    url = QUrl(href)
    if not url.isValid() or url.scheme().lower() not in OPENABLE_SCHEMES:
        log.info("a link of another kind was not opened")
        return False
    return open_url(url)


def _main_button_down() -> bool:
    """Whether the mouse button a drag is made with is still held. Asked of the
    system: Qt's own idea of it is stale while the window system moves a window."""
    if sys.platform == "win32":
        from stickle.platform.windows.pointer import main_button_down

        return main_button_down()
    if QGuiApplication.platformName() == "xcb":
        from stickle.platform.linux.x11 import main_button_down

        held = main_button_down()
        if held is not None:
            return held
    return bool(QGuiApplication.mouseButtons() & Qt.MouseButton.LeftButton)


def _alt_held() -> bool:
    return bool(QGuiApplication.queryKeyboardModifiers() & Qt.KeyboardModifier.AltModifier)


def drawn_icon(
    draw: Callable[[QPainter, float], None], color: QColor, quiet: QColor | None = None
) -> QIcon:
    """An icon drawn in color, at every usual screen scale.

    With quiet, the icon is drawn in that colour at rest and in color when
    the pointer is on it. Drawn rather than symbol characters: finding a
    font with such a glyph made showing the first note a third of a second
    slower. Drawn per scale rather than scaled, so lines stay sharp. Drawn
    once for each drawing and colours, and shared: every note drawing its own
    (fourteen pixmaps an icon) cost 0.4 MB a note.
    """
    key = (draw, color.rgba(), (quiet or color).rgba())
    icon = _drawn_icons.get(key)
    if icon is None:
        icon = _draw_icon(draw, color, quiet)
        _drawn_icons[key] = icon
    return icon


_drawn_icons: dict[tuple[Callable[[QPainter, float], None], int, int], QIcon] = {}


def _draw_icon(
    draw: Callable[[QPainter, float], None], color: QColor, quiet: QColor | None
) -> QIcon:
    icon = QIcon()
    modes = [(QIcon.Mode.Normal, quiet or color), (QIcon.Mode.Active, color)]
    for mode, ink in modes:
        for scale in ICON_SCALES:
            pixels = round(ICON_SIZE * scale)
            pixmap = QPixmap(pixels, pixels)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            pen = QPen(ink, STROKE * scale)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            draw(painter, pixels)
            painter.end()
            pixmap.setDevicePixelRatio(scale)
            icon.addPixmap(pixmap, mode)
    return icon


def _cross(painter: QPainter, size: float) -> None:
    inset = size * 0.2
    painter.drawLine(QPointF(inset, inset), QPointF(size - inset, size - inset))
    painter.drawLine(QPointF(size - inset, inset), QPointF(inset, size - inset))


def _dots(painter: QPainter, size: float) -> None:
    """Three dots in a row: the menu."""
    painter.setBrush(painter.pen().color())
    radius = size * 0.085
    for x in (0.18, 0.5, 0.82):
        painter.drawEllipse(QPointF(size * x, size * 0.5), radius, radius)


def _bin(painter: QPainter, size: float) -> None:
    painter.drawLine(QPointF(size * 0.1, size * 0.22), QPointF(size * 0.9, size * 0.22))
    painter.drawLine(QPointF(size * 0.38, size * 0.08), QPointF(size * 0.62, size * 0.08))
    painter.drawRoundedRect(QRectF(size * 0.2, size * 0.22, size * 0.6, size * 0.7), 1, 1)


def _warning(painter: QPainter, size: float) -> None:
    painter.drawEllipse(QRectF(size * 0.08, size * 0.08, size * 0.84, size * 0.84))
    painter.drawLine(QPointF(size * 0.5, size * 0.28), QPointF(size * 0.5, size * 0.55))
    painter.drawPoint(QPointF(size * 0.5, size * 0.72))


PIN_SCALE = 0.8  # of the whole box: drawn full size, it stood out beside the others


def _pin(painter: QPainter, size: float, pinned: bool) -> None:
    """A push pin: a cap, a narrow waist, a wide collar and the point. Pushed
    in (upright, filled) while the note stays on top; lying on its side and
    hollow when not, so the state shows in its shape, not only its colour."""

    def at(x: float, y: float) -> QPointF:
        return QPointF(size * (0.5 + (x - 0.5) * PIN_SCALE), size * (0.5 + (y - 0.5) * PIN_SCALE))

    if not pinned:
        painter.translate(size / 2, size / 2)
        painter.rotate(45)
        painter.translate(-size / 2, -size / 2)
    body = QPainterPath(at(0.31, 0.06))
    body.lineTo(at(0.69, 0.06))
    body.lineTo(at(0.69, 0.17))
    body.quadTo(at(0.6, 0.2), at(0.6, 0.3))
    body.lineTo(at(0.6, 0.38))
    body.quadTo(at(0.6, 0.48), at(0.79, 0.5))
    body.lineTo(at(0.79, 0.6))
    body.lineTo(at(0.21, 0.6))
    body.lineTo(at(0.21, 0.5))
    body.quadTo(at(0.4, 0.48), at(0.4, 0.38))
    body.lineTo(at(0.4, 0.3))
    body.quadTo(at(0.4, 0.2), at(0.31, 0.17))
    body.closeSubpath()
    if pinned:
        painter.setBrush(painter.pen().color())
    painter.drawPath(body)
    painter.drawLine(at(0.5, 0.6), at(0.5, 0.94))


def _lock(painter: QPainter, size: float) -> None:
    """A padlock: a shackle over a filled body."""
    painter.drawArc(QRectF(size * 0.3, size * 0.1, size * 0.4, size * 0.5), 0, 180 * 16)
    painter.drawLine(QPointF(size * 0.3, size * 0.35), QPointF(size * 0.3, size * 0.48))
    painter.drawLine(QPointF(size * 0.7, size * 0.35), QPointF(size * 0.7, size * 0.48))
    painter.setBrush(painter.pen().color())
    painter.drawRoundedRect(
        QRectF(size * 0.18, size * 0.48, size * 0.64, size * 0.44), size * 0.06, size * 0.06
    )


def make_lock_icon(color: QColor, quiet: QColor | None = None) -> QIcon:
    return drawn_icon(_lock, color, quiet)


def _pin_in(painter: QPainter, size: float) -> None:
    _pin(painter, size, True)


def _pin_out(painter: QPainter, size: float) -> None:
    _pin(painter, size, False)


def make_pin_icon(color: QColor, pinned: bool, quiet: QColor | None = None) -> QIcon:
    # Named drawings, not a lambda for each call: the icons are shared by drawing.
    return drawn_icon(_pin_in if pinned else _pin_out, color, quiet)


def make_close_icon(color: QColor, quiet: QColor | None = None) -> QIcon:
    return drawn_icon(_cross, color, quiet)


def make_menu_icon(color: QColor, quiet: QColor | None = None) -> QIcon:
    return drawn_icon(_dots, color, quiet)


def make_delete_icon(color: QColor) -> QIcon:
    return drawn_icon(_bin, color)


def make_unsaved_icon(color: QColor) -> QIcon:
    return drawn_icon(_warning, color)


def set_foreground(widget: QWidget, color: QColor) -> None:
    """Text in color whatever the system's theme (a dark one would paint light text
    on a light note). A palette, not a style sheet: a style sheet costs every
    widget under it rules of its own, 0.4 MB a note."""
    palette = widget.palette()
    palette.setColor(widget.foregroundRole(), color)
    if isinstance(widget, (QPlainTextEdit, QTextEdit)):
        palette.setColor(QPalette.ColorRole.Text, color)
        palette.setColor(QPalette.ColorRole.Base, QColor(Qt.GlobalColor.transparent))
    widget.setPalette(palette)


class FlatButton(QToolButton):
    """A title bar button: its icon on a faint rounded shade where the pointer is,
    a deeper one while pressed, a ring while it has the keyboard; nothing else."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.shade = qcolor(DARK_TEXT)

    @override
    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pointed = self.underMouse() and self.isEnabled()
        alpha = 0.22 if self.isDown() else 0.12 if pointed else 0.0
        if alpha:
            fill = QColor(self.shade)
            fill.setAlphaF(alpha)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawRoundedRect(QRectF(self.rect()), 4, 4)
        if self.hasFocus():
            ring = QColor(self.shade)
            ring.setAlphaF(0.8)
            painter.setPen(QPen(ring, 1.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75), 4, 4)
        mode = QIcon.Mode.Active if pointed or self.hasFocus() else QIcon.Mode.Normal
        state = QIcon.State.On if self.isChecked() else QIcon.State.Off
        icon_rect = QRect(QPoint(0, 0), self.iconSize())
        icon_rect.moveCenter(self.rect().center())
        self.icon().paint(painter, icon_rect, Qt.AlignmentFlag.AlignCenter, mode, state)


# Keys that change the text without typing a character of their own.
CHANGING_KEYS = (Qt.Key.Key_Backspace, Qt.Key.Key_Delete, Qt.Key.Key_Return, Qt.Key.Key_Enter)
CHANGING_SEQUENCES = (
    QKeySequence.StandardKey.Cut,
    QKeySequence.StandardKey.Paste,
    QKeySequence.StandardKey.Undo,
    QKeySequence.StandardKey.Redo,
    QKeySequence.StandardKey.DeleteStartOfWord,
    QKeySequence.StandardKey.DeleteEndOfWord,
    QKeySequence.StandardKey.DeleteEndOfLine,
    QKeySequence.StandardKey.DeleteCompleteLine,
)


def _types(event: QEvent) -> bool:
    """Whether the event, to the editor, is about to change its text: a key that
    types, deletes or pastes, or a character being composed or committed. Keys
    that move the cursor or select do not."""
    if isinstance(event, QInputMethodEvent):
        return bool(event.preeditString() or event.commitString())
    if not isinstance(event, QKeyEvent) or event.type() != QEvent.Type.KeyPress:
        return False
    if event.key() in CHANGING_KEYS or any(event.matches(each) for each in CHANGING_SEQUENCES):
        return True
    held = event.modifiers()
    command = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier
    if held & command and not held & Qt.KeyboardModifier.AltModifier:
        return False  # a shortcut (Ctrl+Alt, AltGr on Windows, types characters)
    typed = event.text()
    return bool(typed) and (typed.isprintable() or typed == "\t")


class NoteEditor(QPlainTextEdit):
    """The note's text as written. Formatted text pasted in (from a web page or a
    word processor) arrives as Markdown, so it keeps the formatting a note can show."""

    pasting = Signal()  # just before what is pasted or dropped goes in

    @override
    def insertFromMimeData(self, source: QMimeData) -> None:
        text = pasted_text(
            source.html() if source.hasHtml() else None, source.text() if source.hasText() else ""
        )
        if text:
            self.pasting.emit()
            self.textCursor().insertText(text)
            self.ensureCursorVisible()


class LockedFace(QLabel):
    """What a locked secret note shows: nothing of its text, only how to open it.

    In a note too small for all of that (the user's size, letters taller on some
    systems), what it is only, with all of it in a tooltip; cut short with "…"
    where even that does not fit. Screen readers are told all of it."""

    open_requested = Signal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setWordWrap(True)
        self.setMargin(LOCKED_FACE_MARGIN)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._hint = ""
        self._short = ""
        # The same text set out the same way, never shown: how much room a text takes.
        self._measure = QLabel(self)
        self._measure.setWordWrap(True)
        self._measure.setMargin(LOCKED_FACE_MARGIN)
        self._measure.setAlignment(self.alignment())
        # A label that may take the keyboard, as the face does, sets its text out
        # as rich text does (a little taller): measured so too. Never by Tab.
        self._measure.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self._measure.hide()

    def set_hint(self, hint: str, short: str) -> None:
        """All it says, and what it says where all of it does not fit."""
        self._hint, self._short = hint, short
        self.setAccessibleDescription(hint)
        self._fit()

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit()

    @override
    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._fit()

    @override
    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange:
            self._fit()

    def _fit(self) -> None:
        # Not shown (the note's text shows instead): no room to fit to yet.
        shown = self._hint
        if self.isVisible() and not self._fits(shown):
            shown = self._short
            if not self._fits(shown):
                room = self.contentsRect().width() - 2 * self.margin()
                shown = self.fontMetrics().elidedText(
                    self._short, Qt.TextElideMode.ElideRight, max(room, 0)
                )
        if shown != self.text():
            self.setText(shown)
        self.setToolTip("" if shown == self._hint else self._hint)

    def _fits(self, text: str) -> bool:
        self._measure.setText(text)
        width = self.width()
        wanted = self._measure.minimumSizeHint().width()
        return wanted <= width and self._measure.heightForWidth(width) <= self.height()

    @override
    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.open_requested.emit()
            return
        super().mouseDoubleClickEvent(event)

    @override
    def keyPressEvent(self, event: QKeyEvent) -> None:
        modifiers = event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
        if (
            event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
            and modifiers == Qt.KeyboardModifier.NoModifier
        ):
            self.open_requested.emit()
            return
        super().keyPressEvent(event)


def _smaller(font: QFont) -> bool:
    """The font made a little smaller; False if it is as small as it goes."""
    if font.pointSizeF() > 6:
        font.setPointSizeF(font.pointSizeF() * 0.95)
    elif font.pixelSize() > 8:
        font.setPixelSize(font.pixelSize() - 1)
    else:
        return False
    return True


class TitleBar(QWidget):
    """Drag handle with the menu and hide buttons. Right-clicking it opens the menu,
    double-clicking it folds or unfolds the note, and a folded note shows its title."""

    menu_requested = Signal(QPoint)  # where, on the screen
    double_clicked = Signal()
    drag_started = Signal(bool)  # True: with Shift, the notes beside it along
    dragged_by = Signal(QPoint)  # moved by Stickle itself, this far from where it started
    tag_clicked = Signal()  # its state icon, clicked (not pressed to move the note)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setFixedHeight(TITLE_BAR_HEIGHT)
        self._drag_offset: QPoint | None = None
        self._drag_from = QPoint()  # where the window was as Stickle began moving it
        self._press: QPoint | None = None  # a press that may yet become a drag

        self.title = QLabel(self)
        self.title.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.title.setMinimumWidth(0)
        self.title.hide()
        self._full_title = ""

        # Always on top: a pin that shows at a glance whether the note stays on top.
        self.pin_button = self._button()
        self.pin_button.setCheckable(True)
        self.pin_button.setChecked(True)
        self._icon_color = qcolor(DARK_TEXT)
        self._quiet_color = qcolor(DARK_TEXT)
        self.pin_button.toggled.connect(self._show_pin)
        self.menu_button = self._button()
        self.menu_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.close_button = self._button()
        # Shown only while the note could not be saved; clicking tries again at once.
        self.unsaved_button = self._button()
        self.unsaved_button.hide()
        # Shown while the note is locked; clicking opens the menu, where it is unlocked.
        self.lock_button = self._button()
        self.lock_button.hide()
        self.lock_button.clicked.connect(
            lambda: self.menu_requested.emit(
                self.lock_button.mapToGlobal(QPoint(0, self.lock_button.height()))
            )
        )
        self.movable = True  # False while the note is locked
        # What the note is about and whether it stays on top, shown only (changed
        # from the menu and the pin); how it is to be dealt with, where clicking
        # opens the menu.
        self.category_tag = CategoryTag(self)
        self.marks_badge = MarksBadge(self)
        self.marks_badge.clicked.connect(
            lambda: self.menu_requested.emit(
                self.marks_badge.mapToGlobal(QPoint(0, self.marks_badge.height()))
            )
        )
        self.set_icon_color(qcolor(DARK_TEXT))

        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 1, 1, 1)
        layout.setSpacing(1)
        layout.addWidget(self.unsaved_button)
        layout.addWidget(self.lock_button)
        layout.addWidget(self.category_tag)
        layout.addWidget(self.title, 1)
        layout.addStretch()
        layout.addWidget(self.marks_badge)
        # Kept away from the hide button, so it is not hit by mistake.
        layout.addWidget(self.pin_button)
        layout.addWidget(self.menu_button)
        layout.addWidget(self.close_button)
        self._fit_title()

    def _fit_title(self) -> None:
        """Its letters no taller than the bar has room for: a little smaller
        where they are (lines spaced more, as some systems' Korean letters are),
        the note's size the same everywhere."""
        room = TITLE_BAR_HEIGHT
        layout = self.layout()
        if layout is not None:
            margins = layout.contentsMargins()
            room -= margins.top() + margins.bottom()
        font = QFont(self.font())
        while self._title_height(font) > room and _smaller(font):
            pass
        self.title.setFont(font)
        self._elide()

    def _title_height(self, font: QFont) -> int:
        """How tall the title takes in that font, as its label measures it:
        letters the font has not come from another one, which may space its
        lines more (Korean on Ubuntu and Fedora), so the font's own lines are
        not enough to go by."""
        metrics = QFontMetrics(font)
        shown = metrics.elidedText(
            self._full_title, Qt.TextElideMode.ElideRight, self.title.width()
        )
        if not shown:
            return metrics.height()
        flags = self.title.alignment() & ~(
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignHCenter
        )
        taken = metrics.boundingRect(0, 0, 0, 2000, int(flags.value), shown).height()
        return max(metrics.height(), taken)

    @override
    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange:
            self._fit_title()

    def _button(self) -> FlatButton:
        button = FlatButton(self)
        button.setAutoRaise(True)  # repainted as the pointer comes and goes
        button.setFixedSize(BUTTON_SIZE, BUTTON_SIZE)
        button.setIconSize(QSize(ICON_SIZE, ICON_SIZE))
        return button

    def set_icon_color(self, color: QColor, quiet: QColor | None = None) -> None:
        """Icons in color when pointed at, and quiet (quieter) otherwise; the title
        and the buttons' shade in color."""
        self._icon_color = color
        self._quiet_color = quiet or color
        set_foreground(self.title, color)
        for button in self.findChildren(FlatButton):
            button.shade = color
        self.menu_button.setIcon(make_menu_icon(color, self._quiet_color))
        self.close_button.setIcon(make_close_icon(color, self._quiet_color))
        # A warning should not be quiet.
        self.unsaved_button.setIcon(make_unsaved_icon(color))
        self.lock_button.setIcon(make_lock_icon(color, self._quiet_color))
        self._show_pin(self.pin_button.isChecked())
        self.category_tag.set_color(color)
        self.marks_badge.set_color(color)

    def _show_pin(self, pinned: bool) -> None:
        self.pin_button.setIcon(make_pin_icon(self._icon_color, pinned, self._quiet_color))
        self.category_tag.set_on_top(pinned)

    def set_title(self, title: str) -> None:
        """Shown while the note is folded, shortened to the width it has."""
        self._full_title = title
        self._fit_title()

    def _elide(self) -> None:
        metrics = self.title.fontMetrics()
        self.title.setText(
            metrics.elidedText(self._full_title, Qt.TextElideMode.ElideRight, self.title.width())
        )

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit_title()  # more of the title shown, or less

    @override
    def event(self, event: QEvent) -> bool:
        # The category icon lets the mouse through, so that a press on it moves
        # the note; resting on it is then this bar's, which shows the icon's tooltip.
        if event.type() == QEvent.Type.ToolTip and isinstance(event, QHelpEvent):
            tag = self.category_tag
            if tag.isVisible() and tag.geometry().contains(event.pos()):
                QToolTip.showText(event.globalPos(), tag.toolTip(), tag, tag.rect())
                return True
        return super().event(event)

    @override
    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        self.menu_requested.emit(event.globalPos())
        event.accept()

    @override
    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        # The window starts moving only once the mouse moves: a click or a
        # double-click (to fold the note) must reach the note first.
        self._press = event.globalPosition().toPoint()
        event.accept()

    @override
    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        point = event.globalPosition().toPoint()
        if not self.movable:
            self._press = None  # locked: stays where it is
        if self._press is not None and self._drag_offset is None:
            if (point - self._press).manhattanLength() < QApplication.startDragDistance():
                return
            start = self._press
            self._press = None
            # Shift: the notes beside it come along, so Stickle moves them all
            # itself (not possible under Wayland, where only the system moves windows).
            group = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier) and (
                QGuiApplication.platformName() != "wayland"
            )
            self.drag_started.emit(group)
            # Otherwise the window system moves it: the only way that also works on Wayland.
            if group or not self.window().windowHandle().startSystemMove():
                self._drag_from = self.window().pos()
                self._drag_offset = start - self._drag_from
        if self._drag_offset is None:
            super().mouseMoveEvent(event)
            return
        # From where it started rather than from pos(): under X11 pos() changes
        # only once the window system has moved the window.
        target = point - self._drag_offset
        self.window().move(target)
        self.dragged_by.emit(target - self._drag_from)
        event.accept()

    @override
    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        pressed = self._press is not None  # and not moved: a click
        self._press = None
        self._drag_offset = None
        tag = self.category_tag
        if (
            pressed
            and event.button() == Qt.MouseButton.LeftButton
            and tag.isVisible()
            and tag.geometry().contains(event.position().toPoint())
        ):
            self.tag_clicked.emit()
        super().mouseReleaseEvent(event)

    @override
    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._press = None
            self.double_clicked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class _MenuItem[T]:
    """Part of a note's menu, made with the rest the first time any of it is asked
    for (NoteWindow.make_menu) and kept as the attribute's name with an underscore."""

    def __set_name__(self, owner: type, name: str) -> None:
        self._kept = f"_{name}"

    def __get__(self, window: NoteWindow, owner: type | None = None) -> T:
        window.make_menu()
        return cast(T, getattr(window, self._kept))

    def __set__(self, window: NoteWindow, value: T) -> None:
        raise AttributeError(f"{self._kept[1:]} is made by make_menu")


class NoteWindow(QWidget):
    """Frameless, always-on-top note with rounded corners that stays off the taskbar.

    Its colours all follow from one palette key (see stickle.core.colors); the
    background is opaque so the text always contrasts as intended.

    The window only asks: hiding and deleting are decided (and stored) by its
    owner, which then closes it with release(). Any other close, such as Alt+F4,
    asks to hide too, so a note never leaves the screen without being stored.

    A secret note shows its title, and while locked nothing of its text: the
    window holds none of it then, not even for undo. Opening and locking it are
    its owner's (see show_secret_open and show_secret_locked).
    """

    closed = Signal()
    new_note_requested = Signal()
    hide_requested = Signal()
    delete_requested = Signal()
    editing_finished = Signal()  # the text lost focus: a moment to save
    # The text or the note was left (not for its own menu): an edit of it ends.
    left = Signal()
    text_changed = Signal()
    retry_requested = Signal()
    color_requested = Signal(str)  # a palette key
    collapse_requested = Signal(bool)  # True: fold to the title bar, False: unfold
    on_top_requested = Signal(bool)  # True: stay above other windows
    opacity_requested = Signal(float)  # one of OPACITIES
    lock_requested = Signal(bool)  # True: keep it where it is, as it is
    category_requested = Signal(object)  # a category id, or None for none
    new_category_requested = Signal()
    mark_requested = Signal(str, bool)  # a mark id; True: put it on
    guide_requested = Signal()  # the keys at a glance
    add_color_requested = Signal()  # a colour of the user's own, chosen and added
    color_step_requested = Signal(int)  # 1: the next colour, -1: the one before
    secret_requested = Signal()  # to be made a secret note
    open_secret_requested = Signal()  # locked: to be opened with the password
    lock_secret_requested = Signal()  # open: to be locked now
    secret_title_requested = Signal()  # its title, to be changed
    ordinary_requested = Signal()  # a secret note, to be an ordinary one again
    reminder_requested = Signal()  # its reminder, to be set, changed or turned off
    text_reminder_requested = Signal()  # one to be written in the line being edited
    versions_requested = Signal()  # its earlier versions, to read, go back to or delete
    reminder_dealt_with = Signal()  # it rang and was seen
    reminder_snoozed = Signal(int)  # to ring again: in minutes, or TOMORROW_MORNING
    drag_started = Signal(bool)  # by its title bar; True: with Shift, the notes beside it along
    dragged_by = Signal(QPoint)  # moved by Stickle itself (with Shift), this far from the start
    switch_requested = Signal(int)  # 1: to the next note on screen, -1: the one before
    geometry_settled = Signal()  # moved or resized, and then left alone for a moment
    # A conflict copy's: its original to be shown, its text put there, or both kept.
    original_requested = Signal()
    use_copy_requested = Signal()
    keep_both_requested = Signal()
    copy_requested = Signal()  # an original's: (the next of) its conflict copies, shown
    # Its text shown to edit or formatted, or the keyboard came or went: an edit
    # of it may have begun or ended (its owner looks).
    edit_state_changed = Signal()
    # Something is about to be typed in its text shown to edit (a key that types
    # or deletes, a paste or a drop, a character composed), before it goes in:
    # once each time it is shown to edit. Its owner begins the edit then.
    about_to_type = Signal()

    # Its menu, the items made the first time it opens or any of them is asked for.
    menu = _MenuItem[QMenu]()
    color_menu = _MenuItem[QMenu]()
    category_menu = _MenuItem[QMenu]()
    marks_menu = _MenuItem[QMenu]()
    opacity_menu = _MenuItem[QMenu]()
    color_actions = _MenuItem[dict[str, QAction]]()
    own_color_actions = _MenuItem[dict[str, QAction]]()
    opacity_actions = _MenuItem[dict[float, QAction]]()
    add_color_action = _MenuItem[QAction]()
    collapse_action = _MenuItem[QAction]()
    on_top_action = _MenuItem[QAction]()
    lock_action = _MenuItem[QAction]()
    move_action = _MenuItem[QAction]()
    resize_action = _MenuItem[QAction]()
    secret_action = _MenuItem[QAction]()
    open_secret_action = _MenuItem[QAction]()
    lock_secret_action = _MenuItem[QAction]()
    secret_title_action = _MenuItem[QAction]()
    ordinary_action = _MenuItem[QAction]()
    delete_action = _MenuItem[QAction]()
    show_copy_action = _MenuItem[QAction]()
    show_original_action = _MenuItem[QAction]()
    use_copy_action = _MenuItem[QAction]()
    keep_both_action = _MenuItem[QAction]()

    def __init__(
        self,
        note_id: str | None = None,
        text: str = "",
        color: str = DEFAULT_COLOR,
        always_on_top: bool = True,
        opacity: float = 1.0,
        locked: bool = False,
        secret_title: str | None = None,  # a secret note's: it opens locked
        can_be_secret: bool = False,  # offered where secret notes can be kept
    ) -> None:
        # A tool window stays out of the taskbar and window switcher. Under X11 an
        # ordinary window is asked to do the same instead (see showEvent): window
        # managers lift all of an app's tool windows to the layer of the highest,
        # so a note kept on top would keep every note on top.
        self._x11 = QGuiApplication.platformName() == "xcb"
        kind = Qt.WindowType.Window if self._x11 else Qt.WindowType.Tool
        super().__init__(
            None, kind | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
        )
        # Only so the rounded corners are see-through; the note itself is opaque.
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        # macOS hides tool windows while the app is inactive unless told otherwise.
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)
        # A note is mostly pointed at while another program is in use: its title
        # bar's tooltips show then too, once the pointer rests on a button.
        self.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips)
        self.resize(*DEFAULT_SIZE)

        self.note_id = note_id  # None until the note is first stored
        self._released = False
        # An input method is composing a character (Hangul syllables, for example).
        # The editor's text holds only what is committed, so saving never catches
        # half a character.
        self.composing = False
        self._preedit = ""
        self._commit_seen = False
        self._commits = 0  # committed texts seen, to tell a drop from a commit
        # A composition that just ended with nothing committed: (character, when,
        # commits then). ibus drops it just before the focus leaves for another app.
        self._ended_unfinished: tuple[str, float, int] | None = None
        # Still being edited while the shortcuts it asked for are shown over it.
        self._keep_editing = False
        self._typed = False  # in it since its text was last shown to edit (see typed_in)
        self.found = False  # chosen among the notes found on the desktop
        self.secret_title: str | None = None  # a secret note's ("" for none typed)
        self.secret_locked = False
        self.can_be_secret = can_be_secret

        # Where the app last put the note; anything else is the user's doing.
        self._placed: QRect | None = None
        self._scale_watched: QWindow | None = None
        self._screen_watched: QScreen | None = None
        self.collapsed = False
        self._expanded_height = 0  # the height to unfold to, while folded
        self._settle = QTimer(self)
        self._settle.setSingleShot(True)
        self._settle.setInterval(SETTLE_MS)
        self._settle.timeout.connect(self._settled)

        self.color = color
        self.colors = note_colors(color)

        self.title_bar = TitleBar(self)
        self.title_bar.close_button.clicked.connect(self.hide_requested)
        self.title_bar.menu_requested.connect(self.open_menu_at)
        # Dragged by its title bar: its owner may line it up where it is dropped.
        self.dragging = False
        self.resizing = False  # by its corner, the same way
        self.alt_at_drop = False  # Alt held as it was let go: left where it is
        self._after_drop = 0  # looks for Alt since the button went up
        self._drag_watch = QTimer(self)
        self._drag_watch.setInterval(DRAG_WATCH_MS)
        self._drag_watch.timeout.connect(self._watch_drag)
        self.title_bar.drag_started.connect(self._drag_started)
        self.title_bar.dragged_by.connect(self.dragged_by)
        self.title_bar.double_clicked.connect(
            lambda: self.collapse_requested.emit(not self.collapsed)
        )
        # Its menu: the box now, for its button, and its items the first time it
        # opens or one is asked for (make_menu): fifty items kept by every note
        # cost each 0.17 MB, and most notes' menus are never opened. The items
        # with keys of their own are made now: the keys work without the menu.
        self._menu = QMenu(self)
        self._menu_made = False
        self._menu.aboutToShow.connect(self.make_menu)  # first: the others need the items
        # The user's own colours, filled each time the colour menu opens.
        self.own_colors: Callable[[], list[str]] = lambda: []
        self._own_color_actions: dict[str, QAction] = {}
        # Filled each time the menu opens, from what exists then (see label_choices).
        self.category: Category | None = None
        self.marks: list[Mark] = []
        self.label_choices: Callable[[], tuple[list[Category], list[Mark]]] = lambda: ([], [])
        self._menu.aboutToShow.connect(self._fill_label_menus)
        # See-through only while another window is in use: read and written, the
        # note is opaque, so its text keeps its contrast.
        self.opacity = 1.0
        # Kept where it is, as it is: no moving, resizing or editing (hiding and
        # deleting still work: the trash keeps a deleted note).
        self.locked = False
        self.next_color_action = QAction(self)
        self.previous_color_action = QAction(self)
        # One key each: where Shift+] types }, Qt tries Ctrl+} too by itself, and a
        # second key for the same press made it ambiguous, so that nothing ran.
        for action, keys, step in (
            (self.next_color_action, "Ctrl+Shift+]", 1),
            (self.previous_color_action, "Ctrl+Shift+[", -1),
        ):
            action.setShortcut(QKeySequence(keys))
            action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
            action.triggered.connect(
                lambda _=False, step=step: self.color_step_requested.emit(step)
            )
            self.addAction(action)
        self.title_bar.pin_button.clicked.connect(self.on_top_requested)
        # Its own reminder: when it rings, and how often (stickle.app.reminders).
        self.reminder_action = QAction(self)
        self.reminder_action.setShortcut(QKeySequence("Ctrl+R"))
        self.reminder_action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        self.reminder_action.triggered.connect(self.reminder_requested)
        self.addAction(self.reminder_action)
        # One written in the text, at the end of the line being edited: in the
        # menu only while editing (not greyed out: the arrow keys would stop on
        # it with some styles and not others); the key does nothing otherwise.
        self.text_reminder_action = QAction(self)
        self.text_reminder_action.setShortcut(QKeySequence("Ctrl+Shift+R"))
        self.text_reminder_action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        self.text_reminder_action.triggered.connect(self.text_reminder_requested)
        self.addAction(self.text_reminder_action)
        self._menu.aboutToShow.connect(
            lambda: self.text_reminder_action.setVisible(self.editing and not self.locked)
        )
        # Back for the key once the menu is gone.
        self._menu.aboutToHide.connect(lambda: self.text_reminder_action.setVisible(True))
        # Its earlier versions (stickle.app.versions_window): in the menu while it
        # has some, as its owner tells.
        self.has_earlier: Callable[[], bool] = lambda: False
        self.versions_action = QAction(self)
        self.versions_action.triggered.connect(self.versions_requested)
        self._menu.aboutToShow.connect(lambda: self.versions_action.setVisible(self.has_earlier()))
        self._keyboard: str | None = None  # MOVE or RESIZE while the arrow keys do that
        self._keyboard_from = QRect()
        # The keys at a glance (F1, Ctrl+/), shown by the app (stickle.app.shortcut_guide).
        self.guide_action = QAction(self)
        self.guide_action.setShortcuts([QKeySequence(keys) for keys in GUIDE_KEYS])
        self.guide_action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        self.guide_action.triggered.connect(self._ask_for_guide)
        self.addAction(self.guide_action)
        self.title_bar.menu_button.setMenu(self._menu)

        self.editor = NoteEditor(self)
        self.editor.pasting.connect(self._about_to_type)
        self._ordinary_hints = self.editor.inputMethodHints()
        self.editor.setFrameShape(QPlainTextEdit.Shape.NoFrame)
        self.editor.setPlainText(text)
        self.highlighter = MarkdownHighlighter(self.editor.document(), self.colors)
        self.editor.installEventFilter(self)
        # The editor also reports a change when only the colouring changed.
        self._last_text = self.text
        self.editor.textChanged.connect(self._text_changed)
        self.title_bar.unsaved_button.clicked.connect(self.retry_requested)
        # The formatted note, drawn from the editor's text; a click edits it.
        self.view = NoteView(self)
        self.view.edit_requested.connect(self._edit_asked)
        self.view.checkbox_clicked.connect(self._checkbox_clicked)
        self.view.link_clicked.connect(open_link)  # locked or not: the text stays as it is
        self.locked_face = LockedFace(self)
        self.locked_face.open_requested.connect(self.open_secret_requested)
        self.stack = QStackedWidget(self)
        self.stack.addWidget(self.view)
        self.stack.addWidget(self.editor)
        self.stack.addWidget(self.locked_face)
        self.stack.setCurrentWidget(self.editor)
        self.stack.currentChanged.connect(self._shown_changed)

        grip_row = QHBoxLayout()
        grip_row.setContentsMargins(0, 0, 0, 0)
        grip_row.addStretch()
        self.size_grip = QSizeGrip(self)
        self.size_grip.installEventFilter(self)  # resized by it: lined up when let go
        grip_row.addWidget(self.size_grip)

        # While its reminder rings, under the title bar: made the first time it does
        # (see reminder_bar), as most notes never ring.
        self._reminder_bar: ReminderBar | None = None
        # Its size as it began to ring, taken back once it stops if the strip made
        # it taller (a short note has less room than the strip takes); None once
        # the user resizes it meanwhile.
        self._size_before_ringing: QSize | None = None
        # A conflict copy's band, made for one (see set_copy); an original's copies.
        self._conflict_bar: ConflictBar | None = None
        self.copy: CopyOf | None = None
        self.copies = 0
        self.title_bar.tag_clicked.connect(self._tag_clicked)
        self.view.installEventFilter(self)  # Tab past its last stop: to the copy's band
        # Under the text while what came from elsewhere waits for its edit to end
        # (see set_held): made the first time.
        self._held_line: QLabel | None = None

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self._layout.addWidget(self.title_bar)
        self._layout.addWidget(self.stack)
        self._layout.addLayout(grip_row)

        self.new_note_action = self._add_action(QKeySequence.StandardKey.New)
        self.new_note_action.triggered.connect(self.new_note_requested)
        self.close_action = self._add_action(QKeySequence.StandardKey.Close)
        self.close_action.triggered.connect(self.hide_requested)
        # Tab types a tab in the text, so the menu has a key of its own.
        self.menu_action = QAction(self)
        self.menu_action.setShortcut(QKeySequence(Qt.Key.Key_F10))
        self.menu_action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        self.menu_action.triggered.connect(self.open_menu)
        self.addAction(self.menu_action)
        # To the next note on screen, or the one before: notes are not in Alt+Tab.
        for keys, step in ((Qt.Key.Key_Tab, 1), (Qt.Key.Key_Backtab, -1)):
            action = QAction(self)
            action.setShortcut(QKeySequence(Qt.KeyboardModifier.ControlModifier | keys))
            action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
            action.triggered.connect(lambda _=False, step=step: self.switch_requested.emit(step))
            self.addAction(action)

        self.set_color(color)
        self.set_always_on_top(always_on_top)
        self.set_opacity(opacity)
        self.retranslate()
        if text.strip():
            self.show_formatted()
        else:
            self.edit()
        self.set_locked(locked)
        if secret_title is not None:
            self.show_secret_locked(secret_title)
        else:
            self._show_secret_state()

    def retranslate(self) -> None:
        """Apply every visible text; runs again when the UI language changes."""
        self.setWindowTitle(self.tr("Note"))
        self.setAccessibleName(self.tr("Note"))
        self.editor.setAccessibleName(self.tr("Note text"))
        self.view.setAccessibleName(self.tr("Note text"))
        self.view.setAccessibleDescription(
            self.tr(
                "Tab moves between checkboxes, links and code blocks; Space or Enter checks,"
                " opens or copies one. F2, or Enter with none chosen, edits the note."
            )
        )
        self.view.retranslate()
        hide_note = self.tr("Hide note")
        self.title_bar.close_button.setAccessibleName(hide_note)
        self.title_bar.close_button.setToolTip(hide_note)
        self.close_action.setText(hide_note)
        note_menu = self.tr("Note menu")
        self.title_bar.menu_button.setAccessibleName(note_menu)
        self.title_bar.menu_button.setToolTip(note_menu)
        on_top = self.tr("Always on top")
        self.title_bar.pin_button.setAccessibleName(on_top)
        self.title_bar.pin_button.setToolTip(on_top)
        self.menu_action.setText(note_menu)
        self._show_conflict()
        self._say_held()
        self.title_bar.category_tag.retranslate()
        self.title_bar.marks_badge.retranslate()
        self.reminder_action.setText(self.tr("Reminder…"))
        self.text_reminder_action.setText(self.tr("Write a reminder in this line…"))
        self.versions_action.setText(self.tr("Earlier versions…"))
        self.locked_face.set_hint(
            self.tr(
                "Its text is covered. Double-click or press Enter, then type "
                "the secret notes' password to show it."
            ),
            # Where all of the above does not fit (a small note): its first sentence.
            self.tr("Its text is covered."),
        )
        locked = self.tr("Locked: it cannot be moved or changed. Unlock it in the note menu.")
        self.title_bar.lock_button.setAccessibleName(self.tr("Locked"))
        self.title_bar.lock_button.setToolTip(locked)
        self.title_bar.lock_button.setAccessibleDescription(locked)
        self._update_title()
        self.next_color_action.setText(self.tr("Next colour"))
        self.previous_color_action.setText(self.tr("Previous colour"))
        self.guide_action.setText(self.tr("Keyboard shortcuts"))
        self.new_note_action.setText(self.tr("New note"))
        self.title_bar.unsaved_button.setAccessibleName(self.tr("Not saved"))
        self.title_bar.unsaved_button.setToolTip(
            self.tr("This note could not be saved. Trying again; click to try now.")
        )
        if self._menu_made:
            self._retranslate_menu()

    def make_menu(self) -> None:
        """The menu's items, made the first time it opens or one is asked for."""
        if self._menu_made:
            return
        self._menu_made = True
        menu = self._menu
        # A conflict copy's three, and an original's way to its copies: first,
        # where they apply (see _show_menu_state).
        self._show_copy_action = menu.addAction("")
        self._show_copy_action.triggered.connect(self.copy_requested)
        self._show_original_action = menu.addAction("")
        self._show_original_action.triggered.connect(self.original_requested)
        self._use_copy_action = menu.addAction("")
        self._use_copy_action.triggered.connect(self.use_copy_requested)
        self._keep_both_action = menu.addAction("")
        self._keep_both_action.triggered.connect(self.keep_both_requested)
        self._conflict_end = menu.addSeparator()
        menu.setToolTipsVisible(True)
        self._color_menu = menu.addMenu("")
        self._color_actions: dict[str, QAction] = {}
        self._color_group = QActionGroup(self)
        for key in PALETTE:
            action = self._color_menu.addAction(swatch_icon(key), "")
            action.setCheckable(True)
            action.triggered.connect(lambda _=False, key=key: self.color_requested.emit(key))
            self._color_group.addAction(action)
            self._color_actions[key] = action
        # The user's own colours, filled each time the menu opens (see own_colors),
        # between two separators; then the next and previous colour (with their
        # keys, which work without the menu) and adding a colour.
        self._own_colors_start = self._color_menu.addSeparator()
        self._own_colors_end = self._color_menu.addSeparator()
        self._color_menu.addAction(self.next_color_action)
        self._color_menu.addAction(self.previous_color_action)
        self._add_color_action = self._color_menu.addAction("")
        self._add_color_action.triggered.connect(self.add_color_requested)
        self._color_menu.aboutToShow.connect(self._fill_own_colors)
        self._category_menu = menu.addMenu("")
        self._marks_menu = menu.addMenu("")
        self._opacity_menu = menu.addMenu("")
        self._opacity_actions: dict[float, QAction] = {}
        opacities = QActionGroup(self)
        for level in OPACITIES:
            action = self._opacity_menu.addAction("")
            action.setCheckable(True)
            action.triggered.connect(
                lambda _=False, level=level: self.opacity_requested.emit(level)
            )
            opacities.addAction(action)
            self._opacity_actions[level] = action
        self._collapse_action = menu.addAction("")
        self._collapse_action.triggered.connect(
            lambda: self.collapse_requested.emit(not self.collapsed)
        )
        # The same as the pin, for the keyboard and screen readers.
        self._on_top_action = menu.addAction("")
        self._on_top_action.setCheckable(True)
        self._on_top_action.triggered.connect(self.on_top_requested)
        self._lock_action = menu.addAction("")
        self._lock_action.setCheckable(True)
        self._lock_action.triggered.connect(self.lock_requested)
        # Moving and resizing without a mouse: the arrow keys, then Enter (or Esc
        # to put it back). A frameless note has no window menu of the system's.
        self._move_action = menu.addAction("")
        self._move_action.triggered.connect(lambda: self.start_keyboard(MOVE))
        self._resize_action = menu.addAction("")
        self._resize_action.triggered.connect(lambda: self.start_keyboard(RESIZE))
        menu.addAction(self.reminder_action)
        menu.addAction(self.text_reminder_action)
        # Secret notes: those that apply now are shown (see _show_menu_state).
        self._secret_action = menu.addAction("")
        self._secret_action.triggered.connect(self.secret_requested)
        self._open_secret_action = menu.addAction("")
        self._open_secret_action.triggered.connect(self.open_secret_requested)
        self._lock_secret_action = menu.addAction("")
        self._lock_secret_action.triggered.connect(self.lock_secret_requested)
        self._secret_title_action = menu.addAction("")
        self._secret_title_action.triggered.connect(self.secret_title_requested)
        self._ordinary_action = menu.addAction("")
        self._ordinary_action.triggered.connect(self.ordinary_requested)
        menu.addAction(self.versions_action)
        menu.addAction(self.guide_action)
        menu.addSeparator()
        # The menu has the system's colours, which are the note's only by chance.
        self._delete_action = menu.addAction(make_delete_icon(qcolor(DARK_TEXT)), "")
        self._delete_action.triggered.connect(self.delete_requested)
        self._retranslate_menu()
        self._show_menu_state()

    def _retranslate_menu(self) -> None:
        self._on_top_action.setText(self.tr("Always on top"))
        self._color_menu.setTitle(self.tr("Color"))
        self._category_menu.setTitle(self.tr("Category"))
        self._marks_menu.setTitle(self.tr("Marks"))
        self._opacity_menu.setTitle(self.tr("Opacity when not in use"))
        self._lock_action.setText(self.tr("Lock note"))
        self._move_action.setText(self.tr("Move with the arrow keys"))
        self._resize_action.setText(self.tr("Resize with the arrow keys"))
        self._secret_action.setText(self.tr("Make it a secret note…"))
        self._open_secret_action.setText(self.tr("Show its text…"))
        self._lock_secret_action.setText(self.tr("Cover its text"))
        self._secret_title_action.setText(self.tr("Secret note's title…"))
        self._ordinary_action.setText(self.tr("Make it an ordinary note…"))
        for level, action in self._opacity_actions.items():
            # Some languages put the sign first.
            percent = QLocale().toString(round(level * 100))
            action.setText(self.tr("%1%", "a percentage").replace("%1", percent))
        self._collapse_action.setText(
            self.tr("Expand note") if self.collapsed else self.tr("Collapse note")
        )
        for key, action in self._color_actions.items():
            action.setText(color_name(key))
        self._add_color_action.setText(self.tr("Add a colour…"))
        self._delete_action.setText(self.tr("Delete note"))
        self._show_copy_action.setText(self.tr("Show the conflict copy"))
        # As the copy's band says them.
        self._show_original_action.setText(
            QCoreApplication.translate("ConflictBar", "Show the original")
        )
        self._use_copy_action.setText(QCoreApplication.translate("ConflictBar", "Use this text"))
        self._use_copy_action.setToolTip(
            QCoreApplication.translate(
                "ConflictBar",
                "Puts this text in the original note. Its current text goes to the trash.",
            )
        )
        self._keep_both_action.setText(QCoreApplication.translate("ConflictBar", "Keep both"))

    def _show_menu_state(self) -> None:
        """The menu's items as the note is now, once they are made."""
        if not self._menu_made:
            return
        for key, action in (self._color_actions | self._own_color_actions).items():
            action.setChecked(key == self.color)
        if self.opacity in self._opacity_actions:
            self._opacity_actions[self.opacity].setChecked(True)
        self._on_top_action.setChecked(self.title_bar.pin_button.isChecked())
        self._lock_action.setChecked(self.locked)
        self._move_action.setEnabled(not self.locked)
        self._resize_action.setEnabled(not self.locked)
        secret, opened = self.secret, self.secret and not self.secret_locked
        for submenu in (self._category_menu, self._marks_menu):
            submenu.menuAction().setVisible(not secret)
        self._secret_action.setVisible(self.can_be_secret and not secret)
        self._open_secret_action.setVisible(self.secret_locked)
        for action in (self._lock_secret_action, self._secret_title_action, self._ordinary_action):
            action.setVisible(opened)
        copy = self.copy
        original = copy is not None and copy.original
        self._show_copy_action.setVisible(self.copies > 0)
        self._show_original_action.setVisible(original)
        self._use_copy_action.setVisible(original and copy is not None and copy.swappable)
        self._keep_both_action.setVisible(copy is not None)
        self._conflict_end.setVisible(copy is not None or self.copies > 0)

    @override
    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()
        elif event.type() == QEvent.Type.ActivationChange:
            self._show_opacity()
            if self._keyboard is not None and not self.isActiveWindow():
                # Left for another window: kept where it got to.
                self._end_keyboard()
                self.geometry_settled.emit()
            if not self.isActiveWindow():
                self.left.emit()
        super().changeEvent(event)

    def set_locked(self, locked: bool) -> None:
        """Keep the note where it is, as it is, or let it be moved and edited again.

        Locking while editing leaves the editor (its owner saves first).
        """
        self.locked = locked
        self._show_menu_state()
        self.title_bar.lock_button.setVisible(locked)
        self.title_bar.movable = not locked
        self.size_grip.setVisible(not locked and not self.collapsed)
        self.editor.setReadOnly(locked)
        if locked:
            self.show_formatted()

    def _edit_asked(self, position: int) -> None:
        if not self.locked:
            self.edit(position)

    def _checkbox_clicked(self, line: int) -> None:
        if not self.locked:  # checking a box changes the text
            self.toggle_checkbox(line)

    def set_opacity(self, opacity: float) -> None:
        """How see-through the note is while another window is in use."""
        self.opacity = min(OPACITIES, key=lambda level: abs(level - opacity))
        self._show_menu_state()
        self._show_opacity()

    def _show_opacity(self) -> None:
        # Pointing at the note changes nothing: only using it (or another window) does.
        self.setWindowOpacity(1.0 if self.isActiveWindow() else self.opacity)

    def set_labels(self, category: Category | None, marks: list[Mark]) -> None:
        """Show the note's category and marks (marks in their order)."""
        self.category = category
        self.marks = marks
        self.title_bar.category_tag.set_category(category)
        self.title_bar.marks_badge.set_marks(marks)
        self.title_bar.marks_badge.setVisible(not self.secret and bool(marks))

    def _fill_label_menus(self) -> None:
        categories, marks = self.label_choices()
        self._category_menu.clear()
        chosen = self.category.id if self.category is not None else None
        group = QActionGroup(self._category_menu)
        for category_id, name in [(None, self.tr("None", "no category"))] + [
            (category.id, category.name) for category in categories
        ]:
            action = self._category_menu.addAction(name)
            action.setCheckable(True)
            action.setChecked(category_id == chosen)
            action.triggered.connect(
                lambda _=False, category_id=category_id: self.category_requested.emit(category_id)
            )
            group.addAction(action)
        self._category_menu.addSeparator()
        new = self._category_menu.addAction(self.tr("New category…"))
        new.triggered.connect(self.new_category_requested)

        self._marks_menu.clear()
        on = {mark.id for mark in self.marks}
        for mark in marks:
            action = self._marks_menu.addAction(mark_name(mark))
            action.setCheckable(True)
            action.setChecked(mark.id in on)
            action.triggered.connect(
                lambda checked=False, mark_id=mark.id: self.mark_requested.emit(mark_id, checked)
            )

    def _add_action(self, key: QKeySequence.StandardKey) -> QAction:
        action = QAction(self)
        action.setShortcuts(key)
        action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        self.addAction(action)
        return action

    def bring_to_front(self) -> None:
        """In front of other windows, with the keyboard (asked for from the list of notes)."""
        self.show()
        self.raise_()
        self.activateWindow()
        if self._x11:
            # Asked for as a taskbar would; the application's own request may be refused.
            activate(int(self.winId()))
            # GNOME under Wayland gave a note asked for by a shortcut the keyboard
            # but left it under the others; raised again once it has the keyboard.
            QTimer.singleShot(RAISE_AGAIN_MS, self, self.raise_)
        self.setFocus()

    def fit_to_text(self, most: int) -> None:
        """Tall enough to show the formatted text whole, but no taller than most.

        The width stays; a note is never made smaller than it is.
        """
        if self.editing:
            return
        document = self.view.document().clone(self)
        document.setTextWidth(self.width())
        frame = TITLE_BAR_HEIGHT + self.size_grip.sizeHint().height()
        needed = math.ceil(document.size().height()) + frame
        document.deleteLater()
        self.resize(self.width(), max(self.height(), min(needed, most)))

    def place(self, geometry: QRect) -> None:
        """Put the note somewhere as the app, not the user, decided.

        geometry has the unfolded height; a folded note keeps it for later.
        """
        if self.collapsed:
            self._expanded_height = geometry.height()
            geometry = QRect(geometry.topLeft(), QSize(geometry.width(), TITLE_BAR_HEIGHT))
        self.setGeometry(geometry)
        self._placed = self.geometry()

    def expanded_geometry(self) -> QRect:
        """Where the note is, with the height it has when unfolded."""
        geometry = self.geometry()
        if self.collapsed:
            geometry.setHeight(self._expanded_height)
        return geometry

    @property
    def always_on_top(self) -> bool:
        return stays_on_top(self)

    def set_always_on_top(self, on_top: bool) -> None:
        """Keep the note above other windows, or let them cover it."""
        self.title_bar.pin_button.setChecked(on_top)
        self._show_menu_state()
        if on_top == self.always_on_top:
            return
        set_stays_on_top(self, on_top)
        if on_top:
            self.raise_()

    def set_collapsed(self, collapsed: bool) -> None:
        """Fold the note to its title bar, keeping its top edge where it is, or unfold it."""
        if collapsed == self.collapsed:
            return
        top_left = self.pos()
        if collapsed:
            self._expanded_height = self.height()
            self.collapsed = True
            self.stack.hide()
            self.size_grip.hide()
            if self._conflict_bar is not None:
                self._conflict_bar.hide()
            self.setFixedHeight(TITLE_BAR_HEIGHT)
            # The keyboard stays with the note (on its title bar): Enter unfolds it.
            self.title_bar.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            self.setFocusProxy(self.title_bar)
            self.title_bar.setFocus()
        else:
            self.collapsed = False
            self.setMinimumHeight(0)
            self.setMaximumHeight(MAX_HEIGHT)
            self.stack.show()
            self.size_grip.setVisible(not self.locked)
            if self._conflict_bar is not None:
                self._conflict_bar.setVisible(self.copy is not None)
            self.resize(self.width(), self._expanded_height)
            self.title_bar.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            focus = (
                self.editor
                if self.editing
                else self.locked_face
                if self.secret_locked
                else self.view
            )
            self.setFocusProxy(focus)
            focus.setFocus()
        self.move(top_left)
        self.retranslate()  # the title shown or not, with it

    def _update_title(self) -> None:
        if self.secret_title is not None:
            # A secret note shows the title typed for it, folded or not.
            title = self.secret_name
            self.title_bar.set_title(title)
            self.title_bar.title.setVisible(True)
            name = (
                self.tr("Secret note, covered: %1")
                if self.secret_locked
                else self.tr("Secret note: %1")
            ).replace("%1", title)
            self.locked_face.setAccessibleName(name)
            self.title_bar.setAccessibleName(name if self.collapsed else "")
            self.title_bar.setAccessibleDescription(
                self.tr("Enter unfolds it.") if self.collapsed else ""
            )
            return
        self.title_bar.title.setVisible(self.collapsed)
        if not self.collapsed:
            self.title_bar.set_title("")  # only a folded note shows it
            self.title_bar.setAccessibleName("")
            return
        title = note_title(self.text) or self.tr("Empty note")
        self.title_bar.set_title(title)
        # Folded, the title bar has the keyboard: it is what a screen reader reads.
        self.title_bar.setAccessibleName(self.tr("Folded note: %1").replace("%1", title))
        self.title_bar.setAccessibleDescription(self.tr("Enter unfolds it."))

    @override
    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self._keyboard is not None:
            self._keyboard_key(event)
            return
        if self.collapsed and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.collapse_requested.emit(False)
            return
        super().keyPressEvent(event)

    # Moving and resizing with the keyboard

    @property
    def keyboard_mode(self) -> str | None:
        """MOVE or RESIZE while the arrow keys move or resize the note."""
        return self._keyboard

    def start_keyboard(self, mode: str) -> None:
        if self.locked:
            return
        self._keyboard = mode
        self._keyboard_from = self.geometry()
        if mode == RESIZE:
            self._size_before_ringing = None  # the size the user gives it stays
        # Every key comes here, not to the text, until Enter or Esc.
        self.grabKeyboard()
        self.title_bar.set_title(
            self.tr("Moving: arrow keys, then Enter (Esc puts it back)")
            if mode == MOVE
            else self.tr("Resizing: arrow keys, then Enter (Esc puts it back)")
        )
        self.title_bar.title.show()

    def _keyboard_key(self, event: QKeyEvent) -> None:
        key = event.key()
        step = 1 if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else KEYBOARD_STEP
        dx, dy = ARROWS.get(key, (0, 0))
        if dx or dy:
            if self._keyboard == MOVE:
                self.move(self.pos() + QPoint(dx * step, dy * step))
            else:
                # Qt keeps it no smaller than the note allows (its buttons need the room).
                self.resize(self.size() + QSize(dx * step, dy * step))
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._end_keyboard()
            self.geometry_settled.emit()  # kept at once, as after the mouse lets go
        elif key == Qt.Key.Key_Escape:
            self.setGeometry(self._keyboard_from)
            self._end_keyboard()

    def _end_keyboard(self) -> None:
        self._keyboard = None
        self.releaseKeyboard()
        self.title_bar.title.setVisible(self.collapsed)
        self._update_title()

    @property
    def moved_by_user(self) -> bool:
        """Moved or resized since the app last placed it."""
        return self.geometry() != self._placed

    def mark_placed(self) -> None:
        """Where the note is now has been remembered."""
        self._placed = self.geometry()

    @override
    def childEvent(self, event: QChildEvent) -> None:
        super().childEvent(event)
        child = event.child()
        # A dialog or message over the note is the note's (see keep_with_owner).
        if event.polished() and isinstance(child, QWidget) and child.isWindow():
            keep_with_owner(child)

    @override
    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not event.spontaneous():
            # Once shown: Qt may have put back an on-top state since changed.
            QTimer.singleShot(0, self, lambda: keep_stays_on_top(self))
            self._watch_scale()
        if self._x11 and not event.spontaneous():
            # Before the window is mapped, and again once it is.
            QGuiApplication.sync()  # the window exists on the X server
            keep_off_taskbar(int(self.winId()), mapped=False)
            QTimer.singleShot(0, self, self._keep_off_taskbar_mapped)

    def _watch_scale(self) -> None:
        """Follow the display scale of the monitor the note is on."""
        window = self.windowHandle()
        if self._scale_watched is not window:
            self._scale_watched = window
            window.screenChanged.connect(self._watch_screen)
            self._watch_screen()

    def _watch_screen(self, _moved_to: QScreen | None = None) -> None:
        screen = self.screen()
        if screen is not self._screen_watched:
            if self._screen_watched is not None:
                self._screen_watched.logicalDotsPerInchChanged.disconnect(self._scale_changed)
            self._screen_watched = screen
            screen.logicalDotsPerInchChanged.connect(self._scale_changed)

    def _scale_changed(self) -> None:
        # Changing the display scale while a note was open left its right end,
        # icons and all, outside what was drawn (a see-through window on a
        # Windows VM). Setting its size again and drawing it whole fixes that.
        QTimer.singleShot(0, self, self._redo_size)

    def _redo_size(self) -> None:
        geometry = self.geometry()
        self.setGeometry(geometry.adjusted(0, 0, 1, 0))
        self.setGeometry(geometry)
        self.update()

    def _keep_off_taskbar_mapped(self) -> None:
        if self.isVisible():
            QGuiApplication.sync()
            # Waiting for the window system lets pending events run: a note hidden
            # at once (and so deleted) may be gone by now.
            if Shiboken.isValid(self) and self.isVisible():
                keep_off_taskbar(int(self.winId()), mapped=True)

    @override
    def moveEvent(self, event: QMoveEvent) -> None:
        super().moveEvent(event)
        if self.isVisible():
            self._settle.start()

    def _settled(self) -> None:
        held = self.dragging or self.resizing
        if held and (_main_button_down() or self._drag_watch.isActive()):
            self._settle.start()  # held still in the middle of a drag: not dropped yet
            return
        self.geometry_settled.emit()

    def _drag_started(self, group: bool) -> None:
        self.dragging = True
        self._watch_alt()
        self.drag_started.emit(group)

    def _resize_started(self) -> None:
        self.resizing = True
        self._size_before_ringing = None  # the size the user gives it stays
        self._watch_alt()

    def _watch_alt(self) -> None:
        self.alt_at_drop = False
        self._after_drop = 0
        self._drag_watch.start()

    def _watch_drag(self) -> None:
        """Whether Alt is held as the note is let go. While the desktop moves a
        window under Wayland (through XWayland) it keeps the keys to itself, and
        tells of Alt only once the button is up: so a few looks after that too."""
        alt = _alt_held()
        if _main_button_down():
            self.alt_at_drop = alt
            return
        self.alt_at_drop = self.alt_at_drop or alt
        self._after_drop += 1
        if self._after_drop * DRAG_WATCH_MS >= AFTER_DROP_MS:
            self._drag_watch.stop()

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if self.isVisible():
            self._settle.start()

    def set_color(self, color: str) -> None:
        """Show the note in a palette colour (an unknown key shows the default)."""
        self.color = color
        self.colors = note_colors(color)
        text = qcolor(self.colors.text)
        title = qcolor(self.colors.title_text)
        # Pinned, so a dark system theme does not paint light text on a light note.
        for part in (self.editor, self.view, self.locked_face):
            set_foreground(part, text)
        if self._reminder_bar is not None:
            self._reminder_bar.set_colors(text, title)
        if self._conflict_bar is not None:
            self._conflict_bar.set_colors(text, title)
        if self._held_line is not None:
            set_foreground(self._held_line, qcolor(self.colors.title_icon))
        self.title_bar.set_icon_color(title, qcolor(self.colors.title_icon))
        self.title_bar.category_tag.set_background(qcolor(self.colors.title_bar))
        self.view.set_colors(self.colors)
        self.highlighter.set_colors(self.colors)
        self._show_menu_state()
        self.update()

    def _fill_own_colors(self) -> None:
        """The user's own colours as they are now, between their separators."""
        for action in self._own_color_actions.values():
            self._color_menu.removeAction(action)
            self._color_group.removeAction(action)
            action.deleteLater()
        self._own_color_actions = {}
        for number, value in enumerate(self.own_colors(), start=1):
            action = QAction(swatch_icon(value), own_color_name(number), self._color_menu)
            action.setCheckable(True)
            action.setChecked(value == self.color)
            action.setToolTip(value)
            action.triggered.connect(lambda _=False, value=value: self.color_requested.emit(value))
            self._color_menu.insertAction(self._own_colors_end, action)
            self._color_group.addAction(action)
            self._own_color_actions[value] = action
        self._own_colors_end.setVisible(bool(self._own_color_actions))

    def color_label(self, color: str) -> str:
        """What the colour is called: its name, or "My colour N" for one of the
        user's own (its code, once no longer among them)."""
        own = self.own_colors()
        return own_color_name(own.index(color) + 1) if color in own else color_name(color)

    def announce(self, text: str) -> None:
        """Said by a screen reader now, without moving the keyboard."""
        QAccessible.updateAccessibility(QAccessibleAnnouncementEvent(self, text))

    def ring(self, when: str, snooze_minutes: int, reason: str = "") -> None:
        """Its reminder for when rings: the strip at its top. The keyboard goes
        there once the note is used, unless its text is being typed now. reason:
        why that is not the day picked, said under the time."""
        if not self.ringing and not self.collapsed:
            self._size_before_ringing = self.size()
        self.reminder_bar.ring(when, snooze_minutes, reason)
        self._band_first()
        if not (self.isActiveWindow() and self.editing):
            self.reminder_bar.done_button.setFocus()
        self.announce(" ".join(filter(None, [self.reminder_bar.accessibleName(), reason])))

    @property
    def reminder_bar(self) -> ReminderBar:
        """The strip shown while its reminder rings, made the first time it is
        needed: kept by every note, it cost each 0.14 MB (its style sheet)."""
        if self._reminder_bar is None:
            bar = ReminderBar(self)
            bar.dealt_with.connect(self.reminder_dealt_with)
            bar.snoozed.connect(self.reminder_snoozed)
            bar.set_colors(qcolor(self.colors.text), qcolor(self.colors.title_text))
            self._layout.insertWidget(1, bar)  # under the title bar
            self._reminder_bar = bar
        return self._reminder_bar

    def stop_ringing(self) -> None:
        bar = self._reminder_bar
        if bar is None:
            return
        focus = QApplication.focusWidget()
        had_keyboard = focus is not None and bar.isAncestorOf(focus)
        bar.hide()
        self._band_first()
        size, self._size_before_ringing = self._size_before_ringing, None
        if size is not None and not self.collapsed and size != self.size():
            self._layout.activate()  # the strip's room given back before
            self.resize(size)
        shown = self.stack.currentWidget()
        if had_keyboard and shown is not None:
            shown.setFocus()

    @property
    def ringing(self) -> bool:
        return self._reminder_bar is not None and not self._reminder_bar.isHidden()

    def refresh_formatted(self) -> None:
        """The formatted note drawn again: how its reminders show changed."""
        if self.stack.currentWidget() is self.view:
            self.view.show_markdown(self.text)

    def write_in_line(self, line: str) -> None:
        """The line the cursor is on, as given (one step to undo); then editing
        again, at its end (a dialog asked for it in between)."""
        cursor = self.editor.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.StartOfBlock)
        cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(line)
        self.edit(cursor.position())

    def set_unsent(self, unsent: bool) -> None:
        """A minute on, whether it has not reached the cloud."""
        self.title_bar.category_tag.set_unsent(unsent)

    def set_unmatched(self, unmatched: bool) -> None:
        """Whether it stays here until its password is matched with the others'."""
        self.title_bar.category_tag.set_unmatched(unmatched)

    # Conflict copies: two texts written apart on two computers, one in each note

    @property
    def conflict_bar(self) -> ConflictBar:
        """A conflict copy's band, under the title bar: made the first time it is
        needed (most notes are never one)."""
        if self._conflict_bar is None:
            bar = ConflictBar(self)
            bar.original_requested.connect(self.original_requested)
            bar.use_requested.connect(self.use_copy_requested)
            bar.keep_requested.connect(self.keep_both_requested)
            bar.left.connect(self._back_from_band)
            bar.set_colors(qcolor(self.colors.text), qcolor(self.colors.title_text))
            self._layout.insertWidget(1, bar)
            self._conflict_bar = bar
        return self._conflict_bar

    def set_copy(self, copy: CopyOf | None) -> None:
        """A conflict copy, as its band shows it; None: not one."""
        if copy == self.copy:
            return
        self.copy = copy
        if copy is not None or self._conflict_bar is not None:
            bar = self.conflict_bar
            focus = QApplication.focusWidget()
            had_keyboard = focus is not None and bar.isAncestorOf(focus)
            bar.show_copy(copy)
            if self.collapsed:
                bar.hide()
            if had_keyboard and copy is None:
                self._back_from_band()
            self._band_first()
        self._show_conflict()
        self._show_menu_state()

    def _band_first(self) -> None:
        """While a conflict copy's band or a reminder's strip shows, it has all the
        room it takes before the text does: the text keeps a line at least, and
        scrolls. (In a short note, or with a taller font, the band's line was cut
        off — Ubuntu.)"""
        if self.copy is None and not self.ringing:
            self.stack.setMinimumHeight(0)  # as its parts ask again
            return
        line = self.view.fontMetrics().lineSpacing()
        self.stack.setMinimumHeight(line + 2 * self.view.frameWidth() + 8)

    def set_copies(self, count: int) -> None:
        """An original's: how many conflict copies of it are out of the trash."""
        if count == self.copies:
            return
        self.copies = count
        self._show_conflict()
        self._show_menu_state()

    def _show_conflict(self) -> None:
        """The dark cloud, and what it says."""
        tag = self.title_bar.category_tag
        if self.copy is not None:
            tag.set_conflict(explained(self.copy))
        elif self.copies == 1:
            tag.set_conflict(self.tr("Text changed separately is in a copy. Click to show it."))
        elif self.copies:
            tag.set_conflict(
                self.tr(
                    "Text changed separately is in %Ln copies. Click to show them.",
                    "",
                    self.copies,
                )
            )
        else:
            tag.set_conflict(None)

    def _tag_clicked(self) -> None:
        if self.copies:
            self.copy_requested.emit()

    def _tab_to_band(self, back: bool) -> bool:
        """Tab, past the formatted note's last stop: to the copy's band, if it shows."""
        bar = self._conflict_bar
        if bar is None or not bar.isVisible():
            return False
        bar.focus_first(back)
        return True

    def _back_from_band(self) -> None:
        shown = self.stack.currentWidget()
        if shown is not None and not self.collapsed:
            shown.setFocus(Qt.FocusReason.TabFocusReason)

    # What came from elsewhere while it was being edited

    @property
    def held(self) -> bool:
        """Whether it says that what came from elsewhere waits for its edit to end."""
        return self._held_line is not None and not self._held_line.isHidden()

    def set_held(self, held: bool) -> None:
        """The line under its text that says what came waits for the edit to end;
        said once by a screen reader as it comes."""
        if held == self.held:
            return
        if not held:
            assert self._held_line is not None
            self._held_line.hide()
            return
        if self._held_line is None:
            line = QLabel(self)
            line.setWordWrap(True)
            line.setContentsMargins(8, 0, 8, 2)
            small = line.font()
            small.setPointSizeF(small.pointSizeF() * HELD_LINE_SCALE)
            line.setFont(small)
            set_foreground(line, qcolor(self.colors.title_icon))
            self._layout.insertWidget(self._layout.indexOf(self.stack) + 1, line)
            self._held_line = line
            self._say_held()
        self._held_line.show()
        self.announce(self._held_line.accessibleName())

    def _say_held(self) -> None:
        line = self._held_line
        if line is None:
            return
        shown = self.tr("Changes from another computer show up when you finish editing.")
        more = self.tr("If you changed it here too, both are kept.")
        line.setText(shown)
        line.setToolTip(f"{shown} {more}")
        line.setAccessibleName(f"{shown} {more}")

    def take_text(self, text: str) -> None:
        """Its text as stored now, put in the text shown to edit before anything
        is typed in it (it came from elsewhere): not a change to save, the cursor
        where it was as far as it goes."""
        at = self.editor.textCursor().position()
        self._last_text = text
        self.editor.setPlainText(text)
        cursor = self.editor.textCursor()
        cursor.setPosition(min(at, self.editor.document().characterCount() - 1))
        self.editor.setTextCursor(cursor)

    @property
    def typed_in(self) -> bool:
        """Its text shown to edit, and typed in since it was (see about_to_type)."""
        return self.editing and self._typed

    def _about_to_type(self) -> None:
        if self._typed or not self.editing:
            return
        self._typed = True
        self.about_to_type.emit()

    def _shown_changed(self, _index: int) -> None:
        self._typed = False  # shown to edit anew, or no longer: nothing typed in it yet
        self.edit_state_changed.emit()

    def set_next_reminder(self, when: str | None) -> None:
        """When its reminder rings next (as the user reads it), None for none."""
        self.title_bar.category_tag.set_reminder(when)

    @override
    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        shape = QPainterPath()
        outline = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)  # the border on whole pixels
        shape.addRoundedRect(outline, CORNER_RADIUS, CORNER_RADIUS)
        painter.fillPath(shape, qcolor(self.colors.background))
        painter.setClipPath(shape)
        painter.fillRect(0, 0, self.width(), self.title_bar.height(), qcolor(self.colors.title_bar))
        painter.setClipping(False)
        if self.found:
            # Chosen among the notes found on the desktop: a border that stands out.
            painter.setPen(QPen(self.palette().highlight().color(), FOUND_BORDER))
            inner = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)
            painter.drawRoundedRect(inner, CORNER_RADIUS, CORNER_RADIUS)
        else:
            painter.setPen(QPen(qcolor(self.colors.border), 1))
            painter.drawPath(shape)

    def set_found(self, found: bool) -> None:
        """Mark the note as the one chosen among those found (see the desktop finder)."""
        self.found = found
        self.update()

    @property
    def text(self) -> str:
        return self.editor.toPlainText()

    @property
    def editing(self) -> bool:
        return self.stack.currentWidget() is self.editor

    def edit(self, position: int = -1) -> None:
        """Show the text to edit, with the cursor at position (-1: the end)."""
        if self.secret_locked:
            return  # opened first, with the password
        self.stack.setCurrentWidget(self.editor)
        self.setFocusProxy(self.editor)
        cursor = self.editor.textCursor()
        if 0 <= position <= self.editor.document().characterCount() - 1:
            cursor.setPosition(position)
        else:
            cursor.movePosition(QTextCursor.MoveOperation.End)
        self.editor.setTextCursor(cursor)
        self.editor.setFocus()
        self.editor.ensureCursorVisible()

    def show_formatted(self) -> None:
        """Show the note formatted; an empty note stays ready to type in."""
        if not self.editing or not self.text.strip():
            return
        self.view.show_markdown(self.text)
        self.stack.setCurrentWidget(self.view)
        if self.collapsed:
            return  # the folded note keeps the keyboard itself
        self.setFocusProxy(self.view)
        # Given at once if the note is active, or when it next becomes active.
        self.view.setFocus()

    # Secret notes

    @property
    def secret(self) -> bool:
        return self.secret_title is not None

    @property
    def secret_name(self) -> str:
        """The title it is shown by: the one typed, or a name for none."""
        return secret_name(self.secret_title)

    def show_secret_locked(self, title: str) -> None:
        """Locked, by its title: none of its text left in the window, nor in
        what undo would bring back. Its owner has saved it first."""
        self.secret_title = title
        self.secret_locked = True
        self._last_text = ""  # emptied below: not a change to save
        self.editor.setPlainText("")  # which also forgets what undo would bring back
        self.view.show_markdown("")
        self.stack.setCurrentWidget(self.locked_face)
        if not self.collapsed:
            self.setFocusProxy(self.locked_face)
            self.locked_face.setFocus()
        self._show_secret_state()

    def show_secret_open(self, text: str) -> None:
        """Opened with the password: its text, to read and edit."""
        self.secret_locked = False
        self._last_text = text  # what was stored: not a change to save
        self.editor.setPlainText(text)
        self.stack.setCurrentWidget(self.editor)
        if text.strip():
            self.show_formatted()
        elif not self.collapsed:
            self.edit()
        self._show_secret_state()

    def replace_text(self, text: str) -> None:
        """Its text put back from what its owner stored (an earlier version gone
        back to, or what came from another computer): shown formatted, and not a
        change to save again."""
        self._last_text = text
        self.editor.setPlainText(text)
        if not text.strip():
            if not self.collapsed:
                self.edit()
        elif self.editing:
            self.show_formatted()
        else:
            self.view.show_markdown(text)  # shown formatted already: drawn again from it

    def set_secret_title(self, title: str | None) -> None:
        """A secret note by this title, open or locked as it is; None: an ordinary
        note again (it was open)."""
        self.secret_title = title
        if title is None:
            self.secret_locked = False
        self._show_secret_state()

    def _show_secret_state(self) -> None:
        secret, opened = self.secret, self.secret and not self.secret_locked
        # A keyhole where its category's icon was; its category and marks kept
        # (for when it is ordinary again), not shown.
        self.title_bar.category_tag.set_secret(
            None if not secret else "open" if opened else "locked"
        )
        self.title_bar.marks_badge.setVisible(not secret and bool(self.marks))
        self._show_menu_state()
        # What is typed in it is not kept by the input method (its word lists).
        hints = self._ordinary_hints
        if secret:
            hints = hints | Qt.InputMethodHint.ImhSensitiveData
        if self.editor.inputMethodHints() != hints:
            self.editor.setInputMethodHints(hints)
            QGuiApplication.inputMethod().update(Qt.InputMethodQuery.ImHints)
        self._update_title()

    def toggle_checkbox(self, line: int) -> None:
        """Check or uncheck the task item on that line of the text.

        Only the mark inside its brackets changes, through the editor, so it
        can be undone and is saved like any other change.
        """
        block = self.editor.document().findBlockByNumber(line)
        found = task_box(block.text()) if block.isValid() else None
        if found is None:
            return
        column, mark = found
        cursor = QTextCursor(block)
        cursor.setPosition(block.position() + utf16_length(block.text()[:column]))
        cursor.movePosition(QTextCursor.MoveOperation.Right, QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(mark)

    def _text_changed(self) -> None:
        text = self.text
        if text == self._last_text:
            return
        self._last_text = text
        self.text_changed.emit()
        # The text can change while shown formatted: a checkbox was toggled, or
        # an input method committed a character after the focus left.
        if not self.editing:
            self.view.show_markdown(self.text)
        if self.collapsed:
            self._update_title()

    def _ask_for_guide(self) -> None:
        # The shortcuts take the keyboard for a moment; the text stays open to
        # type on in when they give it back.
        self._keep_editing = self.editing
        self.guide_requested.emit()

    def _leave_editing(self) -> None:
        if self._keep_editing:
            return
        if not self._released and self.editing and not self.editor.hasFocus():
            self.show_formatted()

    def finish_composition(self, closing: bool) -> None:
        """Make sure the character being composed ends up in the text.

        Input methods differ: some commit when asked to, fcitx5 commits when
        reset, and some answer only after the request returns. When the note
        is closing, a character that was still not committed after all that
        is put into the text as the input method would have. While the note
        stays open (logout, sleep) it is only asked to commit, so that nothing
        can be typed twice when the user goes on typing.
        """
        if not self.composing:
            return
        preedit = self._preedit
        self._commit_seen = False
        if self.editor.hasFocus():
            self._request_commit()
            if closing and self.composing:
                self._request_reset()
            # Answers that arrive as posted events; the user's input waits.
            QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
        if closing and not self._commit_seen:
            event = QInputMethodEvent("", [])
            event.setCommitString(preedit)
            QCoreApplication.sendEvent(self.editor, event)

    # Separate so tests can play the part of different input methods.
    def _request_commit(self) -> None:
        QGuiApplication.inputMethod().commit()

    def _request_reset(self) -> None:
        QGuiApplication.inputMethod().reset()

    def set_unsaved(self, unsaved: bool) -> None:
        self.title_bar.unsaved_button.setVisible(unsaved)

    @property
    def unsaved(self) -> bool:
        return self.title_bar.unsaved_button.isVisibleTo(self)

    def open_menu(self) -> None:
        button = self.title_bar.menu_button
        self.open_menu_at(button.mapToGlobal(button.rect().bottomLeft()))

    def open_menu_at(self, position: QPoint) -> None:
        # No item is chosen beforehand, so Enter alone does nothing (Down picks the
        # first). Choosing the Color item would open its submenu at once, and a
        # submenu opened that way misses its first click.
        self._menu.popup(position)  # its items made as it opens (make_menu)

    def allow_close(self) -> None:
        """Let the next close through without asking to hide (the app is quitting)."""
        self._released = True

    def release(self) -> None:
        """Close for real: the owner has stored what it needed."""
        self.allow_close()
        self.close()

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self.editor and _types(event):
            self._about_to_type()  # first, before it goes in (and before lists are helped with)
        if (
            isinstance(watched, QSizeGrip)  # its own (watched before it exists: the editor)
            and event.type() == QEvent.Type.MouseButtonPress
            and isinstance(event, QMouseEvent)
            and event.button() == Qt.MouseButton.LeftButton
        ):
            self._resize_started()
        if (
            watched is self.view
            and isinstance(event, QKeyEvent)
            and event.type() == QEvent.Type.KeyPress
            and event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab)
            and not event.modifiers() & Qt.KeyboardModifier.ControlModifier
        ):
            back = event.key() == Qt.Key.Key_Backtab
            if self.view.at_edge(back) and self._tab_to_band(back):
                self.view.leave_stops()
                return True
        # Once released the note has been stored (or deleted): closing moves the focus
        # away, and that must not store it again.
        if (
            watched is self.editor
            and isinstance(event, QFocusEvent)
            and event.type() == QEvent.Type.FocusOut
            and not self._released
        ):
            if not DROPPING_INPUT_METHODS:
                pass  # input methods here commit on focus loss, if late (Windows)
            elif self.composing:
                self._watch_for_drop(self._preedit, self._commits)
            elif (ended := self._ended_unfinished) is not None:
                # Already dropped: leaving for another application, ibus ends the
                # composition before this window hears that the focus is going.
                character, when, commits = ended
                if time.monotonic() - when <= JUST_DROPPED_S:
                    self._watch_for_drop(character, commits)
            self._ended_unfinished = None
            self.editing_finished.emit()
            # A menu opened from the note leaves it being edited.
            if event.reason() != Qt.FocusReason.PopupFocusReason:
                self.left.emit()
                QTimer.singleShot(0, self, self._leave_editing)
        if (
            watched is self.editor
            and isinstance(event, QKeyEvent)
            and event.type() == QEvent.Type.KeyPress
            and event.key() == Qt.Key.Key_Escape
            and event.modifiers() == Qt.KeyboardModifier.NoModifier
        ):
            # Finished while the editor still has the keyboard, as when the note
            # closes (nothing more is typed there after Esc): left to the focus
            # change, a Windows input method committed it after Stickle had put
            # it in itself, and it was typed twice.
            self.finish_composition(closing=True)
            self.show_formatted()
            return True
        if watched is self.editor and event.type() in (
            QEvent.Type.FocusIn,
            QEvent.Type.FocusOut,
        ):
            QTimer.singleShot(0, self, self.edit_state_changed.emit)  # once it has moved
        if watched is self.editor and event.type() == QEvent.Type.FocusIn:
            self._keep_editing = False  # back from the shortcuts, if it was there
        if (
            watched is self.editor
            and isinstance(event, QKeyEvent)
            and event.type() == QEvent.Type.KeyPress
            and self._help_with_lists(event)
        ):
            return True
        if watched is self.editor and isinstance(event, QInputMethodEvent):
            previous = self._preedit
            self._preedit = event.preeditString()
            self.composing = bool(self._preedit)
            if event.commitString():
                self._commit_seen = True
                self._commits += 1
                self._ended_unfinished = None
            elif previous and not self._preedit:
                self._ended_unfinished = (previous, time.monotonic(), self._commits)
        return super().eventFilter(watched, event)

    def _help_with_lists(self, event: QKeyEvent) -> bool:
        """Enter, Tab, Shift+Tab and "]" on a list line (see stickle.core.editing);
        whether the key was dealt with. Shift+Enter is an ordinary new line, and a
        character still being composed is left to the input method and the editor."""
        editor = self.editor
        if editor.isReadOnly() or self.composing or editor.textCursor().hasSelection():
            return False
        key, modifiers = event.key(), event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
        plain = modifiers == Qt.KeyboardModifier.NoModifier
        cursor = editor.textCursor()
        block = cursor.block()
        line = block.text()
        column = from_utf16(line, cursor.positionInBlock())
        lines = editor.toPlainText().split("\n")
        lines_before = lines[: block.blockNumber()]
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and plain:
            change = on_enter(lines_before, line, column, lines[block.blockNumber() + 1 :])
        elif key == Qt.Key.Key_Tab and plain:
            change = on_tab(lines_before, line, column, back=False)
        elif key == Qt.Key.Key_Backtab:
            change = on_tab(lines_before, line, column, back=True)
        elif event.text() == "]":
            change = on_close_bracket(lines_before, line, column)
        else:
            return False
        if change is None:
            return False
        # One step to undo: the key as it was before the help.
        edit = QTextCursor(block)
        edit.beginEditBlock()
        edit.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
        edit.insertText(change.text)
        edit.endEditBlock()
        cursor.setPosition(block.position() + utf16_length(change.text[: change.cursor]))
        editor.setTextCursor(cursor)
        return True

    def _watch_for_drop(self, preedit: str, commits: int) -> None:
        """Keep the character being composed if the input method drops it on focus loss.

        Some input methods (ibus on GNOME) throw away the character being composed
        when the focus moves elsewhere, in every application. Most commit it
        instead. If, shortly after the focus left, the composition has ended
        without anything being committed, the character is put in the text.
        """

        def check() -> None:
            # Locked meanwhile: the text was saved, and the window is to hold none.
            locked = self.secret_locked
            if self._released or locked or self.composing or self._commits != commits:
                return
            event = QInputMethodEvent("", [])
            event.setCommitString(preedit)
            QCoreApplication.sendEvent(self.editor, event)

        QTimer.singleShot(DROP_CHECK_MS, check)

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        if not self._released:
            event.ignore()
            # After this close has finished: Qt ignores a close started during another.
            QTimer.singleShot(0, self.hide_requested.emit)
            return
        self.closed.emit()
        super().closeEvent(event)
