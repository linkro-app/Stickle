"""What Stickle opens comes forward under X11: the browser, the mail program,
the file manager.

A browser already running shows the page in a new tab but leaves its window
where it was: under GNOME on Wayland, Stickle runs on XWayland and nothing it
hands the browser lets it come forward, so it stays behind Stickle's windows.
A launch announced to the X server (the startup notification protocol) gives
it something: the announcement's ID, handed to the program as its activation
token, lets an X11 window manager, and GNOME on Wayland (which takes the one
for the other), bring its window forward.

Qt opens through the desktop's portal where there is one, in a sandbox or not,
and under X11 gives the portal no token. So everything QDesktopServices is
asked to open goes through one handler, which announces a launch and asks the
portal itself, as Qt would but with the ID as the activation token; the portal
hands it to the program as XDG_ACTIVATION_TOKEN and DESKTOP_STARTUP_ID. Where
the portal cannot be asked, Qt opens it, and with no portal it starts xdg-open,
which gets the ID through the environment. Asked again from inside its
handler, QDesktopServices opens in its own way instead of calling the handler
once more.

Brought forward, the program still went under Stickle's windows kept above the
others (one called up from the tray, say, and the dialogs it opened), and
taken out of the top only once the keyboard had gone to it, they were put back
over it (GNOME): they are taken out of the top first, by what the application
hands over to be done before anything is opened.

In a sandbox (Flatpak, Snap) nothing changes.
"""

import os
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from typing import Any, cast

from jeepney import DBusAddress, MessageType, new_method_call
from jeepney.io.blocking import DBusConnection, open_dbus_connection
from PySide6.QtCore import QObject, QUrl, Slot
from PySide6.QtGui import QDesktopServices, QGuiApplication, QWindow

from stickle.platform.linux import x11

SCHEMES = ("http", "https", "mailto", "file")
HANDED_OVER = ("DESKTOP_STARTUP_ID", "XDG_ACTIVATION_TOKEN")
OPEN_URI = DBusAddress(
    "/org/freedesktop/portal/desktop",
    bus_name="org.freedesktop.portal.Desktop",
    interface="org.freedesktop.portal.OpenURI",
)
PORTAL_WAIT_S = 5.0  # it answers at once: the program is started after


def portal_opens(
    url: QUrl, startup_id: str, parent_window: str = "", connection: DBusConnection | None = None
) -> bool:
    """Opened by the desktop's portal, asked as Qt asks it, with the startup ID
    as the activation token: a local file or folder handed over open (OpenFile),
    any other address as it is (OpenURI). False: there is no portal, it could
    not be asked or it said no, and nothing was opened. parent_window:
    "x11:<window id in hex>" or ""."""
    options: dict[str, tuple[str, Any]] = {"activation_token": ("s", startup_id)}
    try:
        bus = connection or open_dbus_connection(bus="SESSION", enable_fds=True)
    except OSError, ValueError, KeyError:  # no session bus
        return False
    try:
        if url.isLocalFile():
            try:
                handed = os.open(url.toLocalFile(), os.O_RDONLY)
            except OSError:
                return False
            try:
                call = new_method_call(
                    OPEN_URI, "OpenFile", "sha{sv}", (parent_window, handed, options)
                )
                reply = bus.send_and_get_reply(call, timeout=PORTAL_WAIT_S)
            finally:
                os.close(handed)  # the portal has its own copy, passed with the call
        else:
            call = new_method_call(
                OPEN_URI, "OpenURI", "ssa{sv}", (parent_window, url.toString(), options)
            )
            reply = bus.send_and_get_reply(call, timeout=PORTAL_WAIT_S)
    except OSError, ValueError:  # the bus gone, or no answer in time (TimeoutError)
        return False
    finally:
        if connection is None:
            bus.close()
    return reply.header.message_type == MessageType.method_return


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


def _parent_window() -> str:
    """The window the portal's own dialogs (a choice of program) are to belong to."""
    window = cast(QWindow | None, QGuiApplication.focusWindow())  # None: none has the keyboard
    return f"x11:{int(window.winId()):x}" if window is not None else ""


class _Opener(QObject):
    def __init__(self, before: Callable[[], None]) -> None:
        super().__init__()
        self._before = before

    @Slot(QUrl)
    def open(self, url: QUrl) -> None:
        # Stickle's windows kept above the others first, ahead of the launch
        # (the window manager weighs the ID's time against what came before).
        self._before()
        startup_id = x11.startup_id()
        if startup_id is not None and portal_opens(url, startup_id, _parent_window()):
            return
        with handed_over(startup_id):
            qt_opens(url)


_opener: list[_Opener] = []  # the one handler, while it is set


def wanted(platform: str, env: Mapping[str, str]) -> bool:
    """Qt on X11, outside a sandbox."""
    return platform == "xcb" and not env.get("FLATPAK_ID") and not env.get("SNAP")


def bring_forward_what_is_opened(
    platform: str, env: Mapping[str, str], before: Callable[[], None]
) -> bool:
    """From now on, what Stickle opens is opened through the handler, if it is of
    use here (platform: Qt's, env: Stickle's environment); whether it is. before:
    done each time before anything is opened, Stickle's windows taken out of the
    top. To be let go of before the application ends (let_go)."""
    if _opener:
        return True
    if not wanted(platform, env):
        return False
    _opener.append(_Opener(before))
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
