"""What Stickle opens under X11 is handed a startup ID to come forward with.

Whether the window does come forward was seen on Ubuntu (GNOME on Wayland, the
browser already running); here, that every address QDesktopServices is asked to
open goes to the desktop's portal with the ID as its activation token, or, the
portal not there, to Qt with the ID in the environment, and nothing after;
Stickle's windows taken out of the top first."""

import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from jeepney import HeaderFields, Message, new_error, new_method_return
from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from pytestqt.qtbot import QtBot

from stickle.platform.linux import opening, x11

STARTUP_ID = "stickle-7-1_TIME4242"


@dataclass
class Opened:
    """What the portal and Qt were asked to open (nothing is opened)."""

    portal_answers: bool = True
    portal: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])  # address, ID
    qt: list[tuple[str, dict[str, str]]] = field(  # address, the environment handed
        default_factory=list[tuple[str, dict[str, str]]]
    )
    steps: list[str] = field(default_factory=list[str])  # in the order done

    def before(self) -> None:
        """Stands for Stickle's windows taken out of the top."""
        self.steps.append("windows let go of")


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch, qtbot: QtBot) -> Iterator[Opened]:
    """The portal and Qt stood in for; the handler let go of after."""
    seen = Opened()

    def portal_opens(url: QUrl, startup_id: str, parent_window: str = "") -> bool:
        seen.portal.append((url.toString(), startup_id))
        seen.steps.append("portal")
        return seen.portal_answers

    def qt_opens(url: QUrl) -> bool:
        handed = {name: os.environ[name] for name in opening.HANDED_OVER if name in os.environ}
        seen.qt.append((url.toString(), handed))
        seen.steps.append("qt")
        return True

    def startup_id() -> str:
        seen.steps.append("launch announced")
        return STARTUP_ID

    monkeypatch.setattr(opening, "portal_opens", portal_opens)
    monkeypatch.setattr(opening, "qt_opens", qt_opens)
    monkeypatch.setattr(x11, "startup_id", startup_id)
    for name in opening.HANDED_OVER:
        monkeypatch.delenv(name, raising=False)
    yield seen
    opening.let_go()


ADDRESSES = [
    "https://example.com/sign-in",
    "http://example.com/",
    "mailto:someone@example.com",
    "file:///tmp",
]


@pytest.mark.parametrize("address", ADDRESSES)
def test_what_is_opened_goes_to_the_portal_with_a_startup_id(opened: Opened, address: str) -> None:
    assert opening.bring_forward_what_is_opened("xcb", {}, opened.before)
    assert QDesktopServices.openUrl(QUrl(address))
    assert opened.portal == [(address, STARTUP_ID)]
    assert opened.qt == []


@pytest.mark.parametrize("address", ADDRESSES)
def test_without_the_portal_qt_opens_it_with_the_startup_id_handed_over(
    opened: Opened, address: str
) -> None:
    opened.portal_answers = False
    assert opening.bring_forward_what_is_opened("xcb", {}, opened.before)
    assert QDesktopServices.openUrl(QUrl(address))
    handed = dict.fromkeys(opening.HANDED_OVER, STARTUP_ID)
    assert opened.qt == [(address, handed)]
    for name in opening.HANDED_OVER:  # used up: not handed to what is started later
        assert name not in os.environ


def test_one_stickle_was_started_with_is_not_handed_on(
    opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in opening.HANDED_OVER:
        monkeypatch.setenv(name, "from-its-own-start_TIME1")
    monkeypatch.setattr(x11, "startup_id", lambda: None)  # the X server could not be asked
    assert opening.bring_forward_what_is_opened("xcb", {}, opened.before)
    QDesktopServices.openUrl(QUrl("https://example.com/"))
    assert opened.portal == []  # nothing to hand it: Qt asks it as it would
    assert opened.qt == [("https://example.com/", {})]


def test_stickles_windows_are_taken_out_of_the_top_before_anything_is_opened(
    opened: Opened,
) -> None:
    # The browser brought forward came up under the windows called up from
    # the tray; first, and before the launch is announced: the window manager
    # weighs the ID's time against what came before.
    assert opening.bring_forward_what_is_opened("xcb", {}, opened.before)
    QDesktopServices.openUrl(QUrl("https://example.com/"))
    assert opened.steps == ["windows let go of", "launch announced", "portal"]

    opened.steps.clear()
    opened.portal_answers = False
    QDesktopServices.openUrl(QUrl("file:///tmp"))
    assert opened.steps == ["windows let go of", "launch announced", "portal", "qt"]


def test_set_once_and_let_go_of(opened: Opened) -> None:
    assert opening.bring_forward_what_is_opened("xcb", {}, opened.before)
    assert opening.bring_forward_what_is_opened("xcb", {}, opened.before)  # again: the same handler
    QDesktopServices.openUrl(QUrl("https://example.com/"))
    assert len(opened.portal) == 1
    opening.let_go()
    QDesktopServices.openUrl(QUrl("https://example.org/"))  # Qt's own way: not here
    assert len(opened.portal) == 1


@pytest.mark.parametrize(
    ("platform", "env"),
    [
        ("wayland", {}),  # Qt hands a token there itself
        ("windows", {}),
        ("offscreen", {}),
        ("xcb", {"FLATPAK_ID": "co.linkro.stickle"}),
        ("xcb", {"SNAP": "/snap/stickle/1"}),
    ],
)
def test_left_as_qt_has_it_elsewhere(opened: Opened, platform: str, env: dict[str, str]) -> None:
    assert not opening.bring_forward_what_is_opened(platform, env, opened.before)
    QDesktopServices.openUrl(QUrl("https://example.com/"))  # offscreen: opens nothing
    assert opened.portal == []
    assert opened.qt == []
    assert opened.steps == []  # the windows left as they are too


class Bus:
    """The session bus as far as one call to the portal goes."""

    def __init__(self, answer: str) -> None:
        self.answer = answer  # opened, refused, silent
        self.calls: list[Message] = []
        self.read: list[bytes] = []  # what the file handed over holds, as the portal reads it
        self.closed = False

    def send_and_get_reply(self, message: Message, *, timeout: float | None = None) -> Message:
        fds: list[int] = []
        message.serialise(serial=3, fds=fds)  # as the real connection does: types checked
        self.calls.append(message)
        for handed in fds:
            self.read.append(os.read(handed, 100))
        if self.answer == "silent":
            raise TimeoutError
        if self.answer == "refused":
            return new_error(message, "org.freedesktop.DBus.Error.ServiceUnknown")
        reply = new_method_return(message, "o", ("/org/freedesktop/portal/desktop/request/1",))
        reply.header.fields[HeaderFields.reply_serial] = 3
        return reply

    def close(self) -> None:
        self.closed = True


def test_an_address_is_asked_of_the_portal_with_the_id_as_activation_token() -> None:
    bus = Bus("opened")
    url = QUrl("https://stickle.linkro.co/en/guide/sync")
    assert opening.portal_opens(url, STARTUP_ID, "x11:4a00007", bus)  # pyright: ignore[reportArgumentType]
    [call] = bus.calls
    assert call.header.fields[HeaderFields.destination] == "org.freedesktop.portal.Desktop"
    assert call.header.fields[HeaderFields.interface] == "org.freedesktop.portal.OpenURI"
    assert call.header.fields[HeaderFields.member] == "OpenURI"
    assert call.body == (
        "x11:4a00007",
        "https://stickle.linkro.co/en/guide/sync",
        {"activation_token": ("s", STARTUP_ID)},
    )
    assert not bus.closed  # not its own: left open


def test_a_local_file_is_handed_to_the_portal_open(tmp_path: Path) -> None:
    notices = tmp_path / "notices.txt"
    notices.write_bytes(b"third-party notices")
    bus = Bus("opened")
    assert opening.portal_opens(QUrl.fromLocalFile(str(notices)), STARTUP_ID, "", bus)  # pyright: ignore[reportArgumentType]
    [call] = bus.calls
    assert call.header.fields[HeaderFields.member] == "OpenFile"
    assert call.body[0] == ""
    assert call.body[2] == {"activation_token": ("s", STARTUP_ID)}
    assert bus.read == [b"third-party notices"]  # the file itself went with the call
    with pytest.raises(OSError):  # and ours was closed after
        os.fstat(call.body[1])


def test_a_missing_file_is_not_asked_for(tmp_path: Path) -> None:
    bus = Bus("opened")
    gone = QUrl.fromLocalFile(str(tmp_path / "gone"))
    assert not opening.portal_opens(gone, STARTUP_ID, "", bus)  # pyright: ignore[reportArgumentType]
    assert bus.calls == []


@pytest.mark.parametrize("answer", ["refused", "silent"])
def test_no_portal_or_no_answer_is_not_opened(answer: str) -> None:
    bus = Bus(answer)
    assert not opening.portal_opens(QUrl("https://example.com/"), STARTUP_ID, "", bus)  # pyright: ignore[reportArgumentType]
    assert len(bus.calls) == 1
