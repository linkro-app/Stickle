"""Turning sync on, in its window, against a WebDAV server of the test's own: from
the first step to the first round, and every way it can stop on the way. Nothing
is kept before the Stickle folder is made or opened, and a password goes only to
a server the user chose to trust."""

import dataclasses
import gc
import shutil
import ssl
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import apsw
import pytest
import trustme
from PySide6.QtCore import QCoreApplication, QEvent, QLocale, QObject, Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QWidget
from pytestqt.qtbot import QtBot
from real_server import account, account_given, another_way_in, folder_of_its_own
from shiboken6 import Shiboken
from webdav_server import HOST, Server, self_signed, webdav

from stickle.app import background, turn_on_sync
from stickle.app.application import connect_sync, replace_sync, start_sync
from stickle.app.background import Job
from stickle.app.i18n import Translations
from stickle.app.note_window import NoteWindow
from stickle.app.notes import NoteManager
from stickle.app.recovery_key_dialog import EnterRecoveryKeyDialog, RecoveryKeyDialog, RecoveryKeys
from stickle.app.settings_window import SettingsWindow
from stickle.app.support import site_language
from stickle.app.sync_setup import SyncGuideLine, SyncSetup
from stickle.app.sync_stopped import SyncStopped
from stickle.app.syncing import Ended, Syncing, look_first
from stickle.app.turn_on_sync import WIDTH, TurnOnSync, shown_fingerprint
from stickle.core.clock import Clocks
from stickle.crypto import master, recovery
from stickle.crypto.recovery import RecoveryKeyTypoError, WrongRecoveryKeyError
from stickle.crypto.sealed import SealedSlot, make_sealed_slot
from stickle.crypto.vault_keys import MASTER_PASSWORD, RECOVERY_KEY
from stickle.data import sync_connection, sync_state
from stickle.data.backups import backups
from stickle.data.colors import ColorRepository
from stickle.data.database import open_database
from stickle.data.labels import LabelRepository
from stickle.data.layouts import LayoutRepository
from stickle.data.notes import NoteRepository
from stickle.data.schema import open_store
from stickle.data.settings import Settings
from stickle.data.sync_connection import WEBDAV, Login
from stickle.data.versions import VersionRepository
from stickle.sync.engine import GETTING, PUTTING, FirstLook, Report
from stickle.sync.format import (
    NOTES,
    VAULT_FILE,
    VaultInfo,
    item_path,
    json_bytes,
    read_vault_file,
    vault_file,
)
from stickle.sync.outcome import Outcome, Stopped
from stickle.sync.targets import webdav as webdav_target
from stickle.sync.targets.webdav import WebDav, parse_address
from stickle.sync.vault import Vault, join, make

PASSWORD = "correct horse battery staple"
SPARE = "a spare password"
RECOVERY = recovery.generate()
DATABASE_KEY = bytes([7]) * 32
PAIRS = {
    RECOVERY_KEY: recovery.make_recovery_slot(DATABASE_KEY, RECOVERY, "2026-11-09T00:00:00Z"),
    MASTER_PASSWORD: make_sealed_slot(DATABASE_KEY, SPARE, 1, 8192, master.SLOT, None),
}
DB_KEY = bytes([9]) * 32
VAULT_ID = "0a1b2c3d-1111-4222-8333-444455556677"
MS = 20_000


@pytest.fixture(autouse=True)
def windows_deleted() -> Iterator[None]:
    yield
    for window in QApplication.topLevelWidgets():
        if isinstance(window, TurnOnSync) and window.isVisible():
            window.reject()  # one going on again, left open
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    gc.enable()
    gc.collect()  # here, and not on some thread of the next tests' servers


@pytest.fixture
def share(tmp_path: Path) -> Path:
    root = tmp_path / "dav"
    (root / "share").mkdir(parents=True)
    return root


class FakeSyncing(QObject):
    moving = Signal(str, int, int)
    round_shown = Signal(object)


@dataclass
class Keys:
    """A recovery key as the window finds it."""

    there: bool = True
    old: bool = False
    held: bool = True
    made: int = 0
    typed: str | None = None

    def exists(self) -> bool:
        return self.there

    def is_old(self) -> bool:
        return self.old

    def was_kept(self) -> bool:
        return self.held

    def make(self) -> str:
        self.made += 1
        self.there, self.old, self.held = True, False, False
        return RECOVERY

    def kept(self) -> None:
        self.held = True

    def type_in(self, typed: str) -> None:
        if typed == "typo":
            raise RecoveryKeyTypoError("not as written")
        if typed != RECOVERY:
            raise WrongRecoveryKeyError("not this one")
        self.typed, self.old, self.held = typed, False, True

    def keys(self) -> RecoveryKeys:
        return RecoveryKeys(
            exists=self.exists,
            make=self.make,
            kept=self.kept,
            was_kept=self.was_kept,
            is_old=self.is_old,
            upgrade=self.type_in,
            confirm=self.type_in,
        )


@dataclass
class Bench:
    window: TurnOnSync
    qtbot: QtBot
    logins: list[tuple[Login, bool]]
    syncing: FakeSyncing

    def page(self, page: QWidget) -> None:
        self.qtbot.waitUntil(lambda: self.window.pages.current() is page, timeout=MS)

    def idle(self) -> None:
        self.qtbot.waitUntil(lambda: self.window.back_button.isEnabled(), timeout=MS)

    def press(self) -> None:
        assert self.window.next_button.isEnabled()
        self.window.next_button.click()

    def to_server_page(self) -> None:
        self.press()
        self.press()
        assert self.window.pages.current() is self.window.server_page

    def fill(self, address: str, password: str = PASSWORD, user: str = "stickle") -> None:
        self.window.address.setText(address)
        self.window.user.setText(user)
        self.window.password.setText(password)

    def connect(self, address: str, password: str = PASSWORD) -> None:
        self.to_server_page()
        self.fill(address, password)
        self.press()

    def said(self) -> str:
        return self.window.message.text()


@dataclass
class Looking:
    """What merging would make, as the app would find it (off the app's thread),
    and keeping only the cloud's notes."""

    answers: list[FirstLook | None]
    moves: list[tuple[str, int, int]] = field(default_factory=list[tuple[str, int, int]])
    hold: threading.Event | None = None  # the download goes on until this is set
    asked: list[Login] = field(default_factory=list[Login])
    cloud_only: list[Login] = field(default_factory=list[Login])
    no_backup: bool = False
    dropped: int = 0  # times what was fetched for it was let go of

    def look(
        self,
        login: Login,
        moving: Callable[[str, int, int], None],
        _renewed: Callable[[str], None],
    ) -> FirstLook | None:
        self.asked.append(login)
        for move in self.moves:
            moving(*move)
        if self.hold is not None:
            self.hold.wait(MS / 1000)
        return self.answers.pop(0)


@pytest.fixture
def keys() -> Keys:
    return Keys()


@pytest.fixture
def bench(qtbot: QtBot, keys: Keys) -> Bench:
    return make_bench(qtbot, keys)


def make_bench(
    qtbot: QtBot,
    keys: Keys,
    connect: Callable[[Login, bool], object] | None = None,
    sealed_for: Mapping[str, SealedSlot] = PAIRS,
    looking: Looking | None = None,
    notes_here: int = 3,
    again: Login | None = None,
    signed_out: bool = False,
) -> Bench:
    syncing = FakeSyncing()
    logins: list[tuple[Login, bool]] = []

    def connected(login: Login, joining: bool) -> Syncing:
        logins.append((login, joining))
        if connect is not None:
            connect(login, joining)
        return cast(Syncing, syncing)

    def cloud_only(login: Login) -> Syncing:
        assert looking is not None
        if looking.no_backup:
            raise OSError("the disk is full")
        looking.cloud_only.append(login)
        return cast(Syncing, syncing)

    setup = SyncSetup(
        lambda: None,
        keys.keys(),
        lambda: notes_here,
        lambda: sealed_for,
        connected,
        lambda _left: None,
        None if looking is None else looking.look,
        None if looking is None else cloud_only,
        dropped=lambda: dropped(looking),
    )
    window = TurnOnSync(setup, None, again, signed_out)
    if again is None:  # else it may close by itself, and goes once closed
        qtbot.addWidget(window)
    window.show()
    return Bench(window, qtbot, logins, syncing)


def dropped(looking: Looking | None) -> None:
    if looking is not None:
        looking.dropped += 1


def on_server(server: Server, place: str = "share") -> str:
    return f"http://{HOST}:{server.port}/{place}"


def target_of(server: Server, password: str = PASSWORD) -> WebDav:
    return WebDav(parse_address(on_server(server)), "stickle", password)


# Where it is turned on


def settings_with(qtbot: QtBot, setup: SyncSetup | None) -> SettingsWindow:
    window = SettingsWindow(NoteManager(), Translations(), sync_setup=setup)
    qtbot.addWidget(window)
    window.show()
    window.tabs.setCurrentWidget(window.connections_page)
    return window


def test_turning_on_is_offered_until_it_is_on(
    qtbot: QtBot, keys: Keys, monkeypatch: pytest.MonkeyPatch
) -> None:
    on: list[Syncing | None] = [None]

    class NoPanel(QWidget):
        disconnected = Signal()
        review = Signal()

        def __init__(self, syncing: Syncing, _gone: object, parent: QWidget) -> None:
            super().__init__(parent)
            self.syncing = syncing

        def tab_order(self) -> list[QWidget]:
            return []

        def connects_to(self, _update_check: bool) -> str:
            return ""

    def connect(_login: Login, _joining: bool) -> Syncing:
        raise AssertionError("not connected in this test")

    monkeypatch.setattr("stickle.app.sync_panel.SyncPanel", NoPanel)
    window = settings_with(
        qtbot,
        SyncSetup(
            lambda: on[0], keys.keys(), lambda: 3, lambda: PAIRS, connect, lambda _left: None
        ),
    )
    assert window.turn_on_sync_button.isVisible()
    assert window.sync_guide.isVisible()
    on[0] = cast(Syncing, FakeSyncing())
    window.refresh()
    assert not window.turn_on_sync_button.isVisible()
    assert window.sync_guide.isVisible()


def test_without_a_way_to_turn_it_on_nothing_is_offered(qtbot: QtBot) -> None:
    window = settings_with(qtbot, None)
    assert not window.turn_on_sync_button.isVisible()
    assert not window.sync_guide.isVisible()


def test_the_button_opens_its_window_once(qtbot: QtBot, keys: Keys) -> None:
    def connect(_login: Login, _joining: bool) -> Syncing:
        raise AssertionError("not connected in this test")

    window = settings_with(
        qtbot,
        SyncSetup(lambda: None, keys.keys(), lambda: 3, lambda: PAIRS, connect, lambda _left: None),
    )
    window.turn_on_sync_button.click()
    opened = window.findChild(TurnOnSync)
    assert isinstance(opened, TurnOnSync)
    assert opened.isVisible() and opened.isModal()
    opened.reject()


def test_the_guide_goes_to_its_own_page(qtbot: QtBot) -> None:
    line = SyncGuideLine()
    qtbot.addWidget(line)
    assert f"https://stickle.linkro.co/{site_language()}/guide/sync" in line.link.text()


# The first steps


def test_it_goes_forward_and_back_through_the_first_steps(bench: Bench) -> None:
    window = bench.window
    assert window.pages.current() is window.intro_page
    assert not window.back_button.isVisible()
    bench.press()
    assert window.pages.current() is window.choose_page
    assert window.webdav_choice.isChecked()
    bench.press()
    assert window.pages.current() is window.server_page
    window.back_button.click()
    assert window.pages.current() is window.choose_page
    window.back_button.click()
    assert window.pages.current() is window.intro_page


def test_going_back_the_window_is_as_tall_as_the_page_it_shows(bench: Bench) -> None:
    """Not as tall as the page it left as well: two pages are never shown at
    once, not even while one is turned."""
    window = bench.window
    layout = window.layout()
    assert layout is not None
    bench.press()
    bench.press()
    assert window.pages.current() is window.server_page

    for page in (window.choose_page, window.intro_page):
        window.back_button.click()
        assert window.pages.current() is page
        assert window.height() == layout.totalHeightForWidth(window.width())


def test_connecting_waits_for_all_three_fields(bench: Bench) -> None:
    bench.to_server_page()
    assert not bench.window.next_button.isEnabled()
    bench.window.address.setText("nas.example")
    bench.window.user.setText("me")
    assert not bench.window.next_button.isEnabled()
    bench.window.password.setText("p")
    assert bench.window.next_button.isEnabled()


# The address


def test_http_at_home_is_warned_of(bench: Bench) -> None:
    bench.to_server_page()
    bench.window.address.setText("http://192.168.0.10:5005/dav")
    assert bench.window.address_note.isVisible()
    assert "isn't encrypted" in bench.window.address_note.text()


def test_https_has_no_warning(bench: Bench) -> None:
    bench.to_server_page()
    bench.window.address.setText("https://192.168.0.10:5006/dav")
    assert not bench.window.address_note.isVisible()


def test_a_note_gone_from_the_page_takes_its_room_with_it(bench: Bench) -> None:
    # The window was fitted before what changed on its page had reached the
    # layouts around it: it stayed as tall as with the note, empty below.
    bench.to_server_page()
    window = bench.window
    plain = window.height()
    window.address.setText("http://192.168.0.10:5005/dav")
    noted = window.height()
    assert noted > plain
    window.address.setText("https://192.168.0.10:5006/dav")
    assert window.height() == plain
    window.address.setText("http://192.168.0.10:5005/dav")
    assert window.height() == noted


def test_http_away_from_home_cannot_connect(bench: Bench) -> None:
    bench.to_server_page()
    bench.fill("http://nas.example.com/dav")
    assert "https" in bench.window.address_note.text()
    assert not bench.window.next_button.isEnabled()


def test_an_address_that_cannot_be_read_is_said(bench: Bench) -> None:
    bench.to_server_page()
    bench.fill("https://nas.example/a?b=1")
    bench.press()
    assert "can't be read" in bench.said()
    assert bench.window.pages.current() is bench.window.server_page


# What a server may answer


def test_a_wrong_password_is_said_and_asked_once(bench: Bench, share: Path) -> None:
    with webdav(share, PASSWORD) as server:
        bench.connect(on_server(server), "wrong")
        bench.idle()
        assert "didn't accept" in bench.said()
        assert bench.window.pages.current() is bench.window.server_page
        assert len(server.asked) == 1
        assert bench.logins == []


def test_no_webdav_folder_at_the_address_is_said(bench: Bench, share: Path) -> None:
    with webdav(share, PASSWORD) as server:
        bench.connect(on_server(server, "nowhere"))
        bench.idle()
        assert "no WebDAV folder" in bench.said()
    assert not (share / "nowhere").exists()


def test_a_server_gone_is_said_and_the_step_stays(bench: Bench, share: Path) -> None:
    with webdav(share, PASSWORD) as server:
        address = on_server(server)
    bench.connect(address)
    bench.idle()
    assert "Couldn't reach" in bench.said()
    assert bench.window.pages.current() is bench.window.server_page


def test_a_server_gone_after_the_check_is_said_and_starting_can_be_tried_again(
    bench: Bench, share: Path
) -> None:
    with webdav(share, PASSWORD) as server:
        bench.connect(on_server(server))
        bench.page(bench.window.absent_page)
    bench.idle()
    bench.press()
    bench.idle()
    assert "Couldn't reach" in bench.said()
    assert bench.window.pages.current() is bench.window.absent_page
    assert bench.logins == []


# A certificate no public authority issued


def test_no_password_goes_before_the_certificate_is_trusted(bench: Bench, share: Path) -> None:
    own = self_signed()
    with webdav(share, PASSWORD, own=own) as server:
        bench.connect(f"https://{HOST}:{server.port}/share")
        bench.page(bench.window.certificate_page)
        bench.idle()
        assert server.asked == []
        assert server.certificate is not None
        assert bench.window.fingerprint.text() == shown_fingerprint(server.certificate)
        bench.press()
        bench.page(bench.window.absent_page)
        bench.idle()
        bench.press()
        bench.page(bench.window.last_page)
        assert bench.logins[0][0].certificate == server.certificate


def test_going_back_from_the_certificate_trusts_nothing(bench: Bench, share: Path) -> None:
    with webdav(share, PASSWORD, own=self_signed()) as server:
        bench.connect(f"https://{HOST}:{server.port}/share")
        bench.page(bench.window.certificate_page)
        bench.idle()
        bench.window.back_button.click()
        assert bench.window.pages.current() is bench.window.server_page
        bench.press()
        bench.page(bench.window.certificate_page)
        bench.idle()
        assert server.asked == []


def test_a_certificate_is_trusted_for_the_address_it_was_shown_at(
    bench: Bench, share: Path
) -> None:
    with webdav(share, PASSWORD, own=self_signed()) as server:
        bench.connect(f"https://{HOST}:{server.port}/share")
        bench.page(bench.window.certificate_page)
        bench.idle()
        bench.press()
        bench.page(bench.window.absent_page)
        bench.idle()
        bench.window.back_button.click()
        bench.window.address.setText(f"https://{HOST}:{server.port}/share/")
        assert bench.window._certificate is None  # pyright: ignore[reportPrivateUsage]


def test_a_wrong_password_after_trusting_needs_no_second_trust(bench: Bench, share: Path) -> None:
    with webdav(share, PASSWORD, own=self_signed()) as server:
        bench.connect(f"https://{HOST}:{server.port}/share", "wrong")
        bench.page(bench.window.certificate_page)
        bench.idle()
        bench.press()
        bench.page(bench.window.server_page)
        bench.idle()
        assert "didn't accept" in bench.said()
        bench.window.password.setText(PASSWORD)
        bench.press()
        bench.page(bench.window.absent_page)


def test_a_self_made_certificate_says_no_name_to_put_in_the_address(
    bench: Bench, share: Path
) -> None:
    with webdav(share, PASSWORD, own=self_signed()) as server:
        bench.connect(f"https://{HOST}:{server.port}/share")
        bench.page(bench.window.certificate_page)
        bench.idle()
        assert bench.window.certificate_name.isHidden()


def test_a_public_certificate_for_another_name_says_that_name(
    bench: Bench, share: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A NAS reached by its number, its certificate a public authority's for its
    # own name: at that name it would be taken without a word.
    checked: list[str] = []

    def issued_for(_address: object, name: str) -> bool:
        checked.append(name)
        return name == "my-nas.example.com"

    monkeypatch.setattr(turn_on_sync, "issued_for", issued_for)
    with webdav(share, PASSWORD, trustme.CA(), name="my-nas.example.com") as server:
        bench.connect(f"https://{HOST}:{server.port}/share")
        bench.page(bench.window.certificate_page)
        bench.idle()
        hint = bench.window.certificate_name
        assert not hint.isHidden()
        assert hint.text() == (
            "This certificate is for my-nas.example.com. Put that name in the address,"
            " and you won't be asked about the certificate again."
        )
        assert checked == ["my-nas.example.com"]
        assert server.asked == []


def test_a_trusted_certificate_that_cannot_be_used_says_so_and_asks_no_trust_again(
    bench: Bench, share: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def too_weak(_self: object) -> None:
        raise ssl.SSLCertVerificationError("EE certificate key too weak")

    with webdav(share, PASSWORD, own=self_signed()) as server:
        bench.connect(f"https://{HOST}:{server.port}/share")
        bench.page(bench.window.certificate_page)
        bench.idle()
        monkeypatch.setattr(webdav_target._OnlyThisCertificate, "connect", too_weak)  # pyright: ignore[reportPrivateUsage]
        bench.press()  # trusted: refused all the same
        bench.page(bench.window.server_page)
        bench.idle()
        assert bench.said() == (
            "This server's certificate can't be used for a safe connection. Make a new"
            " certificate on the server, then try again."
        )
        assert server.asked == []


def test_the_fingerprint_is_shown_as_servers_show_it() -> None:
    assert shown_fingerprint(b"x").splitlines() == [
        "2D:71:16:42:B7:26:B0:44:01:62:7C:A9:FB:AC:32:F5",
        "C8:53:0F:B1:90:3C:C4:DB:02:25:87:17:92:1A:48:81",
    ]


# No Stickle folder: made


def test_starting_makes_the_folder_and_keeps_what_it_takes(bench: Bench, share: Path) -> None:
    with webdav(share, PASSWORD) as server:
        address = on_server(server)
        bench.connect(address)
        bench.page(bench.window.absent_page)
        bench.idle()
        assert "the 3 note" in bench.window.absent_text.text()
        bench.press()
        bench.page(bench.window.last_page)
    login, joining = bench.logins[0]
    assert not joining
    assert login.kind == WEBDAV
    assert login.address == address
    assert login.user == "stickle"
    assert login.secret == PASSWORD
    assert login.certificate is None
    assert login.stopped is None
    folder = share / "share" / "Stickle"
    assert read_vault_file((folder / VAULT_FILE).read_bytes()).vault == login.vault
    assert len(list((folder / "keys").iterdir())) == 2
    assert bench.window.password.text() == ""


@pytest.mark.parametrize(
    ("state", "check_shown"),
    [
        pytest.param(Keys(there=False), False, id="none"),
        pytest.param(Keys(held=False), True, id="not kept"),
        pytest.param(Keys(old=True), True, id="from before"),
    ],
)
def test_without_a_recovery_key_kept_nothing_starts(
    qtbot: QtBot, share: Path, state: Keys, check_shown: bool
) -> None:
    bench = make_bench(qtbot, state)
    with webdav(share, PASSWORD) as server:
        bench.connect(on_server(server))
        bench.page(bench.window.absent_page)
        bench.idle()
    assert not bench.window.next_button.isEnabled()
    assert bench.window.recovery_line.isVisible()
    assert bench.window.check_key_button.isVisible() == check_shown
    assert bench.window.make_key_button.isVisible()


def at_start_page(bench: Bench, server: Server) -> None:
    bench.connect(on_server(server))
    bench.page(bench.window.absent_page)
    bench.idle()


def test_a_recovery_key_typed_counts_as_kept(
    qtbot: QtBot, share: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = Keys(held=False)
    bench = make_bench(qtbot, state)

    def type_it(dialog: EnterRecoveryKeyDialog) -> bool:
        dialog.key.setText(RECOVERY)
        dialog.accept()
        return True

    monkeypatch.setattr("stickle.app.turn_on_sync.ask_recovery_key", type_it)
    with webdav(share, PASSWORD) as server:
        at_start_page(bench, server)
        assert not bench.window.next_button.isEnabled()
        bench.window.check_key_button.click()
    assert state.typed == RECOVERY
    assert bench.window.next_button.isEnabled()
    assert not bench.window.recovery_line.isVisible()


def test_a_wrong_recovery_key_typed_changes_nothing(
    qtbot: QtBot, share: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = Keys(held=False)
    bench = make_bench(qtbot, state)
    errors: list[str] = []

    def type_it(dialog: EnterRecoveryKeyDialog) -> bool:
        dialog.key.setText("not it")
        dialog.accept()
        errors.append(dialog.error.text())
        dialog.reject()
        return False

    monkeypatch.setattr("stickle.app.turn_on_sync.ask_recovery_key", type_it)
    with webdav(share, PASSWORD) as server:
        at_start_page(bench, server)
        bench.window.check_key_button.click()
    assert errors and errors[0]
    assert not bench.window.next_button.isEnabled()


def test_a_new_recovery_key_kept_lets_it_start(
    qtbot: QtBot, share: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = Keys(there=False)
    bench = make_bench(qtbot, state)

    def shown(dialog: RecoveryKeyDialog) -> bool:
        dialog.accept()  # Done: kept, and so put in place
        return True

    monkeypatch.setattr("stickle.app.turn_on_sync.show_recovery_key", shown)
    with webdav(share, PASSWORD) as server:
        at_start_page(bench, server)
        bench.window.make_key_button.click()
    assert state.made == 1 and state.held
    assert bench.window.next_button.isEnabled()


def test_a_new_recovery_key_not_kept_does_not_let_it_start(
    qtbot: QtBot, share: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = Keys(there=False)
    bench = make_bench(qtbot, state)

    def shown(_dialog: RecoveryKeyDialog) -> bool:
        return False

    monkeypatch.setattr("stickle.app.turn_on_sync.show_recovery_key", shown)
    with webdav(share, PASSWORD) as server:
        at_start_page(bench, server)
        bench.window.make_key_button.click()
    assert state.made == 1
    assert not bench.window.next_button.isEnabled()


def test_a_new_recovery_key_is_asked_about_when_there_is_one(
    qtbot: QtBot, share: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = Keys(held=False)
    bench = make_bench(qtbot, state)
    asked: list[object] = []

    def refused(parent: object) -> bool:
        asked.append(parent)
        return False

    monkeypatch.setattr("stickle.app.turn_on_sync.confirm_new_recovery_key", refused)
    with webdav(share, PASSWORD) as server:
        at_start_page(bench, server)
        bench.window.make_key_button.click()
    assert asked == [bench.window] and state.made == 0


def test_no_folder_is_made_without_a_recovery_key_to_seal_it_for(
    qtbot: QtBot, keys: Keys, share: Path
) -> None:
    bench = make_bench(qtbot, keys, sealed_for={})
    with webdav(share, PASSWORD) as server:
        at_start_page(bench, server)
        bench.press()
        assert "could not be saved" in bench.said()
    assert list((share / "share").iterdir()) == []


def test_a_making_cut_short_is_made_over(bench: Bench, share: Path) -> None:
    folder = share / "share" / "Stickle"
    folder.mkdir()
    left = "0a1b2c3d-1111-4222-8333-444455556666"
    (folder / VAULT_FILE).write_bytes(vault_file(VaultInfo(left)))
    with webdav(share, PASSWORD) as server:
        bench.connect(on_server(server))
        bench.page(bench.window.absent_page)
        bench.idle()
        bench.press()
        bench.page(bench.window.last_page)
    made = bench.logins[0][0].vault
    assert made != left
    assert read_vault_file((folder / VAULT_FILE).read_bytes()).vault == made


def test_another_computer_making_it_first_leads_to_opening_that_one(
    bench: Bench, share: Path
) -> None:
    with webdav(share, PASSWORD) as server:
        bench.connect(on_server(server))
        bench.page(bench.window.absent_page)
        bench.idle()
        other = target_of(server)
        make(other, PAIRS)
        other.close()
        bench.press()
        bench.page(bench.window.present_page)
    assert bench.logins == []


# A Stickle folder there: opened


def folder_there(server: Server) -> str:
    target = target_of(server)
    made = make(target, PAIRS)
    target.close()
    return made.vault


def test_a_folder_there_is_opened_with_the_recovery_key(bench: Bench, share: Path) -> None:
    with webdav(share, PASSWORD) as server:
        vault = folder_there(server)
        bench.connect(on_server(server))
        bench.page(bench.window.present_page)
        bench.idle()
        assert not bench.window.next_button.isEnabled()
        bench.window.way_in.setText(recovery.format_key(RECOVERY).lower())
        bench.press()
        bench.page(bench.window.last_page)
    login, joining = bench.logins[0]
    assert joining and login.vault == vault
    assert bench.window.way_in.text() == ""


def test_a_folder_there_is_opened_with_the_spare_password(bench: Bench, share: Path) -> None:
    with webdav(share, PASSWORD) as server:
        vault = folder_there(server)
        bench.connect(on_server(server))
        bench.page(bench.window.present_page)
        bench.idle()
        assert bench.window.way_in.echoMode() == QLineEdit.EchoMode.Normal
        bench.window.by_password.click()
        assert bench.window.way_in.echoMode() == QLineEdit.EchoMode.Password
        bench.window.way_in.setText(SPARE)
        bench.press()
        bench.page(bench.window.last_page)
    assert bench.logins[0][0].vault == vault


def test_changing_the_way_in_forgets_what_was_typed(bench: Bench, share: Path) -> None:
    with webdav(share, PASSWORD) as server:
        folder_there(server)
        bench.connect(on_server(server))
        bench.page(bench.window.present_page)
        bench.idle()
    bench.window.way_in.setText("half of it")
    bench.window.by_password.click()
    assert bench.window.way_in.text() == ""


@pytest.mark.parametrize(
    ("typed", "password", "said"),
    [
        pytest.param(recovery.generate(), False, "doesn't open", id="another key"),
        pytest.param("abc", False, "as written", id="not a key"),
        pytest.param("wrong", True, "doesn't open", id="wrong password"),
    ],
)
def test_what_does_not_open_it_is_said_and_can_be_tried_again(
    bench: Bench, share: Path, typed: str, password: bool, said: str
) -> None:
    with webdav(share, PASSWORD) as server:
        folder_there(server)
        bench.connect(on_server(server))
        bench.page(bench.window.present_page)
        bench.idle()
        if password:
            bench.window.by_password.click()
        bench.window.way_in.setText(typed)
        bench.press()
        bench.idle()
        assert said in bench.said()
        assert bench.window.pages.current() is bench.window.present_page
        assert bench.window.next_button.isEnabled()
        assert bench.logins == []


def test_what_opens_nothing_says_how_to_start_the_folder_over(bench: Bench, share: Path) -> None:
    # A folder left from a try, or whose keys were all lost, could not be gone
    # past from this page: nothing said that deleting it starts it over.
    with webdav(share, PASSWORD) as server:
        folder_there(server)
        bench.connect(on_server(server))
        bench.page(bench.window.present_page)
        bench.idle()
        start_over = bench.window.start_over
        assert not start_over.isVisibleTo(bench.window)

        bench.window.way_in.setText(recovery.generate())
        bench.press()
        bench.idle()

        assert start_over.isVisibleTo(bench.window)
        assert "delete it in WebDAV" in start_over.sentence.text()
        assert f"https://stickle.linkro.co/{site_language()}/guide/sync" in start_over.link.text()
        bench.window.way_in.setText("abc")
        bench.press()
        bench.idle()
        assert "as written" in bench.said()
        assert not start_over.isVisibleTo(bench.window)  # nothing was opened with it

        bench.window.way_in.setText(recovery.generate())
        bench.press()
        bench.idle()
        assert start_over.isVisibleTo(bench.window)
        bench.window.by_password.click()  # tried another way
        assert not start_over.isVisibleTo(bench.window)


def test_a_folder_of_a_newer_format_is_said(bench: Bench, share: Path) -> None:
    folder = share / "share" / "Stickle"
    folder.mkdir()
    (folder / VAULT_FILE).write_bytes(
        json_bytes({"format": 2, "kind": "personal", "vault": "a-vault"})
    )
    with webdav(share, PASSWORD) as server:
        bench.connect(on_server(server))
        bench.idle()
        assert "newer version" in bench.said()
    assert bench.logins == []


# Notes here too: what merging would make, shown before anything is kept

A_LOOK = FirstLook(2, 5, 1, ["회의록 11월", None, ""])


def opened_with_notes_here(
    qtbot: QtBot, keys: Keys, share: Path, looking: Looking, notes_here: int = 3
) -> Bench:
    """Up to the Stickle folder there opened, the window going on from there."""
    bench = make_bench(qtbot, keys, looking=looking, notes_here=notes_here)
    with webdav(share, PASSWORD) as server:
        folder_there(server)
        bench.connect(on_server(server))
        bench.page(bench.window.present_page)
        bench.idle()
        bench.window.way_in.setText(RECOVERY)
        bench.press()
        bench.qtbot.waitUntil(
            lambda: bench.window.pages.current() is not bench.window.present_page, timeout=MS
        )
        bench.idle()
    return bench


def test_what_merging_would_make_is_shown_before_anything_is_kept(
    qtbot: QtBot, keys: Keys, share: Path
) -> None:
    looking = Looking([A_LOOK])
    bench = opened_with_notes_here(qtbot, keys, share, looking)
    window = bench.window
    assert window.pages.current() is window.preview_page
    assert bench.logins == [] and looking.cloud_only == []
    assert looking.asked[0].secret == PASSWORD  # the look reaches the server as sync would
    assert window.preview_counts.text().splitlines() == [
        "2 note(s) on this computer",
        "5 note(s) in the cloud",
        "1 have the same text and become one.",
    ]
    assert window.recent_heading.text() == "Recently changed in the cloud"
    lines = [line.full_text() for line in window.recent_lines]
    assert lines == ["회의록 11월", "Secret note", "Empty note"]
    assert [line.font().italic() for line in window.recent_lines] == [False, True, True]
    assert window.next_button.text() == "&Merge (recommended)" and window.next_button.isDefault()
    assert window.cloud_only_button.isVisible() and not window.back_button.isVisible()
    told = window.next_button.accessibleDescription()
    assert "5 note(s) in the cloud" in told and "회의록 11월" in told
    assert window.way_in.text() == ""  # not needed any more


def test_merging_turns_sync_on_joining(qtbot: QtBot, keys: Keys, share: Path) -> None:
    looking = Looking([A_LOOK])
    bench = opened_with_notes_here(qtbot, keys, share, looking)
    bench.press()
    bench.page(bench.window.last_page)
    assert [joining for _, joining in bench.logins] == [True]
    bench.window.cancel_button.click()  # Close
    assert looking.dropped == 0  # what it fetched is the first round's


def test_keeping_only_the_cloud_notes_is_asked_again_and_enter_goes_back(
    qtbot: QtBot, keys: Keys, share: Path
) -> None:
    looking = Looking([A_LOOK])
    bench = opened_with_notes_here(qtbot, keys, share, looking)
    window = bench.window
    window.cloud_only_button.click()
    assert window.pages.current() is window.confirm_page
    assert window.confirm_text.text().startswith("This deletes the 2 note(s) on this computer")
    assert window.back_button.isDefault() and not window.next_button.isDefault()
    assert window.back_button.hasFocus()
    assert window.back_button.accessibleDescription() == window.confirm_text.text()
    QTest.keyClick(window, Qt.Key.Key_Return)
    assert window.pages.current() is window.preview_page
    assert looking.cloud_only == []

    window.cloud_only_button.click()
    assert window.next_button.text() == "&Delete and bring in"
    bench.press()
    bench.page(window.last_page)
    assert len(looking.cloud_only) == 1 and bench.logins == []


def test_a_backup_that_cannot_be_made_is_said_and_nothing_is_kept(
    qtbot: QtBot, keys: Keys, share: Path
) -> None:
    looking = Looking([A_LOOK], no_backup=True)
    bench = opened_with_notes_here(qtbot, keys, share, looking)
    bench.window.cloud_only_button.click()
    bench.press()
    assert bench.window.pages.current() is bench.window.confirm_page
    assert "Couldn't make the backup" in bench.said()
    assert looking.cloud_only == [] and bench.logins == []


def test_cancelled_while_it_shows_what_merging_would_make_nothing_is_kept(
    qtbot: QtBot, keys: Keys, share: Path
) -> None:
    looking = Looking([A_LOOK])
    bench = opened_with_notes_here(qtbot, keys, share, looking)
    bench.window.cloud_only_button.click()
    bench.window.cancel_button.click()
    assert bench.logins == [] and looking.cloud_only == []
    assert looking.dropped == 1  # what it fetched of that vault let go of


@pytest.mark.parametrize(
    ("look", "notes_here"),
    [
        pytest.param(A_LOOK, 0, id="no notes here"),
        pytest.param(FirstLook(3, 5, 3, []), 3, id="each one of the cloud's"),
        pytest.param(FirstLook(0, 5, 0, []), 1, id="only the welcome note"),
    ],
)
def test_with_nothing_of_its_own_to_weigh_it_merges_without_asking(
    qtbot: QtBot, keys: Keys, share: Path, look: FirstLook, notes_here: int
) -> None:
    looking = Looking([look])
    bench = opened_with_notes_here(qtbot, keys, share, looking, notes_here)
    assert bench.window.pages.current() is bench.window.last_page
    assert [joining for _, joining in bench.logins] == [True]
    assert len(looking.asked) == (0 if notes_here == 0 else 1)


def test_a_download_that_fails_is_said_and_tried_again(
    qtbot: QtBot, keys: Keys, share: Path
) -> None:
    looking = Looking([None, A_LOOK])
    bench = opened_with_notes_here(qtbot, keys, share, looking)
    window = bench.window
    assert window.pages.current() is window.preview_page
    assert "Couldn't download the notes in the cloud" in bench.said()
    assert window.next_button.text() == "&Try again" and window.next_button.isEnabled()
    assert not window.cloud_only_button.isVisible() and not window.preview_counts.isVisible()
    bench.press()
    bench.idle()
    assert window.preview_counts.isVisible() and window.cloud_only_button.isVisible()
    assert len(looking.asked) == 2 and bench.logins == []


@pytest.mark.parametrize(("of", "counted"), [(40, True), (20, False)])
def test_how_far_the_download_has_got_is_said_when_there_are_many(
    qtbot: QtBot, keys: Keys, share: Path, of: int, counted: bool
) -> None:
    hold = threading.Event()
    looking = Looking([A_LOOK], moves=[(GETTING, 1, of), (GETTING, 7, of)], hold=hold)
    bench = make_bench(qtbot, keys, looking=looking)
    with webdav(share, PASSWORD) as server:
        folder_there(server)
        bench.connect(on_server(server))
        bench.page(bench.window.present_page)
        bench.idle()
        bench.window.way_in.setText(RECOVERY)
        bench.press()
        qtbot.waitUntil(lambda: bench.window.pages.current() is bench.window.preview_page)
        if counted:
            qtbot.waitUntil(lambda: f"· 7 of {of}" in bench.said(), timeout=MS)
        else:
            qtbot.wait(100)
            assert bench.said() == "Downloading the notes in the cloud…"
        assert not bench.window.next_button.isEnabled()  # busy
        hold.set()
        bench.idle()
    assert bench.said() == ""
    assert bench.window.preview_counts.isVisible()


def test_a_long_first_line_does_not_widen_the_window(
    qtbot: QtBot, keys: Keys, share: Path, tmp_path: Path
) -> None:
    short_line = "짧은 첫 줄"
    other_share = tmp_path / "dav-short"
    (other_share / "share").mkdir(parents=True)
    looking = Looking([FirstLook(2, 5, 0, [short_line])])
    width_for_short = opened_with_notes_here(qtbot, Keys(), other_share, looking).window.width()
    long_line = "아주 긴 첫 줄 " * 80
    bench = opened_with_notes_here(qtbot, keys, share, Looking([FirstLook(2, 5, 0, [long_line])]))
    window = bench.window
    # As wide as with a short line: at least WIDTH, wider only where letters
    # are (boxes where the system's fonts are not found, as in tests here).
    assert window.width() == width_for_short >= WIDTH
    shown = window.recent_lines[0]
    assert shown.full_text() == long_line and shown.text().endswith("…")
    assert not window.recent_lines[1].isVisible()


# Cancelled


def test_cancelled_before_the_end_nothing_is_kept_or_made(
    qtbot: QtBot, keys: Keys, share: Path
) -> None:
    bench = make_bench(qtbot, keys)
    with webdav(share, PASSWORD) as server:
        bench.connect(on_server(server))
        bench.page(bench.window.absent_page)
        bench.idle()
        bench.window.cancel_button.click()
    assert bench.logins == []
    assert list((share / "share").iterdir()) == []


def test_what_was_typed_is_forgotten_when_the_window_closes(
    qtbot: QtBot, keys: Keys, share: Path
) -> None:
    bench = make_bench(qtbot, keys)
    with webdav(share, PASSWORD) as server:
        folder_there(server)
        bench.connect(on_server(server))
        bench.page(bench.window.present_page)
        bench.idle()
    bench.window.way_in.setText(RECOVERY)
    bench.window.reject()
    assert bench.window.password.text() == "" and bench.window.way_in.text() == ""


def test_cancelled_while_it_talks_to_the_server_comes_to_nothing(
    qtbot: QtBot, keys: Keys, share: Path
) -> None:
    bench = make_bench(qtbot, keys)
    with webdav(share, PASSWORD) as server:
        bench.connect(on_server(server))
        bench.window.cancel_button.click()
        qtbot.waitUntil(gc.isenabled, timeout=MS)
    assert bench.logins == []


# The first round


@pytest.fixture
def at_last(bench: Bench, share: Path) -> Bench:
    with webdav(share, PASSWORD) as server:
        bench.connect(on_server(server))
        bench.page(bench.window.absent_page)
        bench.idle()
        bench.press()
        bench.page(bench.window.last_page)
    return bench


def test_the_last_step_says_how_far_the_notes_have_got(at_last: Bench) -> None:
    window = at_last.window
    assert "Uploading" in window.last_line.text()
    assert not window.next_button.isVisible() and not window.back_button.isVisible()
    assert window.cancel_button.text() == "Close"
    at_last.syncing.moving.emit(PUTTING, 340, 1000)
    assert f"340 of {QLocale().toString(1000)}." in window.last_line.text()
    at_last.syncing.moving.emit(GETTING, 1, 2)
    assert "Downloading your notes · 1 of 2" in window.last_line.text()


def test_the_end_says_what_to_do_on_the_other_computers(at_last: Bench) -> None:
    at_last.syncing.round_shown.emit(Ended(Report(), Outcome()))
    assert "On your other computers" in at_last.window.last_line.text()
    at_last.syncing.moving.emit(PUTTING, 1, 1)
    assert "On your other computers" in at_last.window.last_line.text()


def test_a_round_failed_for_now_is_tried_again_and_says_so_not(at_last: Bench) -> None:
    before = at_last.window.last_line.text()
    at_last.syncing.round_shown.emit(Ended(Report(), Outcome(wait=15.0, failures=1)))
    assert at_last.window.last_line.text() == before
    at_last.syncing.round_shown.emit(Ended(Report(), Outcome()))
    assert "On your other computers" in at_last.window.last_line.text()


@pytest.mark.parametrize(
    ("outcome", "said"),
    [
        (Outcome(stopped=Stopped.SIGN_IN), "server password"),
        (Outcome(stopped=Stopped.NO_ACCESS), "permissions"),
        (Outcome(stopped=Stopped.BIG_CHANGE), "big change"),
        (Outcome(stopped=Stopped.VAULT_GONE), "gone from WebDAV"),
        (Outcome(stopped=Stopped.VAULT_CHANGED), "made anew"),
        (Outcome(stopped=Stopped.CERTIFICATE), "certificate changed"),
        (Outcome(stopped=Stopped.NEWER), "update Stickle"),
        (Outcome(full=True), "your WebDAV is full"),
    ],
)
def test_a_first_round_that_stops_says_why(at_last: Bench, outcome: Outcome, said: str) -> None:
    at_last.syncing.round_shown.emit(Ended(Report(), outcome))
    assert said in at_last.window.last_line.text()


def test_joining_says_notes_are_coming_and_then_that_it_is_done(bench: Bench, share: Path) -> None:
    with webdav(share, PASSWORD) as server:
        folder_there(server)
        bench.connect(on_server(server))
        bench.page(bench.window.present_page)
        bench.idle()
        bench.window.way_in.setText(RECOVERY)
        bench.press()
        bench.page(bench.window.last_page)
    assert "Downloading" in bench.window.last_line.text()
    bench.syncing.round_shown.emit(Ended(Report(), Outcome()))
    assert "now sync too" in bench.window.last_line.text()


def test_what_goes_wrong_keeping_it_is_said(qtbot: QtBot, keys: Keys, share: Path) -> None:
    def fails(_login: Login, _joining: bool) -> None:
        raise apsw.BusyError("busy")

    bench = make_bench(qtbot, keys, fails)
    with webdav(share, PASSWORD) as server:
        bench.connect(on_server(server))
        bench.page(bench.window.absent_page)
        bench.idle()
        bench.press()
        bench.idle()
        assert "Couldn't reach" in bench.said()
    assert bench.window.pages.current() is bench.window.absent_page


# Work off the app's thread


def test_work_is_done_elsewhere_and_its_outcome_comes_back_here(qtbot: QtBot) -> None:
    here = threading.current_thread()
    seen: list[object] = []
    ran_on: list[threading.Thread] = []
    came_on: list[threading.Thread] = []

    def work() -> int:
        ran_on.append(threading.current_thread())
        return 7

    def then(outcome: object) -> None:
        came_on.append(threading.current_thread())
        seen.append(outcome)

    Job(work, then)
    qtbot.waitUntil(lambda: seen != [], timeout=MS)
    assert seen == [7] and came_on == [here] and ran_on[0] is not here


def test_an_exception_comes_back_as_the_outcome(qtbot: QtBot) -> None:
    seen: list[object] = []

    def work() -> None:
        raise ValueError("no")

    Job(work, seen.append)
    qtbot.waitUntil(lambda: seen != [], timeout=MS)
    assert isinstance(seen[0], ValueError)


def test_nothing_is_collected_while_work_goes_on(qtbot: QtBot) -> None:
    let_go = threading.Event()
    seen: list[object] = []
    Job(lambda: let_go.wait(10), seen.append)
    assert not gc.isenabled()
    let_go.set()
    qtbot.waitUntil(lambda: seen != [], timeout=MS)
    assert gc.isenabled()


def test_collecting_stays_off_while_sync_or_other_work_goes_on(qtbot: QtBot) -> None:
    let_go, sync_goes_on = threading.Event(), threading.Event()
    seen: list[object] = []
    sync = threading.Thread(target=sync_goes_on.wait, args=(10,), name="sync", daemon=True)
    sync.start()
    Job(lambda: let_go.wait(10), seen.append)
    let_go.set()
    qtbot.waitUntil(lambda: seen != [], timeout=MS)
    assert not gc.isenabled()
    sync_goes_on.set()
    sync.join(10)


def test_collecting_stays_off_while_sync_watches_for_changes(qtbot: QtBot) -> None:
    let_go, watching = threading.Event(), threading.Event()
    seen: list[object] = []
    watcher = threading.Thread(target=watching.wait, args=(10,), name="sync-watch", daemon=True)
    watcher.start()
    Job(lambda: let_go.wait(10), seen.append)
    let_go.set()
    qtbot.waitUntil(lambda: seen != [], timeout=MS)
    assert not gc.isenabled()  # its long poll may hold what only the app's thread lets go
    watching.set()
    watcher.join(10)


def test_while_work_goes_on_garbage_is_collected_on_the_apps_thread(qtbot: QtBot) -> None:
    # A sign-in may wait long for the browser: collecting is not off all that time.
    let_go = threading.Event()
    seen: list[object] = []
    Job(lambda: let_go.wait(10), seen.append)
    assert background.collecting()
    let_go.set()
    qtbot.waitUntil(lambda: seen != [], timeout=MS)
    assert not background.collecting()


def test_work_whose_window_went_comes_to_what_it_was_told(qtbot: QtBot) -> None:
    let_go = threading.Event()
    seen: list[object] = []
    instead: list[bool] = []
    job = Job(lambda: let_go.wait(10), seen.append)

    def dropped() -> None:
        instead.append(True)

    job.drop(dropped)
    let_go.set()
    qtbot.waitUntil(lambda: instead != [], timeout=MS)
    assert seen == []


# Going on again, from the server as kept: its Stickle folder gone, made anew,
# or its certificate changed


def first_said(told: Any) -> object:
    """What the signal waited for said first."""
    return told.args[0]


def closed(window: QWidget) -> bool:
    """Closed, and so gone or about to be."""
    return not Shiboken.isValid(window) or not window.isVisible()


def kept(address: str, vault: Vault, certificate: bytes | None = None) -> Login:
    return Login(vault.vault, WEBDAV, address, "stickle", PASSWORD, vault.keys.keys, certificate)


def folder_made(server: Server, address: str | None = None) -> Vault:
    target = (
        target_of(server)
        if address is None
        else WebDav(parse_address(address), "stickle", PASSWORD, server.certificate)
    )
    made = make(target, PAIRS)
    target.close()
    return made


def folder_deleted(share: Path) -> None:
    shutil.rmtree(share / "share")
    (share / "share").mkdir()


def test_with_the_folder_gone_a_new_one_is_made_from_this_computers_notes(
    qtbot: QtBot, keys: Keys, share: Path
) -> None:
    with webdav(share, PASSWORD) as server:
        old = folder_made(server)
        folder_deleted(share)
        bench = make_bench(qtbot, keys, again=kept(on_server(server), old))
        window = bench.window
        bench.page(window.absent_page)
        bench.idle()
        assert not window.back_button.isHidden()  # to the server, as kept
        assert "make a new Stickle folder in WebDAV and upload the 3 note(s)" in (
            window.absent_text.text()
        )
        assert "carry on syncing once they enter" in window.absent_text.text()
        bench.press()
        bench.page(window.last_page)
        ((login, joining),) = bench.logins
        assert not joining
        assert login.vault != old.vault
        assert login.keys != old.keys.keys  # a data key of its own
        assert (login.address, login.user, login.secret) == (on_server(server), "stickle", PASSWORD)
        target = target_of(server)
        assert join(target, RECOVERY_KEY, RECOVERY).vault == login.vault
        target.close()
        bench.syncing.round_shown.emit(Ended(Report(), Outcome()))
        assert "enter this computer's recovery key or spare password once" in (
            window.last_line.text()
        )


def test_with_the_folder_back_as_it_was_sync_just_goes_on(
    qtbot: QtBot, keys: Keys, share: Path
) -> None:
    with webdav(share, PASSWORD) as server:
        old = folder_made(server)
        before = files_of(share)
        bench = make_bench(qtbot, keys, again=kept(on_server(server), old))
        qtbot.waitUntil(lambda: bench.logins != [], timeout=MS)
        ((login, joining),) = bench.logins
        assert not joining and login == kept(on_server(server), old)
        qtbot.waitUntil(lambda: closed(bench.window), timeout=MS)
        assert files_of(share) == before  # nothing made over it


def test_with_a_new_folder_there_it_is_opened_with_its_key_and_not_made_over(
    qtbot: QtBot, keys: Keys, share: Path
) -> None:
    with webdav(share, PASSWORD) as server:
        old = folder_made(server)
        folder_deleted(share)
        anew = folder_made(server)  # by another computer
        bench = make_bench(qtbot, keys, again=kept(on_server(server), old))
        window = bench.window
        bench.page(window.present_page)
        bench.idle()
        assert bench.logins == []
        window.way_in.setText(RECOVERY)
        bench.press()
        bench.page(window.last_page)
        ((login, joining),) = bench.logins
        assert joining and login.vault == anew.vault
        target = target_of(server)
        assert read_vault_file(target.get(VAULT_FILE).data).vault == anew.vault
        target.close()


def test_a_certificate_changed_is_shown_anew_and_trusted_only_when_the_user_says_so(
    qtbot: QtBot, keys: Keys, share: Path
) -> None:
    before = ssl.PEM_cert_to_DER_cert(self_signed()[0].decode("ascii"))
    with webdav(share, PASSWORD, own=self_signed()) as server:
        address = f"https://{HOST}:{server.port}/share"
        vault = folder_made(server, address)
        server.asked.clear()
        bench = make_bench(qtbot, keys, again=kept(address, vault, before))
        window = bench.window
        bench.page(window.certificate_page)
        bench.idle()
        assert server.certificate is not None
        assert window.fingerprint.text() == shown_fingerprint(server.certificate)
        assert server.asked == []  # no password to a certificate not trusted
        assert bench.logins == []
        bench.press()  # trusted
        qtbot.waitUntil(lambda: bench.logins != [], timeout=MS)
        ((login, joining),) = bench.logins
        assert not joining and login.vault == vault.vault
        assert login.certificate == server.certificate
        qtbot.waitUntil(lambda: closed(window), timeout=MS)


def test_cancelled_going_on_again_keeps_nothing(qtbot: QtBot, keys: Keys, share: Path) -> None:
    with webdav(share, PASSWORD) as server:
        old = folder_made(server)
        folder_deleted(share)
        bench = make_bench(qtbot, keys, again=kept(on_server(server), old))
        bench.page(bench.window.absent_page)
        bench.idle()
        bench.window.reject()
        assert bench.logins == []
        assert files_of(share) == {}


def test_a_password_the_server_no_longer_takes_is_asked_for_on_the_server_step(
    qtbot: QtBot, keys: Keys, share: Path
) -> None:
    with webdav(share, PASSWORD) as server:
        old = folder_made(server)
        changed = Login(old.vault, WEBDAV, on_server(server), "stickle", "old", old.keys.keys)
        bench = make_bench(qtbot, keys, again=changed)
        window = bench.window
        bench.idle()
        assert window.pages.current() is window.server_page
        assert window.back_button.isHidden()  # the steps before are for turning it on
        assert "didn't accept" in bench.said()
        assert window.focusWidget() is window.password
        window.password.setText(PASSWORD)
        bench.press()
        qtbot.waitUntil(lambda: bench.logins != [], timeout=MS)
        assert bench.logins[0][0].secret == PASSWORD


# Going on again with a password typed anew: the one kept was turned down


def turned_down(server: Server, vault: Vault, address: str | None = None) -> Login:
    """As kept: the server's password changed there since."""
    where = on_server(server) if address is None else address
    return Login(vault.vault, WEBDAV, where, "stickle", "old", vault.keys.keys, server.certificate)


def test_the_password_turned_down_is_typed_anew_and_not_sent_again(
    qtbot: QtBot, keys: Keys, share: Path
) -> None:
    with webdav(share, PASSWORD) as server:
        old = folder_made(server)
        server.asked.clear()
        bench = make_bench(qtbot, keys, again=turned_down(server, old), signed_out=True)
        window = bench.window
        assert window.pages.current() is window.server_page
        assert (window.address.text(), window.user.text()) == (on_server(server), "stickle")
        assert window.password.text() == ""  # not the one turned down, sent again by Enter
        assert window.focusWidget() is window.password
        assert "didn't accept the user name or password" in bench.said()
        assert not window.next_button.isEnabled()
        assert window.back_button.isHidden()
        qtbot.wait(300)
        assert server.asked == []  # nothing asked of the server before a password is typed

        window.password.setText("wrong too")
        bench.press()
        bench.idle()
        assert "didn't accept" in bench.said()
        assert window.focusWidget() is window.password
        assert bench.logins == [] and window.isVisible()

        window.password.setText(PASSWORD)
        bench.press()
        qtbot.waitUntil(lambda: bench.logins != [], timeout=MS)
        ((login, joining),) = bench.logins
        assert not joining
        taken = Login(old.vault, WEBDAV, on_server(server), "stickle", PASSWORD, old.keys.keys)
        assert login == taken
        qtbot.waitUntil(lambda: closed(window), timeout=MS)


def test_cancelled_typing_a_password_anew_asks_and_keeps_nothing(
    qtbot: QtBot, keys: Keys, share: Path
) -> None:
    with webdav(share, PASSWORD) as server:
        old = folder_made(server)
        server.asked.clear()
        bench = make_bench(qtbot, keys, again=turned_down(server, old), signed_out=True)
        bench.window.password.setText(PASSWORD)
        bench.window.reject()
        assert bench.logins == [] and server.asked == []


def test_typing_a_password_anew_at_another_address_looks_at_its_certificate_anew(
    qtbot: QtBot, keys: Keys, share: Path
) -> None:
    with webdav(share, PASSWORD, own=self_signed()) as server:
        address = f"https://{HOST}:{server.port}/share"
        vault = folder_made(server, address)
        server.asked.clear()
        bench = make_bench(qtbot, keys, again=turned_down(server, vault, address), signed_out=True)
        window = bench.window
        window.address.setText(f"{address}/")  # the certificate was trusted for the other
        window.password.setText(PASSWORD)
        bench.press()
        bench.page(window.certificate_page)
        bench.idle()
        assert server.asked == []  # no password before the certificate is trusted again
        bench.press()
        qtbot.waitUntil(lambda: bench.logins != [], timeout=MS)
        ((login, _joining),) = bench.logins
        assert login.vault == vault.vault and login.secret == PASSWORD
        assert login.certificate == server.certificate


# The whole way, with the app's own ways of keeping and starting


@dataclass
class Pc:
    db: apsw.Connection
    notes: NoteRepository
    manager: NoteManager
    clocks: Clocks
    path: Path
    started: list[Syncing]

    def connect(self, login: Login, joining: bool, only_the_cloud: bool = False) -> Syncing:
        """As the app connects: in place of the connection before, if there is one."""

        def connect() -> Syncing:
            return connect_sync(
                self.db,
                self.path,
                DB_KEY,
                login,
                joining,
                self.clocks,
                self.manager,
                None,
                only_the_cloud=only_the_cloud,
            )

        def resume(kept: Login) -> Syncing:
            started = start_sync(
                self.db, self.path, DB_KEY, kept, self.clocks, self.manager, None, now=False
            )
            self.started.append(started)
            return started

        current = self.started[-1] if self.started else None
        started = replace_sync(current, connect, resume, lambda: sync_connection.current(self.db))
        self.started.append(started)
        return started

    @property
    def syncing(self) -> Syncing:
        return self.started[-1]

    def round(self, qtbot: QtBot) -> Ended:
        with qtbot.waitSignal(self.syncing.round_shown, timeout=MS) as told:
            self.syncing.sync_now()
        ended = first_said(told)
        assert isinstance(ended, Ended)
        return ended

    def look(
        self,
        login: Login,
        moving: Callable[[str, int, int], None],
        renewed: Callable[[str], None],
    ) -> FirstLook | None:
        return look_first(self.path, DB_KEY, login, moving, renewed=renewed)

    def setup(self, keys: Keys) -> SyncSetup:
        return SyncSetup(
            lambda: self.started[-1] if self.started else None,
            keys.keys(),
            lambda: len(self.manager.listed_notes()),
            lambda: PAIRS,
            self.connect,
            lambda _left: None,
            self.look,
            lambda login: self.connect(login, True, only_the_cloud=True),
        )

    def end(self) -> None:
        for each in self.started:
            each.finish(0.0)
            self_wait_for_thread(each)
        for window in self.manager.windows:
            window.release()
        self.db.close()


def first_login(pc: Pc) -> Login:
    kept = sync_connection.current(pc.db)
    assert kept is not None
    return kept


def self_wait_for_thread(syncing: Syncing) -> None:
    deadline = threading.Event()
    for _ in range(100):
        if not syncing.runner.running:
            return
        deadline.wait(0.1)


def make_pc(tmp_path: Path, name: str) -> Pc:
    path = tmp_path / f"{name}.db"
    db = open_store(path, DB_KEY)
    clocks = Clocks()
    notes = NoteRepository(db, clocks.stamp, clocks.millis)
    manager = NoteManager(
        notes,
        idle_ms=10,
        max_ms=50,
        settings=Settings(db),
        layouts=LayoutRepository(db),
        labels=LabelRepository(db, clocks.stamp, clocks.millis),
        colors=ColorRepository(db, clocks.stamp, clocks.millis),
        versions=VersionRepository(db),
    )
    return Pc(db, notes, manager, clocks, path, [])


@pytest.mark.parametrize("joining", [True, False])
def test_connecting_keeps_the_login_and_starts_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, joining: bool
) -> None:
    calls: list[str] = []

    class Started:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            calls.append("made")

        def start(self) -> None:
            calls.append("start")

        def sync_now(self) -> None:
            calls.append("now")

    monkeypatch.setattr("stickle.app.syncing.Syncing", Started)
    pc = make_pc(tmp_path, "pc")
    login = Login(VAULT_ID, WEBDAV, "https://nas.example/dav", "u", "p", {1: bytes(32)})
    connect_sync(pc.db, pc.path, DB_KEY, login, joining, pc.clocks, pc.manager, None)
    assert sync_connection.current(pc.db) == login
    assert sync_state.joining(pc.db, VAULT_ID) is joining
    assert calls == ["made", "start", "now"]
    assert pc.clocks.cloud is not None
    pc.db.close()


def test_one_computer_turns_sync_on_and_another_joins_and_gets_its_note(
    qtbot: QtBot, tmp_path: Path, share: Path, keys: Keys
) -> None:
    first, second = make_pc(tmp_path, "first"), make_pc(tmp_path, "second")
    made = first.notes.create("made on the first computer")
    first.manager.open_stored()
    second.manager.open_stored()
    with webdav(share, PASSWORD) as server:
        one = TurnOnSync(first.setup(keys))
        one.show()
        bench = Bench(one, qtbot, [], FakeSyncing())
        bench.connect(on_server(server))
        bench.page(one.absent_page)
        bench.idle()
        assert first.clocks.cloud is None
        bench.press()
        bench.page(one.last_page)
        assert first.clocks.cloud is not None  # stamped by the cloud's time from now on
        qtbot.waitUntil(lambda: "On your other" in one.last_line.text(), timeout=MS)
        assert sync_connection.current(first.db) is not None
        one.reject()
        assert sync_state.joining(first.db, first_login(first).vault) is False

        other = TurnOnSync(second.setup(keys))
        other.show()
        bench = Bench(other, qtbot, [], FakeSyncing())
        bench.connect(on_server(server))
        bench.page(other.present_page)
        bench.idle()
        other.way_in.setText(RECOVERY)
        bench.press()
        bench.page(other.last_page)
        qtbot.waitUntil(lambda: "now sync too" in other.last_line.text(), timeout=MS)
        other.reject()
        got = second.notes.get(made.id)
        assert got is not None and got.body == "made on the first computer"
        assert first_login(second).vault == first_login(first).vault
        window = second.manager.window_for(made.id)
        assert isinstance(window, NoteWindow)
        first.end()
        second.end()


def files_of(share: Path) -> dict[str, bytes]:
    root = share / "share"
    return {
        str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()
    }


def texts(pc: Pc) -> list[str]:
    return sorted(note.body for note in pc.notes.live())


def first_has_made_the_folder(qtbot: QtBot, first: Pc, keys: Keys, server: Server) -> None:
    window = TurnOnSync(first.setup(keys))
    window.show()
    bench = Bench(window, qtbot, [], FakeSyncing())
    bench.connect(on_server(server))
    bench.page(window.absent_page)
    bench.idle()
    bench.press()
    qtbot.waitUntil(lambda: "On your other" in window.last_line.text(), timeout=MS)
    window.reject()


def second_sees_what_merging_would_make(
    qtbot: QtBot, second: Pc, keys: Keys, server: Server
) -> Bench:
    window = TurnOnSync(second.setup(keys))
    window.show()
    bench = Bench(window, qtbot, [], FakeSyncing())
    bench.connect(on_server(server))
    bench.page(window.present_page)
    bench.idle()
    window.way_in.setText(RECOVERY)
    bench.press()
    bench.page(window.preview_page)
    bench.idle()
    return bench


def test_a_computer_with_notes_merges_with_the_cloud_once_the_user_says_so(
    qtbot: QtBot, tmp_path: Path, share: Path, keys: Keys
) -> None:
    first, second = make_pc(tmp_path, "first"), make_pc(tmp_path, "second")
    for text in ("같은 글", "첫 PC의 글"):
        first.notes.create(text)
    for text in ("같은 글", "둘째 PC의 글"):
        second.notes.create(text)
    second.manager.open_stored()
    with webdav(share, PASSWORD) as server:
        first_has_made_the_folder(qtbot, first, keys, server)
        before = files_of(share)
        bench = second_sees_what_merging_would_make(qtbot, second, keys, server)
        window = bench.window
        assert window.preview_counts.text().splitlines() == [
            "2 note(s) on this computer",
            "2 note(s) in the cloud",
            "1 have the same text and become one.",
        ]
        shown = sorted(line.full_text() for line in window.recent_lines if not line.isHidden())
        assert shown == ["같은 글", "첫 PC의 글"]
        # Nothing kept, here or there, before the user chooses.
        assert sync_connection.current(second.db) is None
        assert second.clocks.cloud is None
        assert texts(second) == ["같은 글", "둘째 PC의 글"]
        assert files_of(share) == before
        bench.press()
        bench.page(window.last_page)
        qtbot.waitUntil(lambda: "now sync too" in window.last_line.text(), timeout=MS)
        window.reject()
    assert texts(second) == ["같은 글", "둘째 PC의 글", "첫 PC의 글"]  # 2 + 2 - 1
    assert sorted(each.text for each in second.manager.windows) == texts(second)
    first.end()
    second.end()


def test_keeping_only_the_cloud_notes_backs_up_what_was_typed_and_brings_in_the_clouds(
    qtbot: QtBot, tmp_path: Path, share: Path, keys: Keys
) -> None:
    first, second = make_pc(tmp_path, "first"), make_pc(tmp_path, "second")
    first.notes.create("첫 PC의 글")
    typed_in = second.notes.create("둘째 PC의 글").id
    second.notes.delete(second.notes.create("둘째 PC의 휴지통").id)
    second.manager.open_stored()
    with webdav(share, PASSWORD) as server:
        first_has_made_the_folder(qtbot, first, keys, server)
        bench = second_sees_what_merging_would_make(qtbot, second, keys, server)
        window = bench.window
        assert window.preview_counts.text().splitlines()[0] == "1 note(s) on this computer"
        typing = second.manager.window_for(typed_in)
        assert isinstance(typing, NoteWindow)
        typing.edit()
        typing.editor.insertPlainText(" 고침")  # not saved yet
        window.cloud_only_button.click()
        bench.press()  # straight on: what is typed is saved before the backup
        bench.page(window.last_page)
        qtbot.waitUntil(lambda: "now sync too" in window.last_line.text(), timeout=MS)
        window.reject()
    assert [note.body for note in second.notes.all()] == ["첫 PC의 글"]  # the trash too
    assert second.notes.deletion_records() == []
    assert [each.text for each in second.manager.windows] == ["첫 PC의 글"]
    assert sync_connection.current(second.db) is not None
    (backup,) = backups(second.path)
    kept = open_database(backup.path, DB_KEY, read_only=True)
    bodies = sorted(str(row[0]) for row in kept.execute("SELECT body FROM notes"))
    kept.close()
    assert bodies == ["둘째 PC의 글 고침", "둘째 PC의 휴지통"]
    first.end()
    second.end()


def going_on_again(qtbot: QtBot, pc: Pc, keys: Keys) -> Bench:
    """The window that turns sync on, from the server as pc keeps it."""
    window = TurnOnSync(pc.setup(keys), None, pc.syncing.kept_login())
    window.show()
    return Bench(window, qtbot, [], FakeSyncing())


def test_two_computers_through_a_big_change_and_a_stickle_folder_deleted_and_made_again(
    qtbot: QtBot, tmp_path: Path, share: Path, keys: Keys
) -> None:
    first, second = make_pc(tmp_path, "first"), make_pc(tmp_path, "second")
    made = [first.notes.create(f"메모 {n}").id for n in range(12)]
    with webdav(share, PASSWORD) as server:
        first_has_made_the_folder(qtbot, first, keys, server)
        joined = TurnOnSync(second.setup(keys))
        joined.show()
        bench = Bench(joined, qtbot, [], FakeSyncing())
        bench.connect(on_server(server))
        bench.page(joined.present_page)
        bench.idle()
        joined.way_in.setText(RECOVERY)
        bench.press()
        qtbot.waitUntil(lambda: "now sync too" in joined.last_line.text(), timeout=MS)
        joined.reject()
        assert len(texts(second)) == 12

        # A big change: asked about, and taken in only when the user says so.
        for note_id in made:
            first.notes.delete(note_id)
        assert first.round(qtbot).outcome.stopped is None
        assert second.round(qtbot).outcome.stopped is Stopped.BIG_CHANGE
        asking = SyncStopped(second.syncing, lambda: None, lambda _left: None)
        asking.show()
        assert asking.trash.toggle.text() == "12 note(s) would go to the trash"
        asking.trash.toggle.click()
        shown = sorted(
            asking.trash.lines.item(row).text() for row in range(asking.trash.lines.count())
        )
        assert shown == sorted(f"메모 {n}" for n in range(12))
        asking.second_button.click()  # not now
        assert len(texts(second)) == 12 and backups(second.path) == []
        asking = SyncStopped(second.syncing, lambda: None, lambda _left: None)
        asking.show()
        finished: list[int] = []
        asking.finished.connect(finished.append)
        asking.first_button.click()
        qtbot.waitUntil(lambda: finished != [], timeout=MS)
        assert texts(second) == [] and len(second.notes.deleted()) == 12
        assert len(backups(second.path)) == 1

        # The Stickle folder deleted: made again, from the second's notes.
        old = first_login(second).vault
        folder_deleted(share)
        assert second.round(qtbot).outcome.stopped is Stopped.VAULT_GONE
        again = going_on_again(qtbot, second, keys)
        again.page(again.window.absent_page)
        again.idle()
        again.press()
        again.page(again.window.last_page)
        qtbot.waitUntil(lambda: "password once" in again.window.last_line.text(), timeout=MS)
        again.window.reject()
        anew = first_login(second).vault
        assert anew != old
        target = target_of(server)
        assert read_vault_file(target.get(VAULT_FILE).data).vault == anew
        target.close()

        # The first finds it made anew, and goes on with it with the recovery key.
        assert first.round(qtbot).outcome.stopped is Stopped.VAULT_CHANGED
        again = going_on_again(qtbot, first, keys)
        again.page(again.window.present_page)
        again.idle()
        again.window.way_in.setText(RECOVERY)
        again.press()
        again.page(again.window.last_page)
        qtbot.waitUntil(lambda: "now sync too" in again.window.last_line.text(), timeout=MS)
        again.window.reject()
        assert first_login(first).vault == anew
        assert len(first.notes.all()) == 12  # the same notes, not two of each
        note = second.notes.create("둘째 PC의 새 메모")
        assert second.round(qtbot).outcome.stopped is None
        assert first.round(qtbot).outcome.stopped is None
        assert first.notes.get(note.id) is not None
    first.end()
    second.end()


def test_a_password_turned_down_stops_sync_until_one_typed_anew_is_taken(
    qtbot: QtBot, tmp_path: Path, share: Path, keys: Keys
) -> None:
    pc = make_pc(tmp_path, "pc")
    note = pc.notes.create("kept here meanwhile")
    with webdav(share, PASSWORD) as server:
        vault = folder_made(server)
        syncing = pc.connect(turned_down(server, vault), True)
        qtbot.waitUntil(lambda: syncing.status.stopped is Stopped.SIGN_IN, timeout=MS)
        assert first_login(pc).stopped == Stopped.SIGN_IN.value
        asked = len(server.asked)
        syncing.woke()  # what would bring a round about by itself, while it goes on
        syncing.runner.focused()
        syncing.runner.edited()
        qtbot.wait(1_000)
        assert len(server.asked) == asked  # the password turned down is not sent again

        again = Bench(
            TurnOnSync(pc.setup(keys), None, syncing.kept_login(), True), qtbot, [], FakeSyncing()
        )
        again.window.show()
        assert len(server.asked) == asked
        again.window.password.setText("wrong too")
        again.press()
        again.idle()
        assert "didn't accept" in again.said()
        assert first_login(pc).secret == "old" and pc.syncing is syncing  # as it was

        again.window.password.setText(PASSWORD)
        again.press()
        qtbot.waitUntil(lambda: closed(again.window), timeout=MS)
        kept = first_login(pc)
        assert (kept.secret, kept.stopped, kept.vault) == (PASSWORD, None, vault.vault)
        assert pc.syncing is not syncing
        assert pc.round(qtbot).outcome.stopped is None
        target = target_of(server)
        assert target.get(item_path(NOTES, note.id)).data  # it went up at last
        target.close()
    pc.end()


REAL_MS = 60_000


@pytest.mark.skipif(not account_given(), reason="needs a real WebDAV server")
def test_on_a_real_server_one_computer_turns_it_on_and_another_joins(
    qtbot: QtBot, tmp_path: Path, keys: Keys
) -> None:
    given = account()
    assert given is not None
    first, second = make_pc(tmp_path, "first"), make_pc(tmp_path, "second")
    made = first.notes.create("made on the first computer")
    own = second.notes.create("made on the second computer")  # what merging would make shown

    def up_to_the_folder(pc: Pc, address: str) -> TurnOnSync:
        window = TurnOnSync(pc.setup(keys))
        window.show()
        bench = Bench(window, qtbot, [], FakeSyncing())
        bench.to_server_page()
        bench.fill(address, given.password, given.user)
        bench.press()
        qtbot.waitUntil(lambda: window.back_button.isEnabled(), timeout=REAL_MS)
        if window.pages.current() is window.certificate_page:
            bench.press()
            qtbot.waitUntil(lambda: window.back_button.isEnabled(), timeout=REAL_MS)
        return window

    with folder_of_its_own() as target:
        address = target._address.text  # pyright: ignore[reportPrivateUsage]
        one = up_to_the_folder(first, address)
        assert one.pages.current() is one.absent_page
        one.next_button.click()
        qtbot.waitUntil(lambda: one.pages.current() is one.last_page, timeout=REAL_MS)
        qtbot.waitUntil(lambda: "On your other" in one.last_line.text(), timeout=REAL_MS)
        one.reject()

        other = up_to_the_folder(second, address)
        assert other.pages.current() is other.present_page
        other.way_in.setText(RECOVERY)
        other.next_button.click()
        qtbot.waitUntil(lambda: other.pages.current() is other.preview_page, timeout=REAL_MS)
        qtbot.waitUntil(lambda: other.back_button.isEnabled(), timeout=REAL_MS)
        assert other.preview_counts.text().splitlines()[:2] == [
            "1 note(s) on this computer",
            "1 note(s) in the cloud",
        ]
        assert sync_connection.current(second.db) is None
        other.next_button.click()  # merge
        qtbot.waitUntil(lambda: other.pages.current() is other.last_page, timeout=REAL_MS)
        qtbot.waitUntil(lambda: "now sync too" in other.last_line.text(), timeout=REAL_MS)
        other.reject()
        got = second.notes.get(made.id)
        assert got is not None and got.body == "made on the first computer"
        assert second.notes.get(own.id) is not None
        first.end()
        second.end()


@pytest.mark.skipif(not account_given(), reason="needs a real WebDAV server")
def test_on_a_real_server_a_stickle_folder_deleted_is_made_again(
    qtbot: QtBot, tmp_path: Path, keys: Keys
) -> None:
    given = account()
    assert given is not None
    pc = make_pc(tmp_path, "pc")
    note = pc.notes.create("made before the folder went")
    with folder_of_its_own() as target:
        address = target._address  # pyright: ignore[reportPrivateUsage]
        window = TurnOnSync(pc.setup(keys))
        window.show()
        bench = Bench(window, qtbot, [], FakeSyncing())
        bench.to_server_page()
        bench.fill(address.text, given.password, given.user)
        bench.press()
        qtbot.waitUntil(lambda: window.pages.current() is window.absent_page, timeout=REAL_MS)
        qtbot.waitUntil(lambda: window.next_button.isEnabled(), timeout=REAL_MS)
        window.next_button.click()
        qtbot.waitUntil(lambda: "On your other" in window.last_line.text(), timeout=REAL_MS)
        window.reject()
        old = first_login(pc).vault

        gone = target._ask("DELETE", f"{address.path}/Stickle/")  # pyright: ignore[reportPrivateUsage]
        assert gone.status in (200, 204), gone.status
        with qtbot.waitSignal(pc.syncing.round_shown, timeout=REAL_MS) as told:
            pc.syncing.sync_now()
        ended = first_said(told)
        assert isinstance(ended, Ended) and ended.outcome.stopped is Stopped.VAULT_GONE

        again = going_on_again(qtbot, pc, keys)
        qtbot.waitUntil(
            lambda: again.window.pages.current() is again.window.absent_page, timeout=REAL_MS
        )
        qtbot.waitUntil(lambda: again.window.next_button.isEnabled(), timeout=REAL_MS)
        again.window.next_button.click()
        qtbot.waitUntil(lambda: "password once" in again.window.last_line.text(), timeout=REAL_MS)
        again.window.reject()
        anew = first_login(pc).vault
        assert anew != old
        assert read_vault_file(target.get(VAULT_FILE).data).vault == anew
        other = another_way_in(target)
        assert join(other, RECOVERY_KEY, RECOVERY).vault == anew
        other.close()
        assert pc.notes.get(note.id) is not None
        pc.end()


@pytest.mark.skipif(not account_given(), reason="needs a real WebDAV server")
def test_on_a_real_server_a_password_typed_anew_carries_on(
    qtbot: QtBot, tmp_path: Path, keys: Keys
) -> None:
    """No wrong password goes to this server: it counts them, and may block the
    account. A stop for one turned down is set as kept, as a round would."""
    given = account()
    assert given is not None
    pc = make_pc(tmp_path, "pc")
    pc.notes.create("made before the password was asked for")
    with folder_of_its_own() as target:
        address = target._address  # pyright: ignore[reportPrivateUsage]
        window = TurnOnSync(pc.setup(keys))
        window.show()
        bench = Bench(window, qtbot, [], FakeSyncing())
        bench.to_server_page()
        bench.fill(address.text, given.password, given.user)
        bench.press()
        qtbot.waitUntil(lambda: window.pages.current() is window.absent_page, timeout=REAL_MS)
        qtbot.waitUntil(lambda: window.next_button.isEnabled(), timeout=REAL_MS)
        window.next_button.click()
        qtbot.waitUntil(lambda: "On your other" in window.last_line.text(), timeout=REAL_MS)
        window.reject()
        vault = first_login(pc).vault

        sync_connection.set_stopped(pc.db, Stopped.SIGN_IN.value)
        kept = pc.syncing.kept_login()
        assert kept.stopped == Stopped.SIGN_IN.value
        again = TurnOnSync(pc.setup(keys), None, kept, True)
        again.show()
        assert again.password.text() == ""
        again.password.setText(given.password)
        again.next_button.click()
        qtbot.waitUntil(lambda: closed(again), timeout=REAL_MS)
        kept = first_login(pc)
        assert (kept.stopped, kept.vault) == (None, vault)
        with qtbot.waitSignal(pc.syncing.round_shown, timeout=REAL_MS) as told:
            pc.syncing.sync_now()
        ended = first_said(told)
        assert isinstance(ended, Ended) and ended.outcome.stopped is None
        pc.end()


OWN_RECOVERY = recovery.generate()
OWN_PAIRS = {
    RECOVERY_KEY: recovery.make_recovery_slot(DB_KEY, OWN_RECOVERY, "2026-11-01T00:00:00Z"),
}


def join_with_pairs(
    qtbot: QtBot,
    second: Pc,
    keys: Keys,
    server: Server,
    pairs: dict[str, SealedSlot],
    kept_for: Callable[[bytes], bool] = lambda _public: True,
    by_key: bool = True,
) -> tuple[TurnOnSync, list[bytes]]:
    """The second computer, with pairs of its own, joins the folder: its last page."""
    kept: list[bytes] = []
    setup = dataclasses.replace(
        second.setup(keys),
        pairs=lambda: pairs,
        secret_notes_kept_for=kept_for,
        keep_recovery_key=kept.append,
    )
    window = TurnOnSync(setup)
    window.show()
    bench = Bench(window, qtbot, [], FakeSyncing())
    bench.connect(on_server(server))
    bench.page(window.present_page)
    bench.idle()
    if not by_key:
        window.by_password.setChecked(True)
    window.way_in.setText(RECOVERY if by_key else SPARE)
    bench.press()
    bench.page(window.last_page)
    return window, kept


def test_joining_says_this_computer_now_opens_with_the_others_recovery_key(
    qtbot: QtBot, tmp_path: Path, share: Path, keys: Keys
) -> None:
    first, second = make_pc(tmp_path, "first"), make_pc(tmp_path, "second")
    with webdav(share, PASSWORD) as server:
        first_has_made_the_folder(qtbot, first, keys, server)
        window, kept = join_with_pairs(qtbot, second, keys, server, OWN_PAIRS)

        said = window.keys_line.text()
        assert window.keys_line.isVisible()
        assert said == (
            "This computer now opens with the same recovery key as your other computers, so"
            " you can throw its old one away. It also uses the same spare password as your"
            " other computers."
        )
        assert kept == [PAIRS[RECOVERY_KEY].public]  # typed: the user has it
        window.reject()
        first.end()
        second.end()


def test_joining_with_secret_notes_says_to_keep_the_old_recovery_key(
    qtbot: QtBot, tmp_path: Path, share: Path, keys: Keys
) -> None:
    first, second = make_pc(tmp_path, "first"), make_pc(tmp_path, "second")
    with webdav(share, PASSWORD) as server:
        first_has_made_the_folder(qtbot, first, keys, server)
        own = {RECOVERY_KEY: OWN_PAIRS[RECOVERY_KEY], MASTER_PASSWORD: PAIRS[MASTER_PASSWORD]}
        window, _kept = join_with_pairs(
            qtbot, second, keys, server, own, lambda public: public != PAIRS[RECOVERY_KEY].public
        )

        assert window.keys_line.text() == (
            "This computer now opens with the same recovery key as your other computers."
            " Until you next open its secret notes, though, they still open with the old"
            " recovery key, so don't throw it away yet."
        )  # the spare password the same: not told
        window.reject()
        first.end()
        second.end()


def test_joining_with_the_spare_password_marks_no_recovery_key_kept(
    qtbot: QtBot, tmp_path: Path, share: Path, keys: Keys
) -> None:
    first, second = make_pc(tmp_path, "first"), make_pc(tmp_path, "second")
    with webdav(share, PASSWORD) as server:
        first_has_made_the_folder(qtbot, first, keys, server)
        window, kept = join_with_pairs(qtbot, second, keys, server, PAIRS, by_key=False)

        assert kept == []
        assert window.keys_line.text() == "" and not window.keys_line.isVisible()  # the same
        window.reject()
        first.end()
        second.end()


def test_a_spare_password_only_this_computer_has_is_said_to_be_everyones(
    qtbot: QtBot, tmp_path: Path, share: Path, keys: Keys
) -> None:
    first, second = make_pc(tmp_path, "first"), make_pc(tmp_path, "second")
    only_recovery = {RECOVERY_KEY: PAIRS[RECOVERY_KEY]}
    with webdav(share, PASSWORD) as server:
        window = TurnOnSync(dataclasses.replace(first.setup(keys), pairs=lambda: only_recovery))
        window.show()
        bench = Bench(window, qtbot, [], FakeSyncing())
        bench.connect(on_server(server))
        bench.page(window.absent_page)
        bench.idle()
        bench.press()
        qtbot.waitUntil(lambda: "On your other" in window.last_line.text(), timeout=MS)
        assert not window.keys_line.isVisible()  # made, not joined: nothing taken
        window.reject()

        joined, _ = join_with_pairs(qtbot, second, keys, server, PAIRS)

        assert joined.keys_line.text() == (
            "Your other computers now use this computer's spare password too."
        )
        joined.reject()
        first.end()
        second.end()
