"""What Stickle opens comes forward under X11: the browser, the mail program,
the file manager.

A browser already running shows the page in a new tab but leaves its window
where it was: under GNOME on Wayland, Stickle runs on XWayland and Qt hands the
browser nothing to come forward with, so it stays behind Stickle's windows. A
launch announced to the X server (the startup notification protocol) gives it
something: the announcement's ID, handed to the program as DESKTOP_STARTUP_ID
and XDG_ACTIVATION_TOKEN, lets an X11 window manager, and GNOME on Wayland
(which takes the one for the other), bring its window forward.

So everything QDesktopServices is asked to open goes through one handler, which
announces a launch and has Qt open it with the ID in the environment, as Qt
itself does on Wayland. Asked again from inside its handler, QDesktopServices
opens in its own way instead of calling the handler once more.

In a sandbox (Flatpak, Snap) Qt opens through the desktop's portal, which does
not see this environment; there nothing changes.
"""

import os
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager

from PySide6.QtCore import QObject, QUrl, Slot
from PySide6.QtGui import QDesktopServices

from stickle.platform.linux import x11

SCHEMES = ("http", "https", "mailto", "file")
HANDED_OVER = ("DESKTOP_STARTUP_ID", "XDG_ACTIVATION_TOKEN")


def _qt_opens(url: QUrl) -> bool:
    return QDesktopServices.openUrl(url)


qt_opens: Callable[[QUrl], bool] = _qt_opens  # replaced in tests: it would open the address


@contextmanager
def handed_over(startup_id: str | None) -> Generator[None]:
    """The startup ID in the environment of what is started meanwhile, and none
    after (it is used up). Never one Stickle was itself started with: used up too."""
    for name in HANDED_OVER:
        if startup_id is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = startup_id
    try:
        yield
    finally:
        for name in HANDED_OVER:
            os.environ.pop(name, None)


class _Opener(QObject):
    @Slot(QUrl)
    def open(self, url: QUrl) -> None:
        with handed_over(x11.startup_id()):
            qt_opens(url)


_opener: list[_Opener] = []  # the one handler, while it is set


def wanted(platform: str, env: Mapping[str, str]) -> bool:
    """Qt on X11, outside a sandbox."""
    return platform == "xcb" and not env.get("FLATPAK_ID") and not env.get("SNAP")


def bring_forward_what_is_opened(platform: str, env: Mapping[str, str]) -> bool:
    """From now on, what Stickle opens is opened through the handler, if it is of
    use here (platform: Qt's, env: Stickle's environment); whether it is. To be
    let go of before the application ends (let_go)."""
    if _opener:
        return True
    if not wanted(platform, env):
        return False
    _opener.append(_Opener())
    for scheme in SCHEMES:
        # The slot by its name as text: its stubs say bytes, which PySide turns down.
        QDesktopServices.setUrlHandler(scheme, _opener[0], "open")  # pyright: ignore[reportArgumentType]
    return True


def let_go() -> None:
    """Opened as Qt opens by itself again. The handler is unset before it goes:
    Qt keeps no hold on it, and crashes on one that is gone."""
    if not _opener:
        return
    for scheme in SCHEMES:
        QDesktopServices.unsetUrlHandler(scheme)
    _opener.clear()
