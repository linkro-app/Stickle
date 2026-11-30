"""Secret notes and the recovery key: the recovery key opens them too, a new one
made with their key opens them at once, and no step that stops halfway leaves
them out of reach of both their password and a recovery key."""

import secrets
from pathlib import Path

import pytest
from test_unlock import FAST, Store

from stickle.app import application
from stickle.crypto import key_files, recovery, secret_notes
from stickle.crypto.following import digest_of
from stickle.crypto.key_files import B, C
from stickle.crypto.keyfile import KeyFileError, WrongPasswordError, encode_slot, wrap_with_password
from stickle.crypto.recovery import (
    OLD_SLOT,
    RecoveryKeyTypoError,
    WrongRecoveryKeyError,
    canonical,
    generate,
)
from stickle.crypto.sealed import SealedSlot
from stickle.crypto.secret_notes import NotKeptForRecoveryKeyError
from stickle.crypto.vault_keys import RECOVERY_KEY
from stickle.data.schema import open_store
from stickle.data.settings import Settings
from stickle.unlock import Unlock


def master_passwords(unlock: Unlock) -> application.MasterPasswords:
    found = application.master_passwords(unlock)
    assert found is not None
    return found


KEY = secrets.token_bytes(32)
SECRET = "secret notes 1"


def unlocked(folder: Path) -> Unlock:
    unlock = Unlock(folder, Store("has_key"), FAST, master_strength=FAST)
    unlock.opened_key = KEY
    return unlock


def with_old_recovery_key(unlock: Unlock) -> str:
    """A recovery key as Stickle made them until 0.5: the database key wrapped with it."""
    old = generate()
    wrapped = wrap_with_password(KEY, canonical(old), 2, 8192, slot_name=OLD_SLOT)
    unlock.files.save(B, {OLD_SLOT: encode_slot(wrapped)})
    return old


def test_turned_on_they_open_with_the_recovery_key_too(tmp_path: Path) -> None:
    unlock = unlocked(tmp_path)
    recovery_key = unlock.make_recovery_key(KEY)

    key = unlock.turn_on_secret_notes(SECRET)

    assert unlock.open_secret_notes(SECRET) == key
    assert unlock.open_secret_notes_with_recovery_key(recovery_key) == key
    assert unlock.secret_notes_kept_for_recovery_key
    with pytest.raises(WrongRecoveryKeyError):
        unlock.open_secret_notes_with_recovery_key(generate())
    with pytest.raises(RecoveryKeyTypoError):
        unlock.open_secret_notes_with_recovery_key(recovery_key[:-1])


def test_the_master_password_does_not_open_them(tmp_path: Path) -> None:
    unlock = unlocked(tmp_path)
    unlock.make_recovery_key(KEY)
    unlock.set_master_password(KEY, "correct horse battery staple")
    unlock.turn_on_secret_notes(SECRET)

    assert not hasattr(unlock, "open_secret_notes_with_master")
    with pytest.raises(WrongPasswordError):
        unlock.open_secret_notes("correct horse battery staple")


@pytest.mark.parametrize("recovery_key", ["none", "old"])
def test_not_turned_on_without_a_recovery_key_to_seal_them_for(
    tmp_path: Path, recovery_key: str
) -> None:
    unlock = unlocked(tmp_path)
    if recovery_key == "old":
        with_old_recovery_key(unlock)

    with pytest.raises(KeyFileError):
        unlock.turn_on_secret_notes(SECRET)
    assert not unlock.has_secret_notes


def test_an_old_recovery_key_typed_once_opens_them_from_then_on(tmp_path: Path) -> None:
    unlock = unlocked(tmp_path)
    old = with_old_recovery_key(unlock)
    assert unlock.recovery_key_is_old

    with pytest.raises(WrongRecoveryKeyError):
        unlock.upgrade_recovery_key(generate())
    assert unlock.recovery_key_is_old
    unlock.upgrade_recovery_key(old)

    assert not unlock.recovery_key_is_old
    assert unlock.recovery_key_made_at is None  # not made now: when, still unknown
    assert unlock.open_with_recovery_key(old) == KEY  # the same key, as before
    key = unlock.turn_on_secret_notes(SECRET)
    assert unlock.open_secret_notes_with_recovery_key(old) == key


def test_an_old_recovery_key_for_other_notes_is_refused(tmp_path: Path) -> None:
    unlock = unlocked(tmp_path)
    old = with_old_recovery_key(unlock)
    unlock.opened_key = secrets.token_bytes(32)  # these notes opened with another key

    with pytest.raises(WrongRecoveryKeyError):
        unlock.upgrade_recovery_key(old)
    assert unlock.recovery_key_is_old


def test_a_new_recovery_key_made_with_their_key_opens_them_and_the_old_one_no_longer(
    tmp_path: Path,
) -> None:
    unlock = unlocked(tmp_path)
    first = unlock.make_recovery_key(KEY)
    key = unlock.turn_on_secret_notes(SECRET)

    second = unlock.make_recovery_key(KEY, key)

    assert unlock.open_secret_notes_with_recovery_key(second) == key
    assert unlock.open_with_recovery_key(second) == KEY
    with pytest.raises(WrongRecoveryKeyError):
        unlock.open_secret_notes_with_recovery_key(first)


def test_made_without_their_key_they_are_kept_for_it_once_opened(tmp_path: Path) -> None:
    unlock = unlocked(tmp_path)
    unlock.make_recovery_key(KEY)
    key = unlock.turn_on_secret_notes(SECRET)
    second = unlock.make_recovery_key(KEY)  # their key not at hand
    assert not unlock.secret_notes_kept_for_recovery_key
    with pytest.raises(NotKeptForRecoveryKeyError):
        unlock.open_secret_notes_with_recovery_key(second)

    unlock.keep_secret_notes_for_recovery_key(unlock.open_secret_notes(SECRET))

    assert unlock.secret_notes_kept_for_recovery_key
    assert unlock.open_secret_notes_with_recovery_key(second) == key


def test_the_new_recovery_key_not_written_the_old_one_still_opens_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Their key keeps the pair of before aside first, then the new pair is
    # written, then their key is sealed for it. Cut off at the pair, the old
    # recovery key still opens the notes and the secret notes, at once.
    unlock = unlocked(tmp_path)
    first = unlock.make_recovery_key(KEY)
    key = unlock.turn_on_secret_notes(SECRET)

    def cut_off(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("stickle.unlock.save_recovery_slot", cut_off)
    with pytest.raises(OSError):
        unlock.make_recovery_key(KEY, key)
    monkeypatch.undo()

    assert unlock.open_with_recovery_key(first) == KEY
    assert unlock.secret_notes_kept_for_recovery_key
    assert unlock.open_secret_notes_with_recovery_key(first) == key
    assert unlock.secret_notes_pair_aside is None  # nothing told of it


def test_the_last_write_failing_b_goes_back_and_the_one_before_opens_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Their key not sealed for the new pair, the new one is not put in place:
    # B goes back to the pair of before, whose recovery key opens all still.
    unlock = unlocked(tmp_path)
    first = unlock.make_recovery_key(KEY)
    key = unlock.turn_on_secret_notes(SECRET)

    def cut_off(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("stickle.crypto.secret_notes.keep_for_recovery_key", cut_off)
    with pytest.raises(OSError):
        unlock.put_recovery_key(KEY, recovery.generate(), key)
    monkeypatch.undo()

    assert unlock.open_with_recovery_key(first) == KEY
    assert unlock.open_secret_notes_with_recovery_key(first) == key


class _Stopped(BaseException):
    """Stickle stopped there, as if the computer went off."""


def opens_secret(unlock: Unlock, typed: str) -> bytes | None:
    try:
        return unlock.open_secret_notes_with_recovery_key(typed)
    except WrongRecoveryKeyError, NotKeptForRecoveryKeyError:
        return None


def stopping_at(monkeypatch: pytest.MonkeyPatch, stop_at: int) -> None:
    """Every key file written from now on counted, Stickle stopping at stop_at."""
    real = key_files.write_bytes
    done = [0]

    def write_bytes(path: Path, data: bytes) -> None:
        done[0] += 1
        if done[0] - 1 == stop_at:
            raise _Stopped
        real(path, data)

    monkeypatch.setattr(key_files, "write_bytes", write_bytes)


@pytest.mark.parametrize("stop_at", range(7))
def test_stopped_at_any_write_a_recovery_key_the_user_has_opens_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_at: int
) -> None:
    unlock = unlocked(tmp_path)
    first = unlock.make_recovery_key(KEY)
    key = unlock.turn_on_secret_notes(SECRET)
    stopping_at(monkeypatch, stop_at)
    try:
        made = unlock.make_recovery_key(KEY, key)
    except _Stopped:
        made = None  # never shown
    monkeypatch.undo()

    again = unlocked(tmp_path)  # started again
    has = [first] if made is None else [made]
    assert any(opens_secret(again, typed) == key for typed in has)


@pytest.mark.parametrize("stop_at", range(7))
def test_stopped_then_the_others_recovery_key_taken_the_one_before_still_opens_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_at: int
) -> None:
    # Syncing, the computers' recovery key taken before their password is typed
    # again: the one the user had before it opens the secret notes meanwhile.
    unlock = unlocked(tmp_path)
    first = unlock.make_recovery_key(KEY)
    key = unlock.turn_on_secret_notes(SECRET)
    stopping_at(monkeypatch, stop_at)
    try:
        made = unlock.make_recovery_key(KEY, key)
    except _Stopped:
        made = None
    monkeypatch.undo()
    again = unlocked(tmp_path)
    current = recovery.read_recovery(again.files)
    assert isinstance(current, SealedSlot)
    theirs_typed = generate()
    theirs = recovery.make_recovery_slot(KEY, theirs_typed, "2026-11-16T09:00:00.000Z")

    assert again.follow(RECOVERY_KEY, theirs, digest_of(current), before_sync=False)

    has = [first] if made is None else [first, made]
    assert any(opens_secret(again, typed) == key for typed in has)
    if secret_notes.has_pair_aside(again.files):  # told as the one before the others'
        assert again.secret_notes_pair_aside is False
    unlock_after = unlocked(tmp_path)
    unlock_after.keep_secret_notes_for_recovery_key(unlock_after.open_secret_notes(SECRET))
    assert opens_secret(unlock_after, theirs_typed) == key


@pytest.mark.parametrize("secret_notes", [False, True])
def test_a_new_recovery_key_is_put_in_place_only_once_the_user_keeps_it(
    tmp_path: Path, secret_notes: bool
) -> None:
    # Shown, and its window closed without saying it is kept (or Stickle
    # stopped meanwhile): nothing changed, the one before opens all still.
    unlock = unlocked(tmp_path)
    connection = open_store(tmp_path / "notes.db", KEY)
    settings = Settings(connection)
    keys = application.recovery_keys(unlock, settings)
    assert keys is not None and keys.make_with_secret is not None
    first = keys.make()
    keys.kept()
    secret = unlock.turn_on_secret_notes(SECRET) if secret_notes else None

    second = keys.make_with_secret(secret) if secret is not None else keys.make()

    assert keys.was_kept()  # still the one before
    assert unlock.open_with_recovery_key(first) == KEY
    with pytest.raises(WrongRecoveryKeyError):
        unlock.open_with_recovery_key(second)
    if secret is not None:
        assert unlock.open_secret_notes_with_recovery_key(first) == secret

    keys.kept()

    assert keys.was_kept()
    assert unlock.open_with_recovery_key(second) == KEY
    with pytest.raises(WrongRecoveryKeyError):
        unlock.open_with_recovery_key(first)
    if secret is not None:
        assert unlock.open_secret_notes_with_recovery_key(second) == secret
    connection.close()


def test_a_new_recovery_key_let_go_of_leaves_all_as_it_was(tmp_path: Path) -> None:
    unlock = unlocked(tmp_path)
    connection = open_store(tmp_path / "notes.db", KEY)
    settings = Settings(connection)
    keys = application.recovery_keys(unlock, settings)
    assert keys is not None and keys.make_with_secret is not None
    first = keys.make()
    keys.kept()
    secret = unlock.turn_on_secret_notes(SECRET)
    keys.make_with_secret(secret)

    keys.discard()  # Later
    keys.kept()  # nothing shown any more: the one there, kept as it was

    assert unlock.open_with_recovery_key(first) == KEY
    assert unlock.open_secret_notes_with_recovery_key(first) == secret
    assert keys.was_kept()
    connection.close()


def _disk_full(*_args: object) -> None:
    raise OSError("disk full")


def test_kept_the_last_write_failing_it_is_still_to_keep_and_the_one_before_opens_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unlock = unlocked(tmp_path)
    connection = open_store(tmp_path / "notes.db", KEY)
    settings = Settings(connection)
    keys = application.recovery_keys(unlock, settings)
    assert keys is not None and keys.make_with_secret is not None
    first = keys.make()
    keys.kept()
    secret = unlock.turn_on_secret_notes(SECRET)
    second = keys.make_with_secret(secret)

    monkeypatch.setattr("stickle.crypto.secret_notes.keep_for_recovery_key", _disk_full)
    with pytest.raises(OSError):
        keys.kept()  # Done: not saved, the window stays
    monkeypatch.undo()

    assert unlock.open_with_recovery_key(first) == KEY
    assert unlock.open_secret_notes_with_recovery_key(first) == secret
    assert keys.was_kept()  # the one before, as it was
    keys.kept()  # Done again: saved now
    assert unlock.open_with_recovery_key(second) == KEY
    assert unlock.open_secret_notes_with_recovery_key(second) == secret
    connection.close()


def test_a_damaged_key_file_is_never_sealed_over(tmp_path: Path) -> None:
    unlock = unlocked(tmp_path)
    unlock.make_recovery_key(KEY)
    key = unlock.turn_on_secret_notes(SECRET)
    unlock.make_recovery_key(KEY)
    for path in (unlock.files.path(C), unlock.files.second_path(C)):
        path.write_bytes(b"damaged")

    assert unlock.secret_notes_kept_for_recovery_key  # nothing to do: not written over
    with pytest.raises(KeyFileError):
        unlock.keep_secret_notes_for_recovery_key(key)
    assert unlock.files.path(C).read_bytes() == b"damaged"


def test_the_recovery_key_slot_stays_as_recovery_makes_it(tmp_path: Path) -> None:
    unlock = unlocked(tmp_path)
    recovery_key = unlock.make_recovery_key(KEY)
    slot = recovery.read_recovery(unlock.files)
    assert slot is not None and recovery.unwrap(slot, recovery_key) == KEY


# Sync: the recovery key of the computers this one syncs with taken for its own


def the_vaults_pair() -> tuple[SealedSlot, str]:
    typed = generate()
    return recovery.make_recovery_slot(
        secrets.token_bytes(32), typed, "2026-11-15T00:00:00Z"
    ), typed


def taken_from_the_vault(unlock: Unlock, before_sync: bool = True) -> str:
    pair = recovery.read_recovery(unlock.files)
    assert isinstance(pair, SealedSlot)
    theirs, typed = the_vaults_pair()
    assert unlock.follow(RECOVERY_KEY, theirs, digest_of(pair), before_sync)
    return typed


def test_taken_from_the_vault_the_old_recovery_key_opens_the_secret_notes_until_opened(
    tmp_path: Path,
) -> None:
    unlock = unlocked(tmp_path)
    own = unlock.make_recovery_key(KEY)
    key = unlock.turn_on_secret_notes(SECRET)
    told: list[str] = []
    passwords = application.secret_passwords(
        unlock, master_passwords(unlock), resealed=lambda: told.append("resealed")
    )
    assert passwords is not None

    theirs = taken_from_the_vault(unlock)

    assert unlock.open_with_recovery_key(theirs) == KEY  # the notes, with the others' key
    assert passwords.aside() is True
    assert passwords.open_with_recovery_key(own) == key  # the secret notes, with the old one
    assert told == ["resealed"]  # and from then on with the others'
    assert passwords.aside() is None
    assert unlock.open_secret_notes_with_recovery_key(theirs) == key
    with pytest.raises((WrongRecoveryKeyError, NotKeptForRecoveryKeyError)):
        unlock.open_secret_notes_with_recovery_key(own)


def test_opened_with_their_password_they_are_sealed_for_the_others_key_and_told_once(
    tmp_path: Path,
) -> None:
    unlock = unlocked(tmp_path)
    unlock.make_recovery_key(KEY)
    key = unlock.turn_on_secret_notes(SECRET)
    told: list[str] = []
    passwords = application.secret_passwords(
        unlock, master_passwords(unlock), resealed=lambda: told.append("resealed")
    )
    assert passwords is not None
    theirs = taken_from_the_vault(unlock)
    with pytest.raises(NotKeptForRecoveryKeyError):  # the others' key: not yet
        unlock.open_secret_notes_with_recovery_key(theirs)

    passwords.open(SECRET)
    passwords.open(SECRET)

    assert told == ["resealed"]
    assert unlock.open_secret_notes_with_recovery_key(theirs) == key


def test_sealed_again_for_another_reason_nothing_is_told(tmp_path: Path) -> None:
    unlock = unlocked(tmp_path)
    unlock.make_recovery_key(KEY)
    unlock.turn_on_secret_notes(SECRET)
    unlock.make_recovery_key(KEY)  # made without their key, as an earlier build did
    told: list[str] = []
    passwords = application.secret_passwords(
        unlock, master_passwords(unlock), resealed=lambda: told.append("resealed")
    )
    assert passwords is not None

    passwords.open(SECRET)

    assert unlock.secret_notes_kept_for_recovery_key
    assert told == []


def test_the_secret_notes_kept_for_tells_the_pair_they_open_with(tmp_path: Path) -> None:
    unlock = unlocked(tmp_path)
    unlock.make_recovery_key(KEY)
    pair = recovery.read_recovery(unlock.files)
    assert isinstance(pair, SealedSlot)
    assert unlock.secret_notes_kept_for(b"any")  # none yet: nothing to tell
    unlock.turn_on_secret_notes(SECRET)

    assert unlock.secret_notes_kept_for(pair.public)
    assert not unlock.secret_notes_kept_for(the_vaults_pair()[0].public)


def test_taken_from_another_computer_the_old_one_is_not_this_computers_from_before(
    tmp_path: Path,
) -> None:
    unlock = unlocked(tmp_path)
    unlock.make_recovery_key(KEY)
    unlock.turn_on_secret_notes(SECRET)
    passwords = application.secret_passwords(unlock, master_passwords(unlock))
    assert passwords is not None

    taken_from_the_vault(unlock, before_sync=False)

    assert unlock.secret_notes_pair_aside is False
    assert passwords.aside() is False
