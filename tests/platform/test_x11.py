"""Keeping notes out of the taskbar under X11, and announcing a launch.

What the window manager makes of it was checked against Mutter on Xvfb (the
announcement on Ubuntu's GNOME on Wayland); here, only what is sent, and that a
missing X server costs nothing but the effect.
"""

import ctypes
import logging
from typing import Any

import pytest

from stickle.platform.linux import x11


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(x11, "_xcb", None)
    monkeypatch.setattr(x11, "_unavailable", False)


def test_without_an_x_server_nothing_fails_and_it_is_tried_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    attempts: list[int] = []

    def no_server() -> x11._Xcb:  # pyright: ignore[reportPrivateUsage]
        attempts.append(1)
        raise OSError("cannot connect to the X server")

    monkeypatch.setattr(x11, "_Xcb", no_server)

    with caplog.at_level(logging.WARNING):
        x11.keep_off_taskbar(0x400001, mapped=False)
        x11.keep_off_taskbar(0x400001, mapped=True)

    assert attempts == [1]
    assert "cannot reach the X server" in caplog.text


def test_activating_without_an_x_server_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_server() -> x11._Xcb:  # pyright: ignore[reportPrivateUsage]
        raise OSError("cannot connect to the X server")

    monkeypatch.setattr(x11, "_Xcb", no_server)

    x11.activate(0x400001)  # no exception


def test_activation_is_asked_for_as_a_taskbar_would(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[int, int, list[int]]] = []

    def atom(name: bytes) -> int:
        return 500 if name == b"_NET_ACTIVE_WINDOW" else 0

    def send(window: int, kind: int, data: list[int]) -> None:
        sent.append((window, kind, data))

    server = x11._Xcb.__new__(x11._Xcb)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(server, "_atom", atom)
    monkeypatch.setattr(server, "_send", send)
    monkeypatch.setattr(x11, "_xcb", server)

    x11.activate(0x400001)

    assert sent == [(0x400001, 500, [x11.SOURCE_PAGER, 0, 0, 0, 0])]


class FakeServer:
    def __init__(self, states: list[int]) -> None:
        self.state = 300
        self.skip = [301, 302]
        self.states = {0x400001: states}
        self.asked: list[list[int]] = []

    def atoms(self, window: int, prop: int) -> list[int]:
        assert prop == self.state
        return list(self.states.get(window, []))

    def set_atoms(self, window: int, prop: int, atoms: list[int]) -> None:
        self.states[window] = atoms

    def ask_window_manager(self, window: int, atoms: list[int]) -> None:
        self.asked.append(atoms)


def test_before_mapping_the_states_are_added_to_those_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = FakeServer(states=[299])
    monkeypatch.setattr(x11, "_xcb", server)

    x11.keep_off_taskbar(0x400001, mapped=False)

    assert server.states[0x400001] == [299, 301, 302]
    assert server.asked == []


def test_once_mapped_the_window_manager_is_asked_for_what_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = FakeServer(states=[301])
    monkeypatch.setattr(x11, "_xcb", server)

    x11.keep_off_taskbar(0x400001, mapped=True)

    assert server.asked == [[302]]
    assert server.states[0x400001] == [301]  # a mapped window's state is the WM's


def test_nothing_is_sent_when_the_states_are_there(monkeypatch: pytest.MonkeyPatch) -> None:
    server = FakeServer(states=[302, 301])
    monkeypatch.setattr(x11, "_xcb", server)

    x11.keep_off_taskbar(0x400001, mapped=True)
    x11.keep_off_taskbar(0x400001, mapped=False)

    assert server.asked == []
    assert server.states[0x400001] == [302, 301]


class Recording:
    """libxcb as the calls made to it: what each returns, None (no reply)."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> object:
        def call(*_args: object) -> None:
            self.calls.append(name)

        return call


def test_the_state_written_before_mapping_is_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    # Qt reads the state on its own connection as it maps the window, and writes
    # it back merged: read before the server had these, they were lost.
    server = x11._Xcb.__new__(x11._Xcb)  # pyright: ignore[reportPrivateUsage]
    library = Recording()
    monkeypatch.setattr(server, "_xcb", library, raising=False)
    monkeypatch.setattr(server, "_connection", None, raising=False)

    server.set_atoms(0x400001, 300, [301, 302])

    assert library.calls == [
        "xcb_change_property",
        "xcb_flush",
        "xcb_get_property",
        "xcb_get_property_reply",  # answered: the change before it was handled
    ]


def test_states_asked_for_only_once_mapped_are_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    server = FakeServer(states=[301])
    monkeypatch.setattr(x11, "_xcb", server)

    with caplog.at_level(logging.INFO):
        x11.keep_off_taskbar(0x400001, mapped=True)
        x11.keep_off_taskbar(0x400001, mapped=False)  # before mapping: as it should be

    assert caplog.text.count("only once mapped") == 1


# Announcing a launch: the startup ID handed to what Stickle opens


STARTUP_ID = "stickle-7-1_TIME4242"


def test_a_launch_is_announced_in_pieces_of_twenty_bytes_ending_in_a_nul() -> None:
    pieces = x11.startup_pieces(STARTUP_ID, screen=0)
    message = b"".join(pieces)
    assert all(len(piece) == x11.STARTUP_PIECE for piece in pieces)
    said = b'new: ID="stickle-7-1_TIME4242" NAME="xdg-open" SCREEN=0'
    assert message.startswith(said + b"\0")
    assert message[len(said) :] == b"\0" * (len(message) - len(said))


def test_a_message_filling_its_last_piece_gets_one_more_for_the_nul() -> None:
    said = len('new: ID="" NAME="xdg-open" SCREEN=1')
    exact = "x" * (3 * x11.STARTUP_PIECE - said)  # the text alone fills three pieces
    pieces = x11.startup_pieces(exact, screen=1)
    assert len(pieces) == 4 and pieces[3] == b"\0" * x11.STARTUP_PIECE


def test_the_startup_id_carries_the_server_time_and_is_announced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    announced: list[str] = []
    server = x11._Xcb.__new__(x11._Xcb)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(server, "now", lambda: 4242, raising=False)
    monkeypatch.setattr(server, "announce_startup", announced.append, raising=False)
    monkeypatch.setattr(x11, "_xcb", server)

    first, second = x11.startup_id(), x11.startup_id()

    assert first is not None and second is not None
    assert first.startswith("stickle-") and first.endswith("_TIME4242")
    assert first != second  # each launch its own
    assert announced == [first, second]


def test_without_an_x_server_there_is_no_startup_id(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_server() -> x11._Xcb:  # pyright: ignore[reportPrivateUsage]
        raise OSError("cannot connect to the X server")

    monkeypatch.setattr(x11, "_Xcb", no_server)

    assert x11.startup_id() is None


def test_a_server_that_does_not_tell_the_time_gives_no_startup_id(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    announced: list[str] = []

    def no_time() -> int:
        raise OSError("the X server did not answer")

    server = x11._Xcb.__new__(x11._Xcb)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(server, "now", no_time, raising=False)
    monkeypatch.setattr(server, "announce_startup", announced.append, raising=False)
    monkeypatch.setattr(x11, "_xcb", server)

    with caplog.at_level(logging.WARNING):
        assert x11.startup_id() is None

    assert announced == []
    assert "no startup ID" in caplog.text


class Library:
    """libxcb as far as the time and the announcement go: the events it has for
    the connection, the messages sent through it."""

    def __init__(self, events: list[tuple[int, int, int]]) -> None:
        self.events = [  # (type, window, time)
            ctypes.pointer(x11._PropertyNotify(kind, 0, 0, window, 0, at))  # pyright: ignore[reportPrivateUsage]
            for kind, window, at in events
        ]
        self.created: list[int] = []
        self.sent: list[tuple[int, int, int, int, bytes]] = []  # to, mask, from, type, data

    def xcb_generate_id(self, _connection: object) -> int:
        return 0x600001

    def xcb_create_window(self, _connection: object, *args: object) -> None:
        self.created.append(int(args[1]))  # type: ignore[call-overload]

    def xcb_change_property(self, *_args: object) -> None:
        pass

    def xcb_flush(self, _connection: object) -> None:
        pass

    def xcb_poll_for_event(self, _connection: object) -> object:
        return self.events.pop(0) if self.events else None

    def xcb_send_event(
        self, _connection: object, _propagate: int, to: int, mask: int, event: Any
    ) -> None:
        message: x11._ClientMessage8 = event._obj  # pyright: ignore[reportPrivateUsage]  # what byref was given
        self.sent.append((to, mask, int(message.window), int(message.type), bytes(message.data)))


def let_go(_pointer: object) -> None:
    pass


def a_server(monkeypatch: pytest.MonkeyPatch, library: Library) -> x11._Xcb:  # pyright: ignore[reportPrivateUsage]
    server = x11._Xcb.__new__(x11._Xcb)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(server, "_xcb", library, raising=False)
    monkeypatch.setattr(server, "_connection", None, raising=False)
    monkeypatch.setattr(server, "_free", let_go, raising=False)
    monkeypatch.setattr(server, "_window", 0, raising=False)
    monkeypatch.setattr(server, "screen", 0, raising=False)
    monkeypatch.setattr(server, "root", 0x100, raising=False)
    names = {b"_STICKLE_TIME": 400, b"_NET_STARTUP_INFO_BEGIN": 401, b"_NET_STARTUP_INFO": 402}
    monkeypatch.setattr(server, "_atom", names.__getitem__, raising=False)
    return server


def test_the_time_is_that_of_the_notice_of_our_own_window(monkeypatch: pytest.MonkeyPatch) -> None:
    library = Library(
        events=[
            (0, 0, 0),  # an error left over from an earlier request
            (x11.PROPERTY_NOTIFY, 0x400009, 7),  # not our window
            (x11.PROPERTY_NOTIFY | 0x80, 0x600001, 4242),  # ours (sent-event bit and all)
        ]
    )
    server = a_server(monkeypatch, library)

    assert server.now() == 4242
    assert library.created == [0x600001]  # one window, made once
    notice = x11._PropertyNotify(x11.PROPERTY_NOTIFY, 0, 0, 0x600001, 0, 5000)  # pyright: ignore[reportPrivateUsage]
    library.events = [ctypes.pointer(notice)]
    assert server.now() == 5000
    assert library.created == [0x600001]


def test_no_notice_in_time_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(x11, "NOW_WAIT_S", 0.05)
    server = a_server(monkeypatch, Library(events=[]))

    with pytest.raises(OSError):
        server.now()


def test_the_announcement_goes_to_the_root_the_first_piece_marked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = Library(events=[])
    server = a_server(monkeypatch, library)

    server.announce_startup(STARTUP_ID)

    pieces = x11.startup_pieces(STARTUP_ID, screen=0)
    assert library.sent == [
        (0x100, x11.PROPERTY_CHANGE, 0x600001, 401 if at == 0 else 402, piece)
        for at, piece in enumerate(pieces)
    ]
