"""Keeping a window above others on Windows, by its place in the stacking order alone.

Changing Qt's stay-on-top flag on a window that is shown restyles it, and a
see-through window (a note, for its round corners) then lost what was drawn
in it on some systems: a note became its pin icon alone. Moving the window
into or out of the topmost band touches nothing but the order.
"""

import ctypes
import sys
from ctypes import wintypes

assert sys.platform == "win32"  # also tells the type checker the rest is Windows only

HWND_TOP = 0
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x0008

_set_window_pos = ctypes.windll.user32.SetWindowPos
_set_window_pos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wintypes.UINT,
]  # fmt: skip
_set_window_pos.restype = wintypes.BOOL
_get_window_long = ctypes.windll.user32.GetWindowLongW
_get_window_long.argtypes = [wintypes.HWND, ctypes.c_int]
_get_window_long.restype = wintypes.LONG


def set_topmost(window: int, on_top: bool) -> bool:
    """Put a window in the topmost band or take it out; False if Windows refused."""
    after = HWND_TOPMOST if on_top else HWND_NOTOPMOST
    flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
    return bool(_set_window_pos(window, after, 0, 0, 0, 0, flags))


def put_on_top(window: int) -> bool:
    """A window into the topmost band and to the top of it; False if Windows
    refused. Put into the band alone, a window given its owner after it was made
    went right below that owner."""
    flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
    return bool(_set_window_pos(window, HWND_TOPMOST, 0, 0, 0, 0, flags)) and bool(
        _set_window_pos(window, HWND_TOP, 0, 0, 0, 0, flags)
    )


def put_below(window: int, other: int) -> bool:
    """A window outside the topmost band put right below other; False if other
    is in the band (the window is below it already) or Windows refused. Placed
    below a window of the band, it would join the band."""
    if _get_window_long(other, GWL_EXSTYLE) & WS_EX_TOPMOST:
        return False
    flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
    return bool(_set_window_pos(window, other, 0, 0, 0, 0, flags))
