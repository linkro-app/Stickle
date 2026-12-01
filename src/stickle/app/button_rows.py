"""A dialog's row of buttons that Tab goes through as it is laid out."""

from itertools import pairwise
from typing import override

from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QAbstractButton, QDialogButtonBox, QPushButton, QWidget


class ButtonRow(QDialogButtonBox):
    """A QDialogButtonBox whose buttons Tab reaches left to right, as they show.

    Each desktop lays a row out its own way (GNOME and Cinnamon put Cancel or
    Back before the button that acts), while buttons added before the row is in
    its window keep Tab in the order they were added: on those desktops Tab went
    right to left. The order is set whenever the row is shown (a button added
    while it shows, Qt puts in its place in Tab itself)."""

    @override
    def event(self, e: QEvent) -> bool:
        handled = super().event(e)
        if e.type() == QEvent.Type.Show:
            self.follow_layout()
            self.tell_the_default()
        return handled

    def follow_layout(self) -> None:
        """Tab through the buttons in the order they are laid out."""
        buttons = laid_out(self)
        for before, after in pairwise(buttons):
            QWidget.setTabOrder(before, after)

    def tell_the_default(self) -> None:
        """The button made the default before the row was in its dialog, made so
        again: the dialog never learnt of it, and on showing gave Enter to the
        first button Tab reaches, the one at the left of the row (Cancel, Back or
        'I forgot the password' where the desktop puts it first)."""
        for button in self.buttons():
            if isinstance(button, QPushButton) and button.isDefault():
                button.setDefault(False)
                button.setDefault(True)
                return


def laid_out(row: QDialogButtonBox) -> list[QAbstractButton]:
    """The row's buttons, hidden ones too, in the order its layout puts them."""
    layout = row.layout()
    if layout is None:
        return []
    found: list[QAbstractButton] = []
    for index in range(layout.count()):
        item = layout.itemAt(index)
        widget = None if item is None else item.widget()
        if isinstance(widget, QAbstractButton):
            found.append(widget)
    return found
