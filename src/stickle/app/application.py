"""Application start-up."""

import contextlib
import functools
import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import apsw
from PySide6.QtCore import (
    QLocale,
    QMessageLogContext,
    QObject,
    Qt,
    QTimer,
    QtMsgType,
    qInstallMessageHandler,
)
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from stickle import __version__
from stickle.app.app_icon import make_icon
from stickle.app.app_list import icon_png, offer_app_list
from stickle.app.backups import BackupAccess, DailyBackups
from stickle.app.cloud_folder_notice import InCloudFolder, in_cloud_folder
from stickle.app.data_menu import DataAccess
from stickle.app.first_run import welcome
from stickle.app.fonts import ensure_korean_font
from stickle.app.full_screen import FullScreenWatch
from stickle.app.i18n import Translations
from stickle.app.import_dialog import ImportAccess
from stickle.app.instance_server import InstanceServer
from stickle.app.master_password import MasterPasswords
from stickle.app.missed_reminders import MissedDialog
from stickle.app.notes import NoteManager
from stickle.app.perf import SAMPLE_NOTE, PerfMode, open_storage_like_startup
from stickle.app.placement import monitors
from stickle.app.protection_changes import ProtectionChanges
from stickle.app.recovery_key_dialog import RecoveryKeys
from stickle.app.recovery_offer import RecoveryOffer
from stickle.app.reminders import ReminderKeeper, system_zone
from stickle.app.secret_dialogs import Matching, SecretPasswords
from stickle.app.shortcuts import GlobalShortcuts, no_portal
from stickle.app.signals import SignalWatcher
from stickle.app.startup import open_notes
from stickle.app.stickle_window import StickleWindow
from stickle.app.sync_display import SyncDisplay
from stickle.app.sync_setup import SyncSetup
from stickle.app.tray import Tray
from stickle.app.update_check import UpdateCheck
from stickle.app.whats_new import give_news
from stickle.core.clock import Clock, Clocks, stamp_of, utc_now
from stickle.core.layout import Place, Rect, place_of
from stickle.crypto.keyfile import KeyFileError, WrongPasswordError
from stickle.crypto.recovery import WrongRecoveryKeyError, pair_id
from stickle.crypto.recovery import generate as generate_recovery_key
from stickle.crypto.secret_notes import RESET, NotKeptForRecoveryKeyError, seal_text
from stickle.data import sync_connection, sync_state
from stickle.data.backups import (
    backups,
    cancel_restore,
    contents,
    keep_key_state,
    keep_secret_notes_secret,
    old_secret_texts,
    secret_notes_known,
    stage_restore,
    take,
)
from stickle.data.colors import ColorRepository
from stickle.data.database import WrongKeyError
from stickle.data.export import ExportResult, SecretExport, export_all
from stickle.data.going_back import GoneBack, keep_sync_state
from stickle.data.labels import LabelRepository
from stickle.data.layouts import LayoutRepository
from stickle.data.notes import NoteRepository
from stickle.data.record_state import device_name
from stickle.data.reminders import ReminderRepository
from stickle.data.schema import MigrationError, latest_version
from stickle.data.settings import (
    CLOUD_FOLDER_TOLD,
    GOING_BACK_FAILED,
    RECOVERY_KEY_KEPT,
    KeptRecoveryKey,
    Settings,
)
from stickle.data.startup import StartupSettings
from stickle.data.versions import VersionRepository
from stickle.importers.base import ImportResult
from stickle.importers.bring_in import BroughtIn, bring_in, new_notes
from stickle.importers.sources import Source, found_here, recognise
from stickle.importers.stickle_export import (
    BroughtExport,
    StickleExport,
    StickleExportResult,
    bring_in_export,
    new_in_export,
    secrets_waiting,
)
from stickle.platform.autostart import AUTOSTART_FLAG, Autostart, this_computers_autostart
from stickle.platform.clipboard import take_back_secret
from stickle.platform.cloud_folders import cloud_folders, folder_holding
from stickle.platform.full_screen import full_screen_source
from stickle.platform.hotkeys import Portal, desktop_portal
from stickle.platform.instance import FIND, NEW_NOTE, NEXT_VIEW, SET_ASIDE
from stickle.platform.linux.appimage import (
    AppMenuEntry,
    mounted_appdir,
    point_launcher,
    read_mapped_files,
    running_appimage,
)
from stickle.platform.linux.display import preferred_qt_platform
from stickle.platform.power import watch_sleep
from stickle.platform.session import watch_session
from stickle.platform.updates import updated_by_its_store
from stickle.unlock import Unlock

if TYPE_CHECKING:
    from stickle.app.syncing import Syncing, TakeKeys
    from stickle.sync.engine import FirstLook
    from stickle.sync.keys import Follow
    from stickle.sync.secret_key import SecretFollow, SecretOther
    from stickle.sync.targets.dropbox import App as DropboxApp
    from stickle.sync.targets.onedrive import App as OneDriveApp

APP_ID = "co.linkro.stickle"


def report_ready(perf: PerfMode, manager: NoteManager) -> None:
    perf.mark("drawn")
    print(perf.ready_line(), flush=True)
    if perf.blur:
        # Idle as when the user works elsewhere: no text cursor blinking.
        for window in manager.windows:
            window.editor.clearFocus()


log = logging.getLogger(__name__)
_ended_by_signal = False
_restore_staged = False
# What the line telling of going back says, on a computer that syncs (else None).
_going_back: GoneBack | None = None
# The staged copy made to go on as sync is now before quitting (on a computer
# that does not sync: its failure then said in the window that asked).
_sync_state_kept = False
# Seconds a request still out at the end may take to come back before the
# backup is put in place (it takes no more than its own time, 30 per step).
SYNC_END_WAIT = 60.0


def ended_by_signal() -> bool:
    """Whether the last run was ended by a signal (a logout, a shutdown, kill)."""
    return _ended_by_signal


def restore_staged() -> bool:
    """Whether the run ended to go back to a backup: once the database is closed,
    the staged copy is to take its place (finish_restore) and Stickle to start again."""
    return _restore_staged


def go_back_to(
    backup: Path,
    manager: NoteManager,
    connection: apsw.Connection,
    database: Path,
    key: bytes,
    quit_app: Callable[[], object],
    clock: Clock = utc_now,
    secret_key: bytes | None = None,
    clocks: Clocks | None = None,
) -> bool:
    """Back up the notes as they are, stage the backup and quit to put it in place.
    The notes secret now stay secret in it: their earlier text there sealed with
    secret_key, or, without it, their text as it is now; what goes with the key
    files stays as it is now. Sync goes on from it as it is now, once it has
    ended (finish_going_back); on a computer that does not sync, at once. False,
    with nothing changed, if the copies could not be made."""
    global _restore_staged, _going_back, _sync_state_kept
    manager.save_all()
    _sync_state_kept = False
    seal = None if secret_key is None else functools.partial(seal_text, secret_key)
    try:
        taken = next((each.taken for each in backups(database) if each.path == backup), None)
        before = take(connection, database, clock, before_restore=True)
        stage_restore(database, backup)
        # Its secret notes told as sealed with the key of then first: those
        # sealed next, with the key of now, say so.
        keep_key_state(database, key, connection)
        kept = keep_secret_notes_secret(database, key, secret_notes_known(connection), seal)
        if sync_connection.current(connection) is None:  # no sync to wait for
            keep_sync_state(database, key, connection, (clocks or Clocks()).millis())
            _sync_state_kept = True
    except (OSError, apsw.Error, WrongKeyError, MigrationError) as error:
        cancel_restore(database)
        log.error("could not go back to a backup: %s", type(error).__name__)
        return False
    if kept:
        how = "their earlier text sealed" if seal is not None else "as they are now"
        log.info("%d secret notes kept secret in the backup, %s", kept, how)
    log.info("going back to a backup: starting again")
    _going_back = None if taken is None else GoneBack(stamp_of(taken), before.name)
    _restore_staged = True
    QTimer.singleShot(0, quit_app)
    return True


def finish_going_back(
    connection: apsw.Connection,
    database: Path,
    key: bytes,
    syncing: Syncing | None,
    clocks: Clocks,
) -> None:
    """Last, before the database is closed to put the backup staged in its place:
    once sync has ended, the copy goes on with sync as the database has it now,
    and what changed since the backup goes to every computer that syncs
    (stickle.data.going_back). If it cannot, the backup is not put in place,
    and the notes stay as they are: said at the next start."""
    if _sync_state_kept:  # before quitting (go_back_to)
        return
    if syncing is not None and not syncing.ended(SYNC_END_WAIT):
        log.error("going back to a backup: sync did not end, the backup is not put in place")
        _give_up_going_back(connection, database)
        return
    try:
        keep_sync_state(database, key, connection, clocks.millis(), _going_back)
    except (OSError, apsw.Error, WrongKeyError, MigrationError) as error:
        why = type(error).__name__
        log.error("going back to a backup: %s, the backup is not put in place", why)
        _give_up_going_back(connection, database)


def _give_up_going_back(connection: apsw.Connection, database: Path) -> None:
    cancel_restore(database)
    try:
        Settings(connection).set(GOING_BACK_FAILED, True)
    except apsw.Error as error:
        log.error("could not keep that going back failed: %s", type(error).__name__)


def data_access(
    manager: NoteManager,
    connection: apsw.Connection,
    database: Path,
    key: bytes,
    quit_app: Callable[[], object],
    secret_key_copies: Callable[[], dict[str, object] | None] = lambda: None,
    recovery_pair: Callable[[], dict[str, object] | None] = lambda: None,
    clocks: Clocks | None = None,
) -> DataAccess:
    """What the Data menu does with the notes database."""
    clocks = clocks or Clocks()

    def export(folder: Path, secret: SecretExport) -> ExportResult:
        manager.save_all()  # what is being typed goes out too
        return export_all(connection, folder, __version__, secret=secret)

    def secret_notes() -> int:
        return sum(note.secret for note in manager.listed_notes() + manager.trash_notes())

    def old_texts(backup: Path) -> int:
        """Not known, 0: going back then keeps those notes as they are now."""
        try:
            return old_secret_texts(backup, key, secret_notes_known(connection))
        except (OSError, apsw.Error, WrongKeyError) as error:
            log.warning("could not look into a backup: %s", type(error).__name__)
            return 0

    def open_secret_notes(password: str) -> list[bytes]:
        """Every key the password opens: this computer's and those it was
        sealed with before, the others' kept beside it (not matched yet)."""
        secrets = manager.secrets
        if secrets is None:
            raise WrongPasswordError("no secret notes here")
        keys: list[bytes] = []
        with contextlib.suppress(WrongPasswordError):
            here = secrets.open(password)
            keys += [here, *secrets.old_keys(here).values()]
        matching = secrets.matching
        number = None if matching is None else matching.target()
        if matching is not None and number is not None:
            with contextlib.suppress(WrongPasswordError):
                keys.append(matching.open_other(number, password))
        if not keys:
            raise WrongPasswordError("not their password")
        return keys

    def place_for(rect: Rect) -> tuple[int, Place] | None:
        """Where a note brought in goes: where it was, if that is on a screen now."""
        screens = monitors()
        x, y = rect.x + rect.width / 2, rect.y + min(rect.height, 20) / 2
        if not any(screen.geometry.contains(x, y) for screen in screens):
            return None  # placed as a new note is
        return len(screens), place_of(rect, screens)

    def bring(source: Source, result: ImportResult, line: str | None) -> BroughtIn:
        manager.save_all()
        brought = bring_in(
            source.name,
            result,
            connection,
            place_for,
            clocks.stamp,
            source_line=line,
            millis=clocks.millis,
        )
        manager.open_brought_in(brought.note_ids)
        return brought

    def new_in(source: Source, result: ImportResult) -> int:
        if isinstance(result, StickleExportResult) and result.export is not None:
            return new_in_export(result.export, connection)
        return new_notes(source.name, result, connection)

    def bring_export(
        export: StickleExport, old_keys: Sequence[bytes], new_key: bytes | None
    ) -> BroughtExport:
        manager.save_all()
        brought = bring_in_export(
            export, connection, old_keys, new_key, clocks.stamp, millis=clocks.millis
        )
        manager.open_brought_in(brought.note_ids)
        manager.own_colors_changed.emit()  # its own colours may have come too
        if manager.reminders is not None:
            manager.reminders.follow_texts()  # reminders written in their text
        return brought

    return DataAccess(
        backups=BackupAccess(
            available=lambda: backups(database),
            contents=lambda path: contents(path, key, latest_version()),
            restore=lambda path, secret_key: go_back_to(
                path,
                manager,
                connection,
                database,
                key,
                quit_app,
                secret_key=secret_key,
                clocks=clocks,
            ),
            old_secret_texts=old_texts,
            secrets=lambda: manager.secrets,
            syncs=lambda: sync_connection.current(connection) is not None,
        ),
        export=export,
        importing=ImportAccess(
            found=lambda: found_here(Path.home()),
            recognise=recognise,
            new_notes=new_in,
            bring_in=bring,
            bring_in_export=bring_export,
            secrets_waiting=lambda export: secrets_waiting(export, connection),
            secret_key_here=manager.secret_key_here,
        ),
        secret_notes=secret_notes,
        open_secret_notes=open_secret_notes,
        secret_key_copies=secret_key_copies,
        recovery_pair=recovery_pair,
    )


QT_LOG_LEVELS = {
    QtMsgType.QtDebugMsg: logging.DEBUG,
    QtMsgType.QtInfoMsg: logging.INFO,
    QtMsgType.QtWarningMsg: logging.WARNING,
    QtMsgType.QtCriticalMsg: logging.ERROR,
    QtMsgType.QtFatalMsg: logging.CRITICAL,
}


# Warnings Qt gives that say nothing is wrong with Stickle, kept out of the log's warnings.
HARMLESS_QT_WARNINGS = (
    # Qt registers with the desktop portal, which knows the app already on some
    # desktops; Stickle uses nothing the registration is for.
    "Failed to register with host portal",
    # Qt's bridge to a Linux screen reader, as it asks about windows already gone
    # or about what Qt does not offer: tens of thousands an hour while one runs,
    # which pushed the rest of the log out of its files.
    "Could not find accessible on path",
    "Received text event for invalid interface",
    "Subscription string not handled",
    "AtSpiAdaptor::applicationInterface does not implement",
)


def log_qt_message(kind: QtMsgType, _context: QMessageLogContext, message: str) -> None:
    level = QT_LOG_LEVELS.get(kind, logging.WARNING)
    if level == logging.WARNING and message.startswith(HARMLESS_QT_WARNINGS):
        level = logging.DEBUG
    logging.getLogger("qt").log(level, "%s", message)


def connect_stickle_window(
    window: StickleWindow,
    manager: NoteManager,
    tray: Tray | None,
    quit_app: Callable[[], object],
) -> None:
    """When the Stickle window opens, and when closing it ends the app.

    With a tray, the app stays in it when every note is hidden, and the tray's
    menu opens the window (a double click on the icon makes a new note, see
    Tray). Without one there would be no way back,
    so the window opens saying all notes are hidden, and closing it quits;
    closing it while the notes are set aside brings them back.
    """
    if tray is not None:
        tray.open_window_action.triggered.connect(lambda: window.open())
        tray.guide_action.triggered.connect(window.guide.open)
        tray.about_action.triggered.connect(window.about.present)
        tray.feedback_action.triggered.connect(window.about.report)
        tray.find_action.triggered.connect(window.finder.open)
        tray.data_menu.menuAction().setVisible(not window.data_button.isHidden())
        tray.import_action.triggered.connect(window.bring_in)
        tray.export_action.triggered.connect(window.export_all)
        tray.restore_backup_action.triggered.connect(window.restore_backup)
        tray.settings_action.triggered.connect(lambda: window.open_settings())
        tray.sync_action.triggered.connect(lambda: window.open_standing())
        return

    manager.last_note_closed.connect(lambda: window.open(notice=True))

    def window_closed() -> None:
        if manager.set_aside:
            # Without a tray, nothing else on screen would lead back to them.
            manager.bring_back()
        elif not manager.windows:
            quit_app()

    window.closed.connect(window_closed)

    def notes_changed() -> None:
        if manager.windows:
            window.show_notice(False)  # a note is back: the notice no longer holds

    manager.changed.connect(notes_changed)


def connect_missed(keeper: ReminderKeeper, window: StickleWindow, tray: Tray) -> MissedDialog:
    """The reminders gone by unrung: their window, shown once when some are found
    as Stickle starts or the computer wakes, and from the line saying how many
    are left in the tray's menu and at the top of Stickle Manager."""
    dialog = MissedDialog(keeper)

    def count() -> None:
        tray.set_missed(len(keeper.missed))
        window.set_missed(len(keeper.missed))

    keeper.missed_changed.connect(count)
    # Out of what found them (a save, a check): a window of its own.
    keeper.missed_found.connect(lambda: QTimer.singleShot(0, dialog.present))
    tray.missed_action.triggered.connect(dialog.present)
    window.missed_button.clicked.connect(dialog.present)
    return dialog


def answer_request(asked: bytes, manager: NoteManager, window: StickleWindow) -> None:
    """Do what a command line asked (see stickle.platform.instance)."""
    if asked == NEW_NOTE:
        manager.quick_note()
    elif asked == SET_ASIDE:
        manager.switch_set_aside()
    elif asked == FIND:
        window.finder.open()
    elif asked == NEXT_VIEW:
        manager.next_view()
    else:
        window.open()


def fits_any(_key: bytes) -> bool:
    return True


def login_here(connection: apsw.Connection) -> sync_connection.Login | None:
    """How this device syncs, if it does. Whatever is wrong with what is kept of
    it, the notes still open."""
    try:
        return sync_connection.current(connection)
    except (apsw.Error, ValueError, KeyError, TypeError) as error:
        log.error("sync is not started: %s", type(error).__name__)
        return None


def connect_sync(
    connection: apsw.Connection,
    store: Path,
    key: bytes,
    login: sync_connection.Login,
    joining: bool,
    clocks: Clocks,
    manager: NoteManager,
    reminders: ReminderKeeper | None,
    display: SyncDisplay | None = None,
    only_the_cloud: bool = False,
    take_keys: TakeKeys | None = None,
) -> Syncing:
    """Sync turned on while the app runs: how to reach the cloud kept, this run
    stamping things by the cloud's time from now on, and a first round at once.
    joining: the vault was there before this device. display: told of it.
    only_the_cloud: joining, this device's notes go first, what is typed saved
    and a backup made before (if that fails, nothing is kept or let go of),
    and taken away together with keeping the login. take_keys: what takes the
    vault's recovery key and master password here (the first round brings them)."""
    from stickle.sync.engine import cloud_only, joined

    gone: list[str] = []
    if only_the_cloud:
        manager.save_all()
        notes = NoteRepository(connection, clocks.stamp, clocks.millis)
        gone = [note.id for note in notes.all()]
        cloud_only(
            connection,
            notes,
            login.vault,
            lambda: take(connection, store),
            lambda: sync_connection.keep(connection, login),
        )
    else:
        with connection:
            if joining:
                joined(connection, login.vault)
            sync_connection.keep(connection, login)
    if gone:
        manager.let_go(gone)
        if reminders is not None:
            reminders.take_in(gone)
    started = start_sync(
        connection, store, key, login, clocks, manager, reminders, display, take_keys=take_keys
    )
    # For a report of a problem: sync turned off is told from sync gone quiet.
    log.info("sync: turned on (%s)", login.kind)
    return started


def start_sync(
    connection: apsw.Connection,
    store: Path,
    key: bytes,
    login: sync_connection.Login,
    clocks: Clocks,
    manager: NoteManager,
    reminders: ReminderKeeper | None,
    display: SyncDisplay | None = None,
    now: bool = True,
    take_keys: TakeKeys | None = None,
) -> Syncing:
    """Rounds for login, as kept, from now on; now: a first one at once."""
    from stickle.app.syncing import Syncing as SyncRun
    from stickle.app.syncing import cloud_time

    started = SyncRun(
        connection,
        store,
        key,
        login,
        cloud_time(connection, clocks),
        manager,
        reminders,
        take_keys=take_keys,
    )
    started.start()
    if now:
        started.sync_now()
    if display is not None:
        display.follow(started)
    return started


def replace_sync(
    current: Syncing | None,
    connect: Callable[[], Syncing],
    resume: Callable[[sync_connection.Login], Syncing],
    kept: Callable[[], sync_connection.Login | None],
) -> Syncing:
    """Another connection in place of current (another vault, a certificate
    trusted anew): current ends first, so that nothing of it is written once the
    other is kept. If connecting fails, current's connection, still kept, goes
    on as it was."""
    if current is None:
        return connect()
    current.end()
    try:
        return connect()
    except Exception:
        login = kept()
        if login is not None:
            resume(login)
        raise


# Asked to end the session and still running this long after: it went on.
SESSION_GOES_ON_MS = 2 * 60 * 1000


class SessionEnding(QObject):
    """Whether the session is ending (a logout, a shutdown, an update): what
    waits to go to the cloud then gets no time when Stickle quits, the system
    being about to end it. Another program may cancel a logout: it is over once
    Stickle is used again, or a while after, still running."""

    def __init__(self, app: QGuiApplication) -> None:
        super().__init__(app)
        self.ending = False
        self._goes_on = QTimer(self)
        self._goes_on.setSingleShot(True)
        self._goes_on.setInterval(SESSION_GOES_ON_MS)
        self._goes_on.timeout.connect(self._over)
        app.applicationStateChanged.connect(self._state_changed)

    def asked(self) -> None:
        """The system asks the session to end; another program may cancel it."""
        self.ending = True
        self._goes_on.start()

    def ends(self) -> None:
        """Ending for certain (closing for an update)."""
        self.ending = True
        self._goes_on.stop()

    def _state_changed(self, state: Qt.ApplicationState) -> None:
        if state == Qt.ApplicationState.ApplicationActive and self._goes_on.isActive():
            self._over()

    def _over(self) -> None:
        self._goes_on.stop()
        if self.ending:
            self.ending = False
            log.info("the session goes on")


class SyncSwitch:
    """This run's sync (None: off), and turning it on, to another connection
    and off. What shows it (the tray, the settings window's connection section)
    reads it from here as it is told to follow it: so it is the one running by
    then, never the one it took the place of."""

    def __init__(self, display: SyncDisplay | None = None) -> None:
        self.syncing: Syncing | None = None
        self.display = display

    def _now(self, syncing: Syncing) -> Syncing:
        self.syncing = syncing
        if self.display is not None:
            self.display.follow(syncing)
        return syncing

    def replace(
        self,
        connect: Callable[[], Syncing],
        resume: Callable[[sync_connection.Login], Syncing],
        kept: Callable[[], sync_connection.Login | None],
    ) -> Syncing:
        """Another connection in place of the one before (see replace_sync);
        connect and resume tell no display: this does, once it is in place."""
        return self._now(
            replace_sync(self.syncing, connect, lambda login: self._now(resume(login)), kept)
        )

    def off(self, left: Syncing, connection: apsw.Connection, clocks: Clocks) -> None:
        """left turned off (see disconnect_sync): only if it is the one running,
        not one another connection has taken the place of since."""
        if left is not self.syncing:
            return
        self.syncing = None
        disconnect_sync(connection, left, clocks, self.display)


def disconnect_sync(
    connection: apsw.Connection,
    syncing: Syncing,
    clocks: Clocks,
    display: SyncDisplay | None = None,
) -> None:
    """Sync turned off while the app runs: nothing kept of how to reach the
    cloud, and this run going by this computer's clock again. display: told of it."""
    sync_connection.forget(connection)
    clocks.cloud = None
    syncing.left()  # its vault put away once nothing of it writes any more
    if display is not None:
        display.follow(None)
    log.info("sync: turned off")


def let_go_of_other_vaults(connection: apsw.Connection) -> None:
    """What is kept of the vaults this device does not sync with, let go of
    (stickle.data.sync_state.let_go_of_others); else at the next start."""
    try:
        with connection:
            sync_state.let_go_of_others(connection, sync_connection.vault_kept(connection))
    except apsw.Error as error:
        log.warning("sync: could not let go of other vaults: %s", type(error).__name__)


def before_sleep(manager: NoteManager, syncing: Syncing | None) -> None:
    """The computer about to sleep: what is typed saved, secret notes locked,
    and what waits to go up sent now, in what time the system gives (else a
    change made just before is only here, and edited elsewhere meanwhile, a
    conflict copy as this one wakes)."""
    log.info("saving before sleep")
    manager.save_all()
    manager.lock_secret_notes()
    if syncing is not None:
        syncing.hurry()


def round_for_a_change(switch: SyncSwitch) -> None:
    """What protects the notes changed here (a password, a recovery key): a
    round at once, for the other computers to have it before it is typed there."""
    if switch.syncing is not None:
        switch.syncing.sync_now()


def sync_lines(syncing: Syncing | None) -> Sequence[str]:
    """What a report of a problem says of sync: nothing if this device does not sync."""
    return () if syncing is None else syncing.feedback_lines()


def kept_recovery_key(unlock: Unlock, settings: Settings) -> KeptRecoveryKey:
    return KeptRecoveryKey(settings, lambda: unlock.recovery_key_id)


class KeysHere:
    """What takes the vault's recovery key or master password for these notes'
    own, on the app's thread, as a round brings it (stickle.sync.keys): B's
    slot written, then agreed on with the vault; one made on another computer
    told at once (told: how, once the window is there), this computer's own
    taken for the others' on joining told later, as a change made here. Then
    the vault's secret notes' key, in C, as stickle.sync.secret_key brings it:
    a password set on another computer told at once too."""

    def __init__(
        self, unlock: Unlock, connection: apsw.Connection, changes: ProtectionChanges | None
    ) -> None:
        self._unlock = unlock
        self._connection = connection
        self._changes = changes
        self.told: Callable[[], object] = lambda: None

    def __call__(
        self,
        vault: str,
        follows: Sequence[Follow],
        secret: Sequence[SecretFollow | SecretOther] = (),
    ) -> None:
        from stickle.data import sync_keys
        from stickle.sync.keys import JOINED
        from stickle.sync.secret_key import SecretOther

        told = False
        for each in follows:
            try:
                if not self._unlock.follow(each.kind, each.pair, each.seen, each.joining):
                    log.info("sync: %s changed here meanwhile: kept", each.kind)
                    continue
                with self._connection:
                    sync_keys.agree(self._connection, vault, each.kind, each.agreed)
            except (KeyFileError, OSError, apsw.Error) as error:  # taken at a later round
                log.error("sync: %s not taken from the cloud: %s", each.kind, type(error).__name__)
                continue
            log.info("sync: %s taken from the cloud", each.kind)
            if self._changes is None or each.told is None:
                continue
            if each.told == JOINED:
                self._changes.note(JOINED)
            else:
                self._changes.note_elsewhere(each.told, each.by, each.agreed.set_at or None)
                told = True
        for taken in secret:  # after B: what is sealed for its recovery key, B's
            if isinstance(taken, SecretOther):
                try:
                    if self._unlock.keep_other_secret_key(
                        taken.number,
                        taken.password,
                        taken.recovery,
                        taken.vault,
                        taken.by,
                        taken.box,
                    ):
                        log.info("sync: the other computers' secret notes' key kept beside")
                except (KeyFileError, OSError) as error:  # kept at a later round
                    log.error("sync: their secret notes' key not kept: %s", type(error).__name__)
                continue
            try:
                if not self._unlock.take_secret_notes_key(
                    taken.number, taken.password, taken.recovery, taken.seen, taken.box
                ):
                    log.info("sync: the secret notes' key changed here meanwhile: kept")
                    continue
                with self._connection:
                    for kind, agreed in taken.agreed.items():
                        sync_keys.agree(self._connection, vault, kind, agreed)
            except (KeyFileError, OSError, apsw.Error) as error:  # taken at a later round
                log.error("sync: secret notes' key not taken: %s", type(error).__name__)
                continue
            log.info("sync: the secret notes' key taken from the cloud")
            if self._changes is not None and taken.told is not None:
                self._changes.note_elsewhere(taken.told, taken.by, taken.at)
                told = True
        if told:
            self.told()


def recovery_keys(
    unlock: Unlock | None,
    settings: Settings | None,
    changes: ProtectionChanges | None = None,
    fits: Callable[[bytes], bool] = fits_any,
) -> RecoveryKeys | None:
    """Making recovery keys for the key that opened the notes (none in measurement
    mode). A new one is only shown at first: put in place once the user says
    they keep it (kept), noted in changes then, to be told later; with secret
    notes their key, once fits shows it opens them, is sealed for it then too.
    Its window closed without it, or Stickle stopped before, nothing changed:
    the one before opens all still."""
    if unlock is None or unlock.opened_key is None or settings is None:
        return None
    key = unlock.opened_key
    kept = kept_recovery_key(unlock, settings)
    shown: list[tuple[str, bytearray | None]] = []  # the new one, not kept yet

    def discard() -> None:
        for _recovery_key, secret in shown:
            if secret is not None:
                secret[:] = bytes(len(secret))
        shown.clear()

    def make() -> str:
        discard()
        recovery_key = generate_recovery_key()
        shown.append((recovery_key, None))
        return recovery_key

    def make_with_secret(secret_key: bytes) -> str:
        if not fits(secret_key):
            raise NotKeptForRecoveryKeyError("the key opens no secret note")
        discard()
        recovery_key = generate_recovery_key()
        shown.append((recovery_key, bytearray(secret_key)))
        return recovery_key

    def keep() -> None:
        """The one shown is kept: in place now (failing, still shown), then noted.
        None is said to be kept meanwhile: stopped in between, B may have it."""
        if shown:
            recovery_key, secret = shown[0]
            was_kept = kept.is_kept()
            kept.forget()
            try:
                unlock.put_recovery_key(
                    key, recovery_key, None if secret is None else bytes(secret)
                )
            except KeyFileError, OSError:
                if was_kept:
                    kept.keep()  # B went back: the one before, kept as it was
                raise
            discard()
            if changes is not None:
                changes.note("recovery_key")
        kept.keep()

    def upgrade(typed: str) -> None:
        unlock.upgrade_recovery_key(typed)
        kept.keep()  # typed: the user has it

    def confirm(typed: str) -> None:
        if unlock.open_with_recovery_key(typed) != key:
            raise WrongRecoveryKeyError("it opens other notes")
        kept.keep()  # typed: the user has it

    return RecoveryKeys(
        exists=lambda: unlock.has_recovery_key,
        make=make,
        kept=keep,
        made_at=lambda: unlock.recovery_key_made_at,
        was_kept=kept.is_kept,
        make_with_secret=make_with_secret,
        is_old=lambda: unlock.recovery_key_is_old,
        upgrade=upgrade,
        confirm=confirm,
        discard=discard,
    )


def master_passwords(
    unlock: Unlock | None, changes: ProtectionChanges | None = None
) -> MasterPasswords | None:
    """The master password for the key that opened the notes (none in measurement
    mode); each one set or changed noted in changes, to be told later."""
    if unlock is None or unlock.opened_key is None:
        return None
    key = unlock.opened_key

    def set_password(password: str) -> None:
        unlock.set_master_password(key, password)
        if changes is not None:
            changes.note("master_password_set")

    def change_password(current: str, new: str) -> None:
        unlock.change_master_password(current, new)
        if changes is not None:
            changes.note("master_password_changed")

    def recovery_key_opens(typed: str) -> bool:
        """RecoveryKeyTypoError for a mistyped one."""
        try:
            return unlock.open_with_recovery_key(typed) == key
        except WrongRecoveryKeyError, KeyFileError, OSError:
            return False

    return MasterPasswords(
        exists=lambda: unlock.has_master_password,
        set=set_password,
        change=change_password,
        check=unlock.is_master_password,
        opens_notes=unlock.opens_with_password,
        recovery_key_opens=recovery_key_opens,
        set_at=lambda: unlock.master_password_set_at,
        is_secret_password=unlock.opens_secret_notes,
    )


def secret_passwords(
    unlock: Unlock | None,
    master: MasterPasswords | None,
    changes: ProtectionChanges | None = None,
    recovery: RecoveryKeys | None = None,
    fits: Callable[[bytes], bool] = fits_any,
    resealed: Callable[[], object] = lambda: None,
    matched: MatchedHere | None = None,
) -> SecretPasswords | None:
    """The secret notes' key (none in measurement mode); their password changed
    or set anew noted in changes, to be told later. A key from anywhere but
    their password is taken only once fits shows it opens them. resealed: told
    once they open with the recovery key of the computers this one syncs with,
    sealed until then for the one it had before (its pair kept aside).
    matched: what matching their password with the others' does here."""
    if unlock is None or unlock.opened_key is None or master is None:
        return None

    def keep_for_recovery_key(key: bytes) -> None:
        """Sealed again for the recovery key if it is not (a new one made without
        it, Stickle stopped in between, an earlier build, the recovery key of the
        computers this one syncs with taken)."""
        if unlock.secret_notes_kept_for_recovery_key or not fits(key):
            return
        aside = unlock.secret_notes_pair_aside
        try:
            unlock.keep_secret_notes_for_recovery_key(key)
            log.info("secret notes kept for the recovery key again")
        except (KeyFileError, OSError) as error:
            log.warning("secret notes not kept for the recovery key: %s", type(error).__name__)
            return
        if aside is not None:
            resealed()

    def keep_box(key: bytes) -> None:
        """Their key opened here: its box in their key file too, if it has none
        (made by 0.6): another computer seals into it what a note made secret
        elsewhere left in the clear there."""
        if unlock.keep_secret_box(key):
            log.info("secret notes' box kept")

    def open_secret_notes(password: str) -> bytes:
        """With their password, then kept for the recovery key."""
        key = unlock.open_secret_notes(password)
        keep_box(key)
        keep_for_recovery_key(key)
        return key

    def open_with_recovery_key(typed: str) -> bytes:
        key = unlock.open_secret_notes_with_recovery_key(typed)
        if not fits(key):
            raise NotKeptForRecoveryKeyError("the key opens no secret note")
        keep_box(key)
        keep_for_recovery_key(key)  # opened with the one kept aside, say
        return key

    def not_matched(key: bytes) -> None:
        keep_box(key)
        keep_for_recovery_key(key)

    def change_password(key: bytes, password: str) -> None:
        unlock.change_secret_password(key, password)
        if changes is not None:
            changes.note("secret_password_changed")

    def reset_password(key: bytes, password: str) -> None:
        unlock.change_secret_password(key, password, RESET)
        if changes is not None:
            changes.note("secret_password_reset")

    def open_here_with_recovery_key(typed: str) -> bytes:
        """As open_with_recovery_key, nothing written (they may be matched next)."""
        key = unlock.open_secret_notes_with_recovery_key(typed)
        if not fits(key):
            raise NotKeptForRecoveryKeyError("the key opens no secret note")
        return key

    matching = (
        None
        if matched is None
        else Matching(
            target=lambda: match_target(unlock.other_secret_keys(), matched.vault_key()),
            number_here=lambda: unlock.secret_notes_number,
            sealed_here=matched.sealed_here,
            keeps_old_keys=lambda: unlock.secret_keeps_old_keys,
            open_here=unlock.open_secret_notes,
            open_here_with_recovery_key=open_here_with_recovery_key,
            aside=lambda: unlock.secret_notes_pair_aside,
            open_other=unlock.open_other_secret_key,
            open_other_with_recovery_key=unlock.open_other_secret_key_with_recovery_key,
            match=matched.match,
            not_matched=not_matched,
            keep_matched=unlock.match_secret_notes,
            apart=unlock.apart_secret_keys,
            adopt=matched.adopt,
            keep_adopted=unlock.adopt_secret_key,
        )
    )
    return SecretPasswords(
        turned_on=lambda: unlock.has_secret_notes,
        turn_on=unlock.turn_on_secret_notes,
        open=open_secret_notes,
        open_with_recovery_key=open_with_recovery_key,
        change_password=change_password,
        reset_password=reset_password,
        is_password=unlock.opens_secret_notes,
        master=master,
        recovery=recovery,
        set_at=lambda: unlock.secret_password_set_at,
        aside=lambda: unlock.secret_notes_pair_aside,
        matching=matching,
        old_keys=unlock.secret_old_keys,
    )


@dataclass(frozen=True)
class MatchedHere:
    """What matching the secret notes' passwords with the others' does on this
    computer (stickle.app.notes.NoteManager.match_secret_keys)."""

    vault_key: Callable[[], str | None]  # the number of the vault's key, if this one syncs
    sealed_here: Callable[[], int]
    match: Callable[[bytes | None, str, bytes], int]
    # The notes of a key another computer used apart sealed with this one's
    # (stickle.app.notes.NoteManager.adopt_apart_key).
    adopt: Callable[[bytes, str, bytes], int]


def match_target(others: Sequence[str], vault_key: str | None) -> str | None:
    """Which of the others' keys kept here the passwords are matched with: the
    vault's, or the only one there is."""
    if vault_key in others:
        return vault_key
    return others[0] if len(others) == 1 else None


def notifier(tray: Tray, tray_available: bool) -> Callable[[str, str], object] | None:
    """How a reminder is told to the system once: on Linux through the desktop
    (GNOME has no tray to tell it from), elsewhere through the tray icon."""
    if sys.platform == "linux":
        from stickle.platform.linux.notifications import notify

        return notify
    if tray_available:
        # With Stickle's own icon, not the system's "information" one.
        return lambda title, text: tray.tell(text, None, tray.icon(), title)
    return None


def stop_notifier(
    tray: Tray, tray_available: bool
) -> Callable[[str, Callable[[], object]], object] | None:
    """How a stop of sync is told to the system once: through the tray icon, a
    click on it opening the window that asks; on Linux without a tray, through
    the desktop, which tells of no click."""
    if tray_available:
        return lambda text, clicked: tray.tell(text, clicked)
    if sys.platform == "linux":
        from stickle.platform.linux.notifications import notify

        return lambda text, _clicked: notify("Stickle", text)
    return None


def tell_changes(changes: ProtectionChanges, window: StickleWindow, tray: Tray | None) -> None:
    """Changes now due are told: at the top of Stickle Manager and, with it
    closed, in one notification of the system (a click on it opens it)."""
    if not changes.due():
        return
    window.refresh_changes()
    told = window.changes_told()
    if told and tray is not None and not window.isVisible():
        tray.tell(told)


def tell_changes_now(window: StickleWindow, tray: Tray | None) -> None:
    """Changes made on another computer that syncs, just taken here, told at
    once: at the top of Stickle Manager and, with it closed, in one notification
    of the system."""
    window.refresh_changes()
    told = window.changes_told()
    if told and tray is not None and not window.isVisible():
        tray.tell(told)


def tell_cloud_folder(
    found: InCloudFolder, window: StickleWindow, tray: Tray | None, settings: Settings
) -> None:
    """The data folder inside a cloud program's folder: the line at the top of
    Stickle Manager until the user says OK and, with it closed, one notification
    of the system for that place, never again."""
    log.warning("the data folder is inside %s's folder", found.cloud)
    if not window.cloud_folder_line.tell(found) or settings.get(CLOUD_FOLDER_TOLD) == found.place:
        return
    try:
        settings.set(CLOUD_FOLDER_TOLD, found.place)
    except apsw.Error as error:
        log.warning("could not keep the cloud folder told: %s", type(error).__name__)
    if tray is not None and not window.isVisible():
        tray.tell(window.cloud_folder_line.text())


def read_appimage_files() -> None:
    """For an AppImage, read the files it runs from in the background (see read_mapped_files)."""
    appdir = mounted_appdir()
    if appdir is None:
        return

    def read() -> None:
        started = time.perf_counter()
        try:
            total = read_mapped_files(appdir)
        except OSError as error:
            log.warning("could not read the AppImage's files: %s", type(error).__name__)
            return
        log.debug("read %d MB of the AppImage in %.2fs", total >> 20, time.perf_counter() - started)

    threading.Thread(target=read, name="appimage-files", daemon=True).start()


def point_launcher_here() -> None:
    """For an AppImage, make the launcher the entries start lead to this one."""
    appimage = running_appimage()
    if appimage is None:
        return
    try:
        if point_launcher(appimage):
            log.info("the launcher now leads to this AppImage")
    except OSError as error:
        # The entries then name the AppImage itself, as before.
        log.warning("could not point the launcher: %s", type(error).__name__)


def app_list_entry() -> AppMenuEntry | None:
    """For an AppImage, its entry in the application list (followed if it moved)."""
    appimage = running_appimage()
    if appimage is None:
        return None
    entry = AppMenuEntry(appimage, icon_png())
    try:
        if entry.refresh():
            log.info("the application list entry was brought up to date")
    except OSError as error:
        log.warning("could not update the application list: %s", type(error).__name__)
    return entry


def on_this_computer(
    measuring: bool, portable: bool
) -> tuple[Autostart | None, AppMenuEntry | None, Callable[[], Portal | None]]:
    """What Stickle keeps on the computer itself: starting at login, its entry
    in the application list (with the launcher it leads to) and, under Wayland,
    shortcuts kept in the desktop's settings.

    None of it when measuring (the real login items are not to be touched) or
    for portable notes, which leave nothing behind on the computer they are
    used on (the program's path would change from computer to computer anyway).
    """
    if measuring or portable:
        return None, None, no_portal
    point_launcher_here()
    autostart = this_computers_autostart()
    try:
        if autostart.refresh():
            log.info("start at login was brought up to date")
    except OSError as error:
        log.warning("could not update start at login: %s", type(error).__name__)
    return autostart, app_list_entry(), lambda: desktop_portal(APP_ID)


def open_at_start(
    manager: NoteManager, window: StickleWindow, tray_available: bool, at_login: bool = False
) -> None:
    """Open the stored notes; with only hidden ones, the Stickle window that lists
    them, unless Stickle was started at login (it then waits in the tray)."""
    manager.open_stored()
    if not manager.windows and not (at_login and tray_available):
        window.open(notice=not tray_available)


def use_language(translations: Translations, startup: StartupSettings | None) -> None:
    """Apply the language chosen on this computer, and keep any new choice."""
    translations.apply(startup.language if startup else None)
    if startup is None:
        return

    def remember() -> None:
        try:
            startup.set_language(translations.language)
        except OSError as error:
            # The choice still applies now; it is only not kept for next time.
            log.error("could not keep the interface language: %s", type(error).__name__)

    translations.changed.connect(remember)


def run(
    argv: list[str],
    perf: PerfMode | None = None,
    unlock: Unlock | None = None,
    started: float | None = None,
    startup: StartupSettings | None = None,
    instance: Path | None = None,
    at_login: bool = False,
    request: bytes | None = None,
    portable: bool = False,
) -> int:
    """Run the app. In measurement mode, open perf.notes notes and print READY.

    at_login: started at login (--autostart), so no Stickle window at start.

    With unlock, the notes database is opened first (asking for a password or
    showing the recovery dialog when needed); quitting there ends the app.
    With startup, the language chosen before applies from the first window
    on, the password prompt and recovery screen included, and a new choice
    is kept there. With instance (the data folder, whose instance lock this
    process holds), a second start of Stickle brings up the Stickle window, or
    does what its command line asked. request: what this start's own command
    line asked (see stickle.platform.instance), done once the notes are up.
    portable: the notes are in a stickle-data folder next to the program
    (instance), carried from computer to computer; nothing is left on this one.
    """
    timings: list[str] = []

    def mark(phase: str) -> None:
        if perf is not None:
            perf.mark(phase)
        if started is not None:
            timings.append(f"{phase} {time.perf_counter() - started:.2f}s")

    mark("imports")
    if sys.platform == "linux" and (platform := preferred_qt_platform(os.environ)):
        # An argument rather than QT_QPA_PLATFORM, so programs we open do not inherit it.
        argv = [argv[0], "-platform", platform, *argv[1:]]
    app = QApplication(argv)
    app.setApplicationName("Stickle")
    app.setDesktopFileName(APP_ID)
    # Every window's own, on its title bar (and Windows' taskbar button): without
    # it a window shows the program's, Python's or the system's when run from source.
    app.setWindowIcon(make_icon())
    app.setQuitOnLastWindowClosed(False)
    if sys.platform == "linux":
        # A browser already running comes forward with the page Stickle opens,
        # over the windows called up as well.
        from stickle.app.in_use import going_elsewhere
        from stickle.platform.linux.opening import bring_forward_what_is_opened

        bring_forward_what_is_opened(app.platformName(), os.environ, going_elsewhere)
    # Qt and Python are loaded now; read again below once the notes are up, for
    # what was loaded after (a second read is served from memory).
    read_appimage_files()
    # Listening at once: a second start may come while a password is being asked for.
    instance_server = InstanceServer(instance) if instance is not None else None
    mark("qt")
    # Ctrl+C in a terminal, logout and shutdown all end the app, also while a start-up
    # dialog is open. quit() only acts once the main loop runs; until then exit() ends
    # the dialog's loop (and any later one) instead.
    main_loop_running = False
    # Asked to end while starting up. exit() closes the dialog open at the time,
    # but a dialog that goes on when closed (the welcome) must not lead into the
    # main loop, which would then run on.
    ended_early = False

    def on_signal() -> None:
        nonlocal ended_early
        global _ended_by_signal
        _ended_by_signal = True
        if main_loop_running:
            app.quit()
        else:
            ended_early = True
            app.exit(0)

    watcher = SignalWatcher(on_signal)
    connection = None
    switch = SyncSwitch()  # this run's sync, if it syncs
    session = SessionEnding(app)  # saved, and may not go on for long
    clocks = Clocks()  # the cloud's time once it is known, if this device syncs
    try:
        ensure_korean_font()  # the alarm clock's font only once one is drawn (fonts)
        mark("fonts")
        translations = Translations()
        use_language(translations, startup)
        log.info("interface language: %s", QLocale().name())
        mark("translations")
        if perf is not None:
            open_storage_like_startup(perf)
        if unlock is not None:
            qInstallMessageHandler(log_qt_message)
            connection = open_notes(unlock)
            if connection is None:
                return 0
            mark("notes-database")
        login = login_here(connection) if connection is not None and perf is None else None
        if connection is not None and perf is None:
            let_go_of_other_vaults(connection)  # one left as a round went on, too
        cloud = None
        if login is not None and connection is not None:
            from stickle.app.syncing import cloud_time  # only with sync on

            cloud = cloud_time(connection, clocks)

        manager = NoteManager(
            NoteRepository(connection, clocks.stamp, clocks.millis) if connection else None,
            settings=Settings(connection, clocks.stamp, clocks.millis) if connection else None,
            layouts=LayoutRepository(connection, clocks.stamp, clocks.millis)
            if connection
            else None,
            labels=LabelRepository(connection, clocks.stamp, clocks.millis) if connection else None,
            colors=ColorRepository(connection, clocks.stamp, clocks.millis) if connection else None,
            versions=VersionRepository(connection) if connection else None,
            device_names=(lambda device: device_name(connection, device))
            if connection
            else lambda _: None,
        )
        manager.watch_quit(app)
        app.aboutToQuit.connect(manager.save_all)
        app.aboutToQuit.connect(take_back_secret)  # a recovery key copied, not left behind

        def finish_syncing() -> None:
            """Last, with everything saved; what is waiting to be put gets a few
            seconds when the user quits, not when the system is ending the app."""
            if switch.syncing is not None:
                from stickle.app.syncing import QUIT_WAIT

                fast = session.ending or _ended_by_signal or _restore_staged
                switch.syncing.finish(0.0 if fast else QUIT_WAIT)

        app.aboutToQuit.connect(finish_syncing)
        manager.empty_old_trash(syncing=login is not None)

        # Logging out or shutting down: save first. No quitting yet, since another
        # program may still cancel the logout.
        def before_session_end(*_: object) -> None:
            session.asked()
            log.info("saving before the session ends")
            manager.save_all()
            manager.lock_secret_notes()
            if switch.syncing is not None:
                switch.syncing.hurry()  # in what time the system gives

        def going_to_sleep() -> None:
            before_sleep(manager, switch.syncing)

        app.commitDataRequest.connect(before_session_end)
        close_filter = None
        if sys.platform == "win32" and perf is None:
            from stickle.platform.windows.restart_manager import CloseForUpdate, register_restart

            # Updated while running (the Store does that): saved and closed when
            # asked, then started again by Windows, quietly as at login.
            if not register_restart(AUTOSTART_FLAG):
                log.warning("could not ask to be started again after an update")

            def close_for_update() -> None:
                session.ends()
                log.info("closing for an update")
                manager.save_all()
                app.quit()

            close_filter = CloseForUpdate(close_for_update)
            app.installNativeEventFilter(close_filter)

        def after_wake() -> None:
            if switch.syncing is not None:
                switch.syncing.woke()

        sleep_watch = watch_sleep(going_to_sleep, after_wake)
        log.info("sleep %s", "watched" if sleep_watch is not None else "not watched")
        unlock_watch: object | None = None
        tray_available = QSystemTrayIcon.isSystemTrayAvailable()
        autostart, app_list, make_portal = on_this_computer(perf is not None, portable)
        # Not when measuring, nor where the Store or Flatpak keep Stickle up to date.
        updates = (
            UpdateCheck(Settings(connection))
            if connection is not None and perf is None and not updated_by_its_store()
            else None
        )
        tray = Tray(manager.new_note, app.quit, translations, manager, updates)
        tray.show()
        # Notes out of the way of programs shown full screen (not when measuring).
        full_screen = (
            FullScreenWatch(
                full_screen_source(QApplication.platformName()),
                Settings(connection) if connection is not None else None,
            )
            if perf is None
            else None
        )
        if full_screen is not None:
            watch = full_screen
            watch.covered_changed.connect(lambda: manager.cover(watch.screens))
        # Before any note opens: each shows its reminder (not when measuring).
        reminders = (
            ReminderKeeper(
                ReminderRepository(
                    connection, device=Settings(connection).device_id(), millis=clocks.millis
                ),
                manager,
                Settings(connection, clocks.stamp, clocks.millis),
                notify=notifier(tray, tray_available),
                zone=system_zone(),
            )
            if connection is not None and perf is None
            else None
        )
        # Changes to what protects the notes, told at a start or an unlock (not when measuring).
        changes = (
            ProtectionChanges(Settings(connection), made=lambda: round_for_a_change(switch))
            if connection is not None and perf is None
            else None
        )
        # Takes the vault's recovery key and master password here, as rounds bring them.
        keys_here = (
            KeysHere(unlock, connection, changes)
            if unlock is not None and connection is not None and perf is None
            else None
        )
        if unlock is not None:
            unlock.stamp_with(clocks.stamp)  # set by the cloud's time while this device syncs
            if perf is None and unlock.number_secret_notes_key():
                log.info("secret notes' key numbered")
        if unlock is not None and connection is not None:
            try:
                if kept_recovery_key(unlock, Settings(connection)).carry_over():
                    log.info("recovery key kept: taken for the one there is")
            except apsw.Error as error:
                log.error("recovery key kept: not carried over: %s", type(error).__name__)
        recovery = recovery_keys(
            unlock, Settings(connection) if connection else None, changes, manager.secret_key_fits
        )
        # Measuring must not take the user's shortcuts from their own Stickle.
        shortcuts = (
            GlobalShortcuts(Settings(connection) if connection else None, make_portal=make_portal)
            if perf is None
            else None
        )
        daily_backups: DailyBackups | None = None
        access: DataAccess | None = None
        if unlock is not None and connection is not None and unlock.opened_key is not None:
            daily_backups = DailyBackups(connection, unlock.database)
            access = data_access(
                manager,
                connection,
                unlock.database,
                unlock.opened_key,
                app.quit,
                unlock.secret_key_copies,
                unlock.recovery_pair,
                clocks,
            )
        master = master_passwords(unlock, changes)
        sync_setup: SyncSetup | None = None
        if (
            perf is None
            and unlock is not None
            and connection is not None
            and recovery is not None
            and unlock.opened_key is not None
        ):
            opened_with, database, notes_db = unlock.opened_key, unlock.database, connection

            def connected(
                login: sync_connection.Login, joining: bool, only_the_cloud: bool = False
            ) -> Syncing:
                def connect() -> Syncing:
                    return connect_sync(
                        notes_db,
                        database,
                        opened_with,
                        login,
                        joining,
                        clocks,
                        manager,
                        reminders,
                        None,
                        only_the_cloud,
                        keys_here,
                    )

                def resume(kept: sync_connection.Login) -> Syncing:
                    return start_sync(
                        notes_db,
                        database,
                        opened_with,
                        kept,
                        clocks,
                        manager,
                        reminders,
                        now=False,
                        take_keys=keys_here,
                    )

                return switch.replace(connect, resume, lambda: login_here(notes_db))

            def disconnected(left: Syncing) -> None:
                switch.off(left, notes_db, clocks)

            def look(
                login: sync_connection.Login,
                moving: Callable[[str, int, int], None],
                renewed: Callable[[str], None],
            ) -> FirstLook | None:
                from stickle.app.syncing import look_first

                return look_first(database, opened_with, login, moving, renewed=renewed)

            def onedrive() -> OneDriveApp | None:
                from stickle.sync.targets.onedrive import registered

                return registered()

            def dropbox() -> DropboxApp | None:
                from stickle.sync.targets.dropbox import registered

                return registered()

            def keep_joined_recovery_key(public: bytes) -> None:
                """Joined with it, typed: the user has the vault's recovery key."""
                try:
                    Settings(notes_db).set(RECOVERY_KEY_KEPT, pair_id(public))
                except apsw.Error as error:
                    log.warning("recovery key kept: not noted: %s", type(error).__name__)

            sync_setup = SyncSetup(
                lambda: switch.syncing,
                recovery,
                lambda: len(manager.listed_notes()),
                unlock.vault_pairs,
                connected,
                disconnected,
                look,
                lambda login: connected(login, True, only_the_cloud=True),
                unlock.secret_notes_kept_for,
                keep_joined_recovery_key,
                onedrive,
                dropbox,
                lambda: let_go_of_other_vaults(notes_db),
            )
        # Before any note opens: each offers to become a secret note.
        manager.secrets = secret_passwords(
            unlock,
            master,
            changes,
            recovery,
            manager.secret_key_fits,
            lambda: sync_display.secrets_resealed(),
            MatchedHere(
                lambda: None if switch.syncing is None else switch.syncing.vault_secret_key(),
                manager.sealed_here,
                manager.match_secret_keys,
                manager.adopt_apart_key,
            )
            if perf is None
            else None,
        )
        manager.secrets_matched = lambda count, old_key: sync_display.secrets_matched(
            count, old_key
        )
        stickle_window = StickleWindow(
            manager,
            translations,
            app.quit,
            autostart,
            app_list,
            recovery,
            Settings(connection) if connection else None,
            shortcuts=shortcuts,
            portable_folder=instance if portable else None,
            data=access,
            updates=updates,
            master=master,
            changes=changes,
            full_screen=full_screen,
            sync_lines=lambda: sync_lines(switch.syncing),
            sync_setup=sync_setup,
            rests_while_hidden=True,
        )
        connect_stickle_window(stickle_window, manager, tray if tray_available else None, app.quit)
        if unlock is not None:
            opened_unlock = unlock
            stickle_window.secret_notes_kept = lambda: (
                opened_unlock.secret_notes_kept_for_recovery_key
            )
        if keys_here is not None:
            window_told = stickle_window
            keys_here.told = lambda: tell_changes_now(window_told, tray if tray_available else None)
        if (
            login is not None
            and cloud is not None
            and connection is not None
            and unlock is not None
        ):
            from stickle.app.syncing import Syncing as SyncRun

            assert unlock.opened_key is not None
            switch.syncing = SyncRun(
                connection,
                unlock.database,
                unlock.opened_key,
                login,
                cloud,
                manager,
                reminders,
                take_keys=keys_here,
            )
        # Keeps the tray, Stickle Manager and the notes up with sync, on or off.
        sync_display = SyncDisplay(
            tray,
            stickle_window,
            manager,
            translations,
            settings=Settings(connection) if connection else None,
            setup=sync_setup,
            notify=stop_notifier(tray, tray_available),
        )
        switch.display = sync_display
        sync_display.follow(switch.syncing)
        # Kept here, as the Stickle window is: a window of its own, with no parent.
        missed_window = (
            connect_missed(reminders, stickle_window, tray) if reminders is not None else None
        )

        def answer(asked: bytes) -> None:
            answer_request(asked, manager, stickle_window)

        if shortcuts is not None:
            shortcuts.pressed.connect(answer)

        if perf is not None:
            for _ in range(max(1, perf.notes)):
                manager.open_unstored(SAMPLE_NOTE)
        else:
            first_start = unlock is not None and unlock.first_start and connection is not None
            if first_start and unlock is not None and connection is not None:
                opened = unlock
                key = opened.opened_key
                assert key is not None
                welcome(
                    NoteRepository(connection, clocks.stamp, clocks.millis),
                    Settings(connection),
                    kept_recovery_key(opened, Settings(connection)),
                    generate_recovery_key,
                    lambda recovery_key: opened.put_recovery_key(key, recovery_key),
                    autostart,
                    app_list,
                    translations=translations,
                    master=master_passwords(opened),
                    # A forgotten password has no way back but the recovery key.
                    later_allowed=not opened.uses_password,
                )
            if connection is not None:
                give_news(
                    NoteRepository(connection, clocks.stamp, clocks.millis),
                    Settings(connection),
                    first_start,
                )
            open_at_start(manager, stickle_window, tray_available, at_login)
            if reminders is not None:
                reminders.start()
            if full_screen is not None:
                full_screen.start()
            # The note in front has the keyboard, unless a window shown now
            # wants it: the reminders gone by, or what a command line asked.
            asked = request is not None or bool(instance_server and instance_server.received)
            if not asked and not (reminders is not None and reminders.missed):
                manager.give_keyboard()
            # Changes made in an earlier run are told now, and anything made later
            # once the computer has been locked and unlocked; locking it locks
            # the secret notes left open.
            shown_tray = tray if tray_available else None
            told, window_for_changes = changes, stickle_window
            if told is not None:
                tray.default_click = lambda: stickle_window.open()
                tell_changes(told, stickle_window, shown_tray)

            if instance is not None and connection is not None:
                held = folder_holding(instance, cloud_folders())
                found = in_cloud_folder(instance, portable, held)
                if found is not None:
                    tray.default_click = lambda: stickle_window.open()
                    tell_cloud_folder(found, stickle_window, shown_tray, Settings(connection))

            def unlocked() -> None:
                if told is not None:
                    tell_changes(told, window_for_changes, shown_tray)

            unlock_watch = watch_session(unlocked, manager.lock_secret_notes)
            log.info("locking %s", "watched" if unlock_watch is not None else "not watched")
            if shortcuts is not None:
                # The desktop may ask about them: after the first start's windows.
                shortcuts.start(stickle_window)
            if request is not None:
                answer(request)
            if instance_server is not None:
                # Started again while this one was still starting: done now, in
                # order, then as each comes. Nothing is asked in between, as
                # requests are only read while the main loop (or a dialog) runs.
                for asked in instance_server.received:
                    answer(asked)
                instance_server.asked.connect(answer)
            # At first start the welcome asked already.
            if app_list is not None and connection is not None and not (at_login or first_start):
                entry, settings = app_list, Settings(connection)
                # Once the notes are up: the first run of this AppImage.
                QTimer.singleShot(0, lambda: offer_app_list(entry, settings))
            if recovery is not None and connection is not None:
                repository = NoteRepository(connection, clocks.stamp, clocks.millis)
                # The user's own setting up, as at the first start: not noted.
                assert unlock is not None and unlock.opened_key is not None
                opened_key, offering = unlock.opened_key, unlock
                offer = RecoveryOffer(
                    Settings(connection),
                    kept_recovery_key(offering, Settings(connection)),
                    repository,
                    generate_recovery_key,
                    lambda recovery_key: offering.put_recovery_key(opened_key, recovery_key),
                    secret_notes_on=lambda: offering.has_secret_notes,
                )
                # Out of the saving in progress: the offer is a window of its own.
                manager.note_created.connect(lambda: QTimer.singleShot(0, offer.check))
                if not (at_login or first_start):
                    QTimer.singleShot(0, offer.check)
        mark("notes")
        if perf is not None:
            # Runs once the queued show and paint events have been handled.
            QTimer.singleShot(0, lambda: report_ready(perf, manager))
        elif started is not None:
            # Includes any time spent at the password prompt.
            QTimer.singleShot(0, lambda: log.info("started: %s", ", ".join(timings)))
        if ended_early:
            log.info("asked to end while starting: quitting")
            manager.save_all()
            return 0
        main_loop_running = True
        QTimer.singleShot(0, read_appimage_files)
        if daily_backups is not None:
            daily_backups.start()
        if updates is not None:
            updates.start()
        if switch.syncing is not None:
            switch.syncing.start()
        try:
            return app.exec()
        finally:
            del sleep_watch, close_filter, unlock_watch, missed_window
    finally:
        watcher.close()
        if sys.platform == "linux":
            from stickle.platform.linux.opening import let_go

            let_go()  # set, its handler must not outlive it: Qt would crash on it
        if connection is not None:
            if _restore_staged and unlock is not None and unlock.opened_key is not None:
                finish_going_back(
                    connection, unlock.database, unlock.opened_key, switch.syncing, clocks
                )
            connection.close()
        log.info("quit")
