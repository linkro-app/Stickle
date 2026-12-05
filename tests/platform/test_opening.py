"""What Stickle opens under X11 is handed a startup ID to come forward with.

Whether the window does come forward was seen on Ubuntu (GNOME on Wayland, the
browser already running); here, that every address QDesktopServices is asked to
open reaches the program with the ID in its environment, and nothing after."""

import os
from collections.abc import Iterator

import pytest
from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from pytestqt.qtbot import QtBot

from stickle.platform.linux import opening, x11

STARTUP_ID = "stickle-7-1_TIME4242"


@pytest.fixture
def opened(
    monkeypatch: pytest.MonkeyPatch, qtbot: QtBot
) -> Iterator[list[tuple[str, dict[str, str]]]]:
    """What Qt was asked to open, with the environment it would start the program
    in (nothing is opened); the handler let go of after."""
    seen: list[tuple[str, dict[str, str]]] = []

    def qt_opens(url: QUrl) -> bool:
        handed = {name: os.environ[name] for name in opening.HANDED_OVER if name in os.environ}
        seen.append((url.toString(), handed))
        return True

    monkeypatch.setattr(opening, "qt_opens", qt_opens)
    monkeypatch.setattr(x11, "startup_id", lambda: STARTUP_ID)
    for name in opening.HANDED_OVER:
        monkeypatch.delenv(name, raising=False)
    yield seen
    opening.let_go()


@pytest.mark.parametrize(
    "address",
    [
        "https://example.com/sign-in",
        "http://example.com/",
        "mailto:someone@example.com",
        "file:///tmp",
    ],
)
def test_what_is_opened_is_handed_a_startup_id(
    opened: list[tuple[str, dict[str, str]]], address: str
) -> None:
    assert opening.bring_forward_what_is_opened("xcb", {})
    assert QDesktopServices.openUrl(QUrl(address))
    handed = dict.fromkeys(opening.HANDED_OVER, STARTUP_ID)
    assert opened == [(address, handed)]
    for name in opening.HANDED_OVER:  # used up: not handed to what is started later
        assert name not in os.environ


def test_one_stickle_was_started_with_is_not_handed_on(
    opened: list[tuple[str, dict[str, str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in opening.HANDED_OVER:
        monkeypatch.setenv(name, "from-its-own-start_TIME1")
    monkeypatch.setattr(x11, "startup_id", lambda: None)  # the X server could not be asked
    assert opening.bring_forward_what_is_opened("xcb", {})
    QDesktopServices.openUrl(QUrl("https://example.com/"))
    assert opened == [("https://example.com/", {})]


def test_set_once_and_let_go_of(opened: list[tuple[str, dict[str, str]]]) -> None:
    assert opening.bring_forward_what_is_opened("xcb", {})
    assert opening.bring_forward_what_is_opened("xcb", {})  # again: the same handler
    QDesktopServices.openUrl(QUrl("https://example.com/"))
    assert len(opened) == 1
    opening.let_go()
    QDesktopServices.openUrl(QUrl("https://example.org/"))  # Qt's own way: not here
    assert len(opened) == 1


@pytest.mark.parametrize(
    ("platform", "env"),
    [
        ("wayland", {}),  # Qt hands a token there itself
        ("windows", {}),
        ("offscreen", {}),
        ("xcb", {"FLATPAK_ID": "co.linkro.stickle"}),  # through the portal
        ("xcb", {"SNAP": "/snap/stickle/1"}),
    ],
)
def test_left_as_qt_has_it_elsewhere(
    opened: list[tuple[str, dict[str, str]]], platform: str, env: dict[str, str]
) -> None:
    assert not opening.bring_forward_what_is_opened(platform, env)
    QDesktopServices.openUrl(QUrl("https://example.com/"))  # offscreen: opens nothing
    assert opened == []
