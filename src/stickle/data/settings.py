"""Settings, in two kinds.

Device settings belong to this computer only (autostart, shortcuts, ...; the
language, needed before the database opens, is in stickle.data.startup).
Shared settings follow the user to every device that syncs (the magnet, the
morning of reminders, ...): each is a record (stickle.data.record_stamps,
SETTING) whose one field is stamped when it changes here, so that sync keeps
the later change of each (stickle.sync.local_records).

Every setting is declared once here, with its kind, default and allowed
values; reads and writes are checked against that declaration.
"""

import json
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal, TypeGuard, cast

import apsw

from stickle.core.clock import Clock, millis_at, utc_now
from stickle.core.colors import is_hex
from stickle.core.note import DEFAULT_COLOR
from stickle.core.updates import version_key
from stickle.data import record_stamps
from stickle.data.record_stamps import SETTING, VALUE

type Scope = Literal["device", "shared"]


@dataclass(frozen=True)
class Setting[T]:
    key: str
    scope: Scope
    default: T
    check: Callable[[object], TypeGuard[T]]


class InvalidSettingError(ValueError):
    pass


def _flag(value: object) -> TypeGuard[bool]:
    return isinstance(value, bool)


THIS_DEVICE = "this_device"
SEVERAL_DEVICES = "several_devices"


def _usage(value: object) -> TypeGuard[str | None]:
    return value in (None, THIS_DEVICE, SEVERAL_DEVICES)


def _color_key(value: object) -> TypeGuard[str]:
    """A palette key (one a newer version added, too) or a colour of the user's own."""
    return isinstance(value, str) and (value.isidentifier() or is_hex(value))


def _size_or_none(value: object) -> TypeGuard[list[int] | None]:
    """[width, height] in pixels, within what any screen could show."""
    if value is None:
        return True
    if not isinstance(value, list) or len(cast(list[object], value)) != 2:
        return False
    return all(
        isinstance(n, int) and not isinstance(n, bool) and 100 <= n <= 20000
        for n in cast(list[object], value)
    )


SHORTCUT_ACTIONS = ("new-note", "show", "hide-all", "next-category", "find")


def _shortcuts(value: object) -> TypeGuard[dict[str, str]]:
    """Action: its key combination as Qt writes it ("Ctrl+Alt+N"), "" for none."""
    if not isinstance(value, dict):
        return False
    items = cast(dict[object, object], value).items()
    return all(
        key in SHORTCUT_ACTIONS and isinstance(text, str) and len(text) <= 40 for key, text in items
    )


def _uuid_or_none(value: object) -> TypeGuard[str | None]:
    if value is None:
        return True
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _sha256_or_none(value: object) -> TypeGuard[str | None]:
    """A SHA-256 in hex, or None."""
    return value is None or (
        isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
    )


# The interface language is not here: it is needed before the database is
# open (see stickle.data.startup).
DEVICE_ID = Setting[str | None]("device_id", "device", None, _uuid_or_none)
DEFAULT_NOTE_COLOR = Setting[str]("default_color", "shared", DEFAULT_COLOR, _color_key)
# Asked once whether to add the AppImage to the application list (whatever the answer).
APP_MENU_ASKED = Setting[bool]("app_menu_asked", "device", False, _flag)
# Asked at first start: notes on this computer only, or on several (sync comes later).
USAGE = Setting[str | None]("usage", "device", None, _usage)
# Which recovery key the user said they keep (Done, not Later), by its id
# (stickle.crypto.recovery): it counts only while it is the one the notes have,
# so a new one made since, here or elsewhere, is not taken for kept.
RECOVERY_KEY_KEPT = Setting[str | None]("recovery_key_kept_id", "shared", None, _sha256_or_none)
# Until 0.6, kept as yes or no on each device: taken for the key there, once.
RECOVERY_KEY_KEPT_UNTIL_0_6 = Setting[bool]("recovery_key_kept", "device", False, _flag)
# Skipped at first start, the recovery key is offered once more, never again after.
RECOVERY_KEY_OFFERED_AGAIN = Setting[bool]("recovery_key_offered_again", "device", False, _flag)
# The Stickle window's size as the user left it (screens differ between devices).
LIST_WINDOW_SIZE = Setting[list[int] | None]("list_window_size", "device", None, _size_or_none)
# Shortcuts the user changed on this computer (keyboards and other apps differ).
SHORTCUTS = Setting[dict[str, str]]("shortcuts", "device", {}, _shortcuts)


def _stamp_or_none(value: object) -> TypeGuard[str | None]:
    """A time as stickle.core.clock writes it, or None."""
    return value is None or (
        isinstance(value, str) and len(value) == 24 and value[10] == "T" and value[-1] == "Z"
    )


# The daily check for a newer Stickle, on by default; off, nothing is ever sent.
UPDATE_CHECK = Setting[bool]("update_check", "device", True, _flag)
# When it last asked, so that a restart does not ask again the same day.
UPDATE_CHECKED_AT = Setting[str | None]("update_checked_at", "device", None, _stamp_or_none)


def _version_or_none(value: object) -> TypeGuard[str | None]:
    return value is None or (isinstance(value, str) and version_key(value) is not None)


# The version whose "what's new" note was last given here. This device's own:
# shared, a device still on an older version would write its older one over a
# newer device's, which would then give again the note deleted there. Seen on
# one device, a note still does not come again on another: its id comes from
# the version, so a device that has it (in the trash too) makes none.
NEWS_SEEN = Setting[str | None]("news_seen", "device", None, _version_or_none)
# Notes line up with the notes and screen edges near them when moved or resized.
MAGNET = Setting[bool]("magnet", "shared", True, _flag)


def _minutes(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 60


def _color_or_none(value: object) -> TypeGuard[str | None]:
    return value is None or _color_key(value)


# New notes take a colour at random (from the palette and the user's own),
# never the one used just before, which is kept too.
RANDOM_COLOR = Setting[bool]("random_color", "shared", False, _flag)
LAST_USED_COLOR = Setting[str | None]("last_used_color", "shared", None, _color_or_none)

# How often to look for what other devices changed (seconds).
SYNC_EVERY_CHOICES = (30, 60, 5 * 60, 15 * 60, 30 * 60, 60 * 60)


def _sync_every(value: object) -> TypeGuard[int]:
    return type(value) is int and value in SYNC_EVERY_CHOICES


SYNC_EVERY = Setting[int]("sync_every", "device", 5 * 60, _sync_every)

# On a metered connection (as the system tells): sync as usual, what changed
# elsewhere looked for every 30 minutes or every hour only, or no round but
# when the user asks for one.
METERED_USUAL = "usual"
METERED_HALF_HOUR = "every_30_minutes"
METERED_HOUR = "every_hour"
METERED_ASKED = "when_asked"
METERED_CHOICES = (METERED_USUAL, METERED_HALF_HOUR, METERED_HOUR, METERED_ASKED)


def _metered(value: object) -> TypeGuard[str]:
    return value in METERED_CHOICES


SYNC_METERED = Setting[str]("sync_metered", "device", METERED_USUAL, _metered)
# A metered connection told of once (at the top of Stickle Manager until the
# user says OK, and by the system if that was closed): told, and still shown.
METERED_TOLD = Setting[bool]("metered_told", "device", False, _flag)
METERED_SHOWN = Setting[bool]("metered_shown", "device", False, _flag)

# What the other devices call this one; empty: as its system calls it.
DEVICE_NAME_LONGEST = 64


def _device_name(value: object) -> TypeGuard[str]:
    return type(value) is str and len(value) <= DEVICE_NAME_LONGEST


DEVICE_NAME = Setting[str]("device_name", "device", "", _device_name)

# An open secret note locks again once left alone this long (minutes).
RELOCK_MINUTES = Setting[int]("relock_minutes", "shared", 5, _minutes)
# It also locks as soon as another window is used, if chosen.
LOCK_ON_LEAVE = Setting[bool]("lock_on_leave", "shared", False, _flag)


def _time_of_day(value: object) -> TypeGuard[str]:
    """Hours and minutes, as "09:00"."""
    if not isinstance(value, str) or len(value) != 5 or value[2] != ":":
        return False
    hours, minutes = value[:2], value[3:]
    return hours.isdigit() and minutes.isdigit() and int(hours) < 24 and int(minutes) < 60


SNOOZE_CHOICES = (5, 10, 30, 60)


def _snooze(value: object) -> TypeGuard[int]:
    return not isinstance(value, bool) and value in SNOOZE_CHOICES


# Reminders: the morning ("tomorrow morning", and a reminder with a date only),
# and how long "remind me again" waits unless another time is chosen (minutes).
MORNING = Setting[str]("morning", "shared", "09:00", _time_of_day)
SNOOZE_MINUTES = Setting[int]("snooze_minutes", "shared", 10, _snooze)
RECENT_CALENDARS_KEPT = 3


def _calendar_ids(value: object) -> TypeGuard[list[str]]:
    # Ids this version may not know are kept: a later one put them there.
    return (
        isinstance(value, list)
        and len(cast(list[object], value)) <= RECENT_CALENDARS_KEPT
        and all(isinstance(item, str) and item for item in cast(list[object], value))
    )


# The calendars other than the Gregorian picked lately for reminders, the latest
# first: offered first, below the Gregorian one.
RECENT_CALENDARS = Setting[list[str]]("recent_calendars", "shared", [], _calendar_ids)
FULL_SCREEN_EXCEPTIONS_KEPT = 100


def _program_names(value: object) -> TypeGuard[list[str]]:
    return (
        isinstance(value, list)
        and len(cast(list[object], value)) <= FULL_SCREEN_EXCEPTIONS_KEPT
        and all(
            isinstance(item, str) and 0 < len(item) <= 260 for item in cast(list[object], value)
        )
    )


# Notes go out of sight on a screen a program shows full screen (a slide show,
# a video, a game). Kept per computer, as are the programs it is not done for:
# their file name on Windows ("vlc.exe"), their window class under X11.
HIDE_FOR_FULL_SCREEN = Setting[bool]("hide_for_full_screen", "device", True, _flag)
FULL_SCREEN_EXCEPTIONS = Setting[list[str]]("full_screen_exceptions", "device", [], _program_names)

CHANGE_KINDS = (
    "recovery_key",
    "master_password_set",
    "master_password_changed",
    "secret_password_changed",
    "secret_password_reset",  # set anew with the recovery key, the old one forgotten
    "sync_joined",  # turning sync on, the recovery key of the computers it syncs with taken
)


def _protection_changes(value: object) -> TypeGuard[list[dict[str, object]]]:
    """Each {"what": a kind, "at": a time, "told": whether it is to be told now},
    and "by": the computer it was done on, if another (its name)."""
    if not isinstance(value, list):
        return False
    for entry in cast(list[object], value):
        if not isinstance(entry, dict):
            return False
        fields = cast(dict[str, object], entry)
        by = fields.get("by")
        if (
            set(fields) - {"by"} != {"what", "at", "told"}
            or not (by is None or (isinstance(by, str) and 0 < len(by) <= 256))
            or fields["what"] not in CHANGE_KINDS
            or not _stamp_or_none(fields["at"])
            or fields["at"] is None
            or not isinstance(fields["told"], bool)
        ):
            return False
    return True


# What protects the notes changed on this computer (a new recovery key, the
# master password), told to its user later: at the next start, or once the
# computer is unlocked, in case someone else made the change at it. Changed on
# another computer that syncs, it is told at once.
PROTECTION_CHANGES = Setting[list[dict[str, object]]](
    "protection_changes", "device", [], _protection_changes
)


# Stickle's data folder found inside a cloud program's folder (OneDrive's...):
# that place, as a hash rather than its path, once a notification of the system
# told of it and once the user said OK to the line in Stickle Manager.
CLOUD_FOLDER_TOLD = Setting[str | None]("cloud_folder_told", "device", None, _sha256_or_none)
CLOUD_FOLDER_SEEN = Setting[str | None]("cloud_folder_seen", "device", None, _sha256_or_none)


def _why_or_none(value: object) -> TypeGuard[str | None]:
    """Why sync stopped, as stickle.sync.outcome.Stopped writes it, or None."""
    return value is None or (isinstance(value, str) and 0 < len(value) <= 32)


# Sync stopped, or its uploads did with the cloud full: why, once a notification
# of the system told of it, and once the user said OK to the line in Stickle
# Manager. Both go once sync goes on again, to tell of the next stop.
SYNC_STOP_TOLD = Setting[str | None]("sync_stop_told", "device", None, _why_or_none)
SYNC_STOP_SEEN = Setting[str | None]("sync_stop_seen", "device", None, _why_or_none)
CLOUD_FULL = "full"  # what they keep of uploads stopped (beside Stopped's values)


def _count(value: object) -> TypeGuard[int]:
    return type(value) is int and value >= 0


# Notes sync put in the trash here, deleted on other devices while this one was
# away for more than a year: how many, said at the top of Stickle Manager until
# the user says OK (0: none to say).
SYNC_TRASHED = Setting[int]("sync_trashed", "device", 0, _count)


def _gone_back(value: object) -> TypeGuard[dict[str, str] | None]:
    """{"to": the backup's time, "before": the file of the backup made just before}."""
    if value is None:
        return True
    if not isinstance(value, dict):
        return False
    fields = cast(dict[str, object], value)
    if set(fields) != {"to", "before"} or fields["to"] is None:
        return False
    before = fields["before"]
    named = isinstance(before, str) and 0 < len(before) <= 128 and not ({"/", "\\"} & set(before))
    return _stamp_or_none(fields["to"]) and named


# This computer went back to a backup, and every computer that syncs with it:
# told at the top of Stickle Manager in the run that follows, with the way back
# from it (going back to the backup made just before, without asking again).
SYNC_GONE_BACK = Setting[dict[str, str] | None]("sync_gone_back", "device", None, _gone_back)

# Going back to a backup was given up as Stickle quit, the notes left as they
# were (on a computer that syncs, where it waits for sync to end): told at the
# top of Stickle Manager in the run that follows.
GOING_BACK_FAILED = Setting[bool]("going_back_failed", "device", False, _flag)

# The secret notes, still sealed for the recovery key this computer had before
# it took the others', were sealed for theirs once opened: said at the top of
# Stickle Manager until the user says OK.
SYNC_SECRETS_RESEALED = Setting[bool]("sync_secrets_resealed", "device", False, _flag)


def _matched(value: object) -> TypeGuard[dict[str, object] | None]:
    """{"notes": how many were sealed again, "old_key": whether the old recovery
    key opens none of them any more}."""
    if value is None:
        return True
    if not isinstance(value, dict):
        return False
    fields = cast(dict[str, object], value)
    return (
        set(fields) == {"notes", "old_key"}
        and _count(fields["notes"])
        and isinstance(fields["old_key"], bool)
    )


# The secret notes' password matched with the others' (this computer's notes
# sealed again with their key): said at the top of Stickle Manager until OK.
SYNC_SECRETS_MATCHED = Setting[dict[str, object] | None](
    "sync_secrets_matched", "device", None, _matched
)


def _let_go(value: object) -> TypeGuard[list[dict[str, str | None]]]:
    """Each {"note": its id, "by": the name of the computer that made it secret,
    or null when it is not known}."""
    if not isinstance(value, list):
        return False
    for each in cast(list[object], value):
        if not isinstance(each, dict):
            return False
        fields = cast(dict[str, object], each)
        if set(fields) != {"note", "by"} or not isinstance(fields["note"], str):
            return False
        if not (fields["by"] is None or isinstance(fields["by"], str)):
            return False
    return True


# Notes made secret on another computer while they were edited here in the
# clear, what was written here let go of (stickle.sync.merge): said at the top
# of Stickle Manager, one at a time, until OK.
SYNC_LET_GO = Setting[list[dict[str, str | None]]]("sync_let_go", "device", [], _let_go)

# Every setting, by its key (a test checks none is left out).
SETTINGS: dict[str, Setting[object]] = {
    s.key: s  # pyright: ignore[reportAssignmentType]
    for s in (
        DEVICE_ID,
        DEFAULT_NOTE_COLOR,
        APP_MENU_ASKED,
        USAGE,
        RECOVERY_KEY_KEPT,
        RECOVERY_KEY_KEPT_UNTIL_0_6,
        RECOVERY_KEY_OFFERED_AGAIN,
        LIST_WINDOW_SIZE,
        SHORTCUTS,
        UPDATE_CHECK,
        UPDATE_CHECKED_AT,
        NEWS_SEEN,
        MAGNET,
        RELOCK_MINUTES,
        LOCK_ON_LEAVE,
        RANDOM_COLOR,
        LAST_USED_COLOR,
        PROTECTION_CHANGES,
        MORNING,
        SNOOZE_MINUTES,
        RECENT_CALENDARS,
        SYNC_EVERY,
        SYNC_METERED,
        METERED_TOLD,
        METERED_SHOWN,
        DEVICE_NAME,
        HIDE_FOR_FULL_SCREEN,
        FULL_SCREEN_EXCEPTIONS,
        CLOUD_FOLDER_TOLD,
        CLOUD_FOLDER_SEEN,
        SYNC_STOP_TOLD,
        SYNC_STOP_SEEN,
        SYNC_TRASHED,
        SYNC_GONE_BACK,
        GOING_BACK_FAILED,
        SYNC_SECRETS_RESEALED,
        SYNC_SECRETS_MATCHED,
        SYNC_LET_GO,
    )
}
# Those that follow the user to every device.
SHARED = tuple(key for key, each in SETTINGS.items() if each.scope == "shared")


def _decoded(text: object) -> object:
    try:
        return json.loads(str(text))
    except ValueError:
        return None


def let_go(connection: apsw.Connection, keys: Iterable[str] = SHARED) -> None:
    """These shared settings as never changed here, whatever they hold: the
    value another device gave one comes in its place (this one's stays where
    none did)."""
    for key in keys:
        if connection.execute("SELECT 1 FROM shared_settings WHERE key = ?", (key,)).fetchall():
            record_stamps.let_go(connection, SETTING, key, [VALUE])


class Settings:
    def __init__(
        self,
        connection: apsw.Connection,
        clock: Clock = utc_now,
        millis: Callable[[], int] | None = None,
    ) -> None:
        """millis: the time a shared setting changed is stamped with (as notes
        are: the cloud's, while syncing); by default, the clock's."""
        self._db = connection
        self._clock = clock
        self._millis = millis or (lambda: millis_at(self._clock()))

    def get[T](self, setting: Setting[T]) -> T:
        table = "device_settings" if setting.scope == "device" else "shared_settings"
        rows = self._db.execute(
            f"SELECT value FROM {table} WHERE key = ?", (setting.key,)
        ).fetchall()
        if not rows:
            return setting.default
        value: object = json.loads(str(rows[0][0]))
        # A value that no longer fits (edited by hand, older app) falls back to the default.
        return value if setting.check(value) else setting.default

    def set[T](self, setting: Setting[T], value: T) -> None:
        if not setting.check(value):
            raise InvalidSettingError(f"{setting.key}: {value!r}")
        encoded = json.dumps(value)
        with self._db:
            if setting.scope == "device":
                self._db.execute(
                    "INSERT INTO device_settings (key, value) VALUES (?, ?)"
                    " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                    (setting.key, encoded),
                )
            else:
                rows = self._db.execute(
                    "SELECT value FROM shared_settings WHERE key = ?", (setting.key,)
                ).fetchall()
                if rows and _decoded(rows[0][0]) == value:
                    return  # as it is: no change for the other devices
                self._db.execute(
                    "INSERT INTO shared_settings (key, value, updated_at, updated_by)"
                    " VALUES (?, ?, ?, ?) ON CONFLICT (key) DO UPDATE SET"
                    " value = excluded.value, updated_at = excluded.updated_at,"
                    " updated_by = excluded.updated_by",
                    # Not made here if there is none yet: sync goes by this device's id.
                    (setting.key, encoded, self._clock(), self.get(DEVICE_ID) or ""),
                )
                record_stamps.changed(self._db, SETTING, setting.key, [VALUE], self._millis())

    def clear[T](self, setting: Setting[T]) -> None:
        """Back to its default, its row gone: a device's own setting (a shared
        one is set to its default, for the other devices to follow)."""
        assert setting.scope == "device", setting.key
        table = "device_settings" if setting.scope == "device" else "shared_settings"
        with self._db:
            self._db.execute(f"DELETE FROM {table} WHERE key = ?", (setting.key,))

    def device_id(self) -> str:
        """This device's identity, created on first use."""
        current = self.get(DEVICE_ID)
        if current is None:
            current = str(uuid.uuid4())
            self.set(DEVICE_ID, current)
        return current


class KeptRecoveryKey:
    """Whether the user said they keep the recovery key the notes have now;
    key_id says which one that is (None without one, or unreadable)."""

    def __init__(self, settings: Settings, key_id: Callable[[], str | None]) -> None:
        self._settings = settings
        self._key_id = key_id

    def is_kept(self) -> bool:
        current = self._key_id()
        return current is not None and self._settings.get(RECOVERY_KEY_KEPT) == current

    def keep(self) -> None:
        """The user said the one the notes have now is kept somewhere safe."""
        current = self._key_id()
        if current is not None:
            self._settings.set(RECOVERY_KEY_KEPT, current)

    def forget(self) -> None:
        """A new one is about to be made: none is kept until the user says so."""
        self._settings.set(RECOVERY_KEY_KEPT, None)

    def carry_over(self) -> bool:
        """Yes or no on this device, as kept until 0.6, said of the key the notes
        had then: still theirs, as making one cleared it first. Taken once the
        key can be read (else tried again next time); whether a yes was taken."""
        taken = False
        if self._settings.get(RECOVERY_KEY_KEPT_UNTIL_0_6):
            current = self._key_id()
            if current is None:
                return False
            self._settings.set(RECOVERY_KEY_KEPT, current)
            taken = True
        self._settings.clear(RECOVERY_KEY_KEPT_UNTIL_0_6)
        return taken
