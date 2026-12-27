"""The strip at the top of a note while its reminder rings: the time it was for,
[Done] and [Remind me again], whose arrow offers other times than the usual.

It is reached with the keyboard too: a note that rings while another window
is in use keeps its keyboard for that one, and the strip has it once the note
is used.

It fits the note as it is: all on one row where that fits, else the time above
the buttons, else each on a row of its own, a button's words cut short with
"…" if even that is too narrow. Asking for more room than the note had widened
the note over the one beside it, and kept it so after the strip was gone.
"""

import html
from functools import cache
from typing import override

from PySide6.QtCore import QCoreApplication, QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QResizeEvent
from PySide6.QtWidgets import (
    QAbstractButton,
    QBoxLayout,
    QFrame,
    QLabel,
    QMenu,
    QProxyStyle,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyleOption,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from stickle.app.fonts import AS_TEXT, alarm_clock_family

TOMORROW_MORNING = -1  # in place of minutes: the morning time, tomorrow
SNOOZES = (5, 10, 30, 60, TOMORROW_MORNING)
# The arrow's part of [Remind me again], wide enough to hit: the styles give it
# 12-15 pixels, too narrow beside a button that acts at once when missed.
ARROW_WIDTH = 24
# The strip's parts by the room it has: all on one row, the time above the
# buttons, or each on a row of its own.
ONE_ROW, TWO_ROWS, EACH_ROW = 1, 2, 3
GAP = 6  # between parts side by side
LEADING = 2  # between rows


class WideArrowStyle(QProxyStyle):
    """The style as it is, with a wider arrow beside a button that has a menu."""

    @override
    def pixelMetric(
        self,
        metric: QStyle.PixelMetric,
        option: QStyleOption | None = None,
        widget: QWidget | None = None,
    ) -> int:
        if metric == QStyle.PixelMetric.PM_MenuButtonIndicator:
            return ARROW_WIDTH
        return super().pixelMetric(metric, option, widget)


@cache
def wide_arrow_style() -> WideArrowStyle:
    """One for every [Remind me again]: a widget does not own the style it is given."""
    return WideArrowStyle()


class SnoozeButton(QToolButton):
    """[Remind me again]: after the usual wait, its arrow offering the others."""

    snoozed = Signal(int)  # minutes, or TOMORROW_MORNING

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.minutes = 10  # the usual wait
        self.full_text = ""
        self.setStyle(wide_arrow_style())
        self.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.clicked.connect(lambda: self.snoozed.emit(self.minutes))
        self.again_menu = QMenu(self)
        self.snooze_actions: dict[int, QAction] = {}
        for minutes in SNOOZES:
            action = self.again_menu.addAction("")
            action.triggered.connect(lambda _=False, minutes=minutes: self.snoozed.emit(minutes))
            self.snooze_actions[minutes] = action
        self.setMenu(self.again_menu)
        self.retranslate()

    def set_minutes(self, minutes: int) -> None:
        self.minutes = minutes
        self.retranslate()

    def retranslate(self) -> None:
        self.full_text = self.tr("Remind me again")  # its words, if shown cut short
        self.setText(self.full_text)
        tip = self.tr("Remind me again: %1").replace("%1", self.snooze_name(self.minutes).lower())
        self.setToolTip(tip)
        self.setAccessibleName(tip)
        for minutes, action in self.snooze_actions.items():
            action.setText(self.snooze_name(minutes))

    def snooze_name(self, minutes: int) -> str:
        if minutes == TOMORROW_MORNING:
            return self.tr("Tomorrow morning")
        if minutes % 60 == 0:
            return self.tr("In %n hour(s)", "", minutes // 60)
        return self.tr("In %n minute(s)", "", minutes)

    @override
    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()
        super().changeEvent(event)


class ReminderBar(QFrame):
    dealt_with = Signal()
    snoozed = Signal(int)  # minutes, or TOMORROW_MORNING

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("reminderBar")
        self.when = ""
        self.time_label = QLabel(self)
        # Why it rings on another day than the one picked (another calendar).
        self.reason_label = QLabel(self)
        self.reason_label.setWordWrap(True)
        self.reason_label.hide()
        self.done_button = QPushButton(self)
        # Enter presses it too, as Space does (a note is not a dialog, where
        # buttons take Enter by themselves).
        self.done_button.setAutoDefault(True)
        self.done_button.clicked.connect(self.dealt_with)
        self.again_button = SnoozeButton(self)
        self.again_button.snoozed.connect(self.snoozed)
        self.snooze_actions = self.again_button.snooze_actions
        self.done_text = ""
        # Its parts' widths with their words whole (see _measure).
        self._natural = (0, 0, 0)
        self.rows = ONE_ROW
        # The time, then the buttons: side by side, or one above the other.
        self._line = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._line.setSpacing(GAP)
        self._line.addWidget(self.time_label, 1)
        self._buttons = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._buttons.setSpacing(GAP)
        for button in (self.done_button, self.again_button):
            self._buttons.addWidget(button, 0, Qt.AlignmentFlag.AlignLeft)
        self._buttons.addStretch(1)  # on a row of their own, they stay as wide as their words
        self._line.addLayout(self._buttons)
        self._outer = QVBoxLayout(self)
        self._outer.setContentsMargins(8, 2, 6, 4)
        self._outer.setSpacing(LEADING)
        self._outer.addLayout(self._line)
        self._outer.addWidget(self.reason_label)
        # Never wider than the note gives it: its rows are fitted to that.
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setTabOrder(self.done_button, self.again_button)
        self.hide()
        self.retranslate()

    def set_colors(self, text: QColor, shade: QColor) -> None:
        """In the note's colours: a faint band of shade, its buttons outlined. Its own
        style sheet (the note has none: one costs every widget under it)."""
        ink = text.name()
        rgb = f"{shade.red()}, {shade.green()}, {shade.blue()}"
        self.setStyleSheet(
            f"ReminderBar {{ background: rgba({rgb}, 0.10); }}"
            f"QLabel {{ color: {ink}; }}"
            "QPushButton, QToolButton {"
            f" color: {ink}; background: rgba({rgb}, 0.08);"
            f" border: 1px solid rgba({rgb}, 0.35); border-radius: 4px; padding: 2px 8px; }}"
            f"QPushButton:hover, QToolButton:hover {{ background: rgba({rgb}, 0.18); }}"
            f"QPushButton:focus, QToolButton:focus {{ border: 2px solid rgba({rgb}, 0.8); }}"
            # Its arrow set apart by a line, room made for it, lit on its own.
            f"QToolButton {{ padding-right: {ARROW_WIDTH + 6}px; }}"
            "QToolButton::menu-button {"
            f" width: {ARROW_WIDTH}px; background: transparent;"
            f" border: none; border-left: 1px solid rgba({rgb}, 0.35);"
            " border-top-right-radius: 4px; border-bottom-right-radius: 4px; }"
            f"QToolButton::menu-button:hover {{ background: rgba({rgb}, 0.22); }}"
        )
        self._measure()  # its padding and borders widen the buttons

    @property
    def snooze_minutes(self) -> int:
        return self.again_button.minutes

    def ring(self, when: str, snooze_minutes: int, reason: str = "") -> None:
        """Shown for a reminder at when (a time as the user reads it); reason:
        why that is not the day picked, if it is not."""
        self.when = when
        self.reason_label.setText(reason)
        self.reason_label.setVisible(bool(reason))
        self.again_button.set_minutes(snooze_minutes)
        self.retranslate()
        self.show()

    def retranslate(self) -> None:
        if not self.when:
            self.time_label.setText("")
        # Asked only with an alarm clock to draw: the asking costs (see stickle.app.fonts).
        elif (family := alarm_clock_family()) is None:
            self.time_label.setText("⏰ " + self.when)
        else:
            # The alarm clock alone in the font that draws it (see stickle.app.fonts).
            mark = f"<span style=\"font-family: '{family}'\">⏰{AS_TEXT}</span>"
            self.time_label.setText(f"{mark} {html.escape(self.when)}")
        name = QCoreApplication.translate("ReminderBar", "Reminder, %1").replace("%1", self.when)
        self.setAccessibleName(name)
        self.time_label.setAccessibleName(name)
        self.done_text = QCoreApplication.translate("ReminderBar", "Done")
        self.done_button.setText(self.done_text)
        self.done_button.setAccessibleName(self.done_text)  # its words in full, cut short or not
        self.done_button.setAccessibleDescription(name)
        self._measure()

    def needed_width(self, rows: int) -> int:
        """How wide it has to be for its parts on that many rows (ONE_ROW,
        TWO_ROWS, EACH_ROW), their words whole."""
        time, done, again = self._natural
        if rows == ONE_ROW:
            parts = time + GAP + done + GAP + again
        elif rows == TWO_ROWS:
            parts = max(time, done + GAP + again)
        else:
            parts = max(time, done, again)
        margins = self._outer.contentsMargins()
        return margins.left() + parts + margins.right()

    def _measure(self) -> None:
        """Its parts' widths with their words whole and on one line, then fitted
        again: their words, font or style changed."""
        self.done_button.setText(self.done_text)
        self.again_button.setText(self.again_button.full_text)
        self.time_label.setWordWrap(False)
        self._natural = (
            self.time_label.sizeHint().width(),
            self.done_button.sizeHint().width(),
            self.again_button.sizeHint().width(),
        )
        self._fit()

    def _fit(self) -> None:
        """Its parts on as few rows as the width it has takes; on a row of their
        own, a button's words cut short and the time wrapped if still too wide."""
        rows = next(
            (rows for rows in (ONE_ROW, TWO_ROWS) if self.needed_width(rows) <= self.width()),
            EACH_ROW,
        )
        if rows != self.rows:
            self.rows = rows
            across, down = QBoxLayout.Direction.LeftToRight, QBoxLayout.Direction.TopToBottom
            self._line.setDirection(across if rows == ONE_ROW else down)
            self._line.setSpacing(GAP if rows == ONE_ROW else LEADING)
            self._line.setStretchFactor(self.time_label, 1 if rows == ONE_ROW else 0)
            self._buttons.setDirection(down if rows == EACH_ROW else across)
            self._buttons.setSpacing(LEADING if rows == EACH_ROW else GAP)
        margins = self._outer.contentsMargins()
        room = self.width() - margins.left() - margins.right()
        if rows != EACH_ROW:
            room = max(room, *self._natural)  # all whole
        time, done, again = self._natural
        self._cut(self.done_button, self.done_text, done, room)
        self._cut(self.again_button, self.again_button.full_text, again, room)
        wrap = time > room
        if self.time_label.wordWrap() != wrap:
            self.time_label.setWordWrap(wrap)

    def _cut(self, button: QAbstractButton, words: str, natural: int, room: int) -> None:
        """Its words, cut short with "…" where the button would be wider than room."""
        if natural <= room:
            shown = words
        else:
            metrics = button.fontMetrics()
            frame = natural - metrics.horizontalAdvance(words)  # padding, borders, arrow
            shown = metrics.elidedText(words, Qt.TextElideMode.ElideRight, max(0, room - frame))
        if button.text() != shown:
            button.setText(shown)
        if button is self.done_button:  # the other's tooltip says it all already
            button.setToolTip(words if shown != words else "")

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit()

    @override
    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()
            # Measured again once [Remind me again] has its new words: the change
            # reaches the buttons after the strip.
            QTimer.singleShot(0, self, self._measure)
        elif event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._measure()
        super().changeEvent(event)
