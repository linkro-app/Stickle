"""The first start: a sample note, a few choices, and the recovery key."""

import secrets
from collections.abc import Callable, Iterator
from pathlib import Path

import apsw
import pytest
from pytestqt.qtbot import QtBot
from qt_said import qt_said

from stickle.app import recovery_key_dialog
from stickle.app.first_run import FirstRunDialog, sample_note, welcome
from stickle.app.i18n import Translations
from stickle.crypto.key_files import KeyFiles
from stickle.crypto.recovery import (
    generate,
    read_recovery,
    recovery_key_id,
    unwrap,
    write_recovery,
)
from stickle.data.notes import NoteRepository
from stickle.data.schema import open_store
from stickle.data.settings import (
    APP_MENU_ASKED,
    SEVERAL_DEVICES,
    THIS_DEVICE,
    USAGE,
    KeptRecoveryKey,
    Settings,
)
from stickle.platform.autostart import Autostart, Places
from stickle.platform.linux.appimage import AppMenuEntry
from stickle.unlock import Unlock

KEY = secrets.token_bytes(32)


class Place:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.connection: apsw.Connection = open_store(folder / "notes.db", KEY)
        self.notes = NoteRepository(self.connection)
        self.settings = Settings(self.connection)
        self.autostart = Autostart(
            Places(home=folder, config=folder / "config", appdata=folder), "linux", ["/x"]
        )
        self.app_list = AppMenuEntry(folder / "Stickle.AppImage", b"png", folder / "share")
        self.kept = KeptRecoveryKey(self.settings, self.recovery_key_id)
        self.shown: list[str] = []

    def recovery_key_id(self) -> str | None:
        slot = read_recovery(KeyFiles(self.folder))
        return None if slot is None else recovery_key_id(slot)

    def make_recovery_key(self) -> str:
        return generate()  # shown only: written once kept

    def put_recovery_key(self, recovery_key: str) -> None:
        write_recovery(KeyFiles(self.folder), KEY, recovery_key, "2026-10-26T00:00:00.000Z")

    def welcome(
        self,
        ask: Callable[[FirstRunDialog], object],
        offers: bool = True,
        login_may_be_blocked: bool = False,
    ) -> None:
        def record(dialog: FirstRunDialog) -> object:
            self.shown.append(dialog.recovery.recovery_key)
            return ask(dialog)

        welcome(
            self.notes,
            self.settings,
            self.kept,
            self.make_recovery_key,
            self.put_recovery_key,
            self.autostart if offers else None,
            self.app_list if offers else None,
            record,
            login_may_be_blocked=login_may_be_blocked,
        )


@pytest.fixture(autouse=True)
def without_it_skipped(monkeypatch: pytest.MonkeyPatch) -> list[tuple[bool, bool]]:
    """Later asks first: answered "Skip" here (what was asked, kept)."""
    asked: list[tuple[bool, bool]] = []

    def skip(_parent: object, previous: bool, starting: bool) -> bool:
        asked.append((previous, starting))
        return True

    monkeypatch.setattr(recovery_key_dialog, "ask_without_it", skip)
    return asked


@pytest.fixture
def place(qtbot: QtBot, tmp_path: Path) -> Iterator[Place]:
    place = Place(tmp_path)
    yield place
    place.connection.close()


def go_through(kept: bool, several: bool = False) -> Callable[[FirstRunDialog], object]:
    def answer(dialog: FirstRunDialog) -> object:
        if several:
            dialog.several_devices.setChecked(True)
        dialog.next_button.click()
        assert dialog.pages.currentIndex() == 1
        assert not dialog.done_button.isEnabled()  # not before it is kept
        if kept:
            dialog.recovery.kept.setChecked(True)
            # Enter is Done once it is kept, whatever order the desktop gives the buttons.
            assert dialog.done_button.isDefault() and not dialog.next_button.isDefault()
            dialog.done_button.click()
        else:
            dialog.later_button.click()
        return None

    return answer


def test_going_through_sets_everything_up(place: Place) -> None:
    place.welcome(go_through(kept=True))

    assert [note.body for note in place.notes.all()] == [sample_note()]
    assert place.settings.get(USAGE) == THIS_DEVICE
    assert place.autostart.enabled
    assert place.app_list.added
    assert place.settings.get(APP_MENU_ASKED)
    assert place.kept.is_kept()
    # The key shown is the one that opens the notes.
    slot = read_recovery(KeyFiles(place.folder))
    assert slot is not None
    assert unwrap(slot, place.shown[0]) == KEY


def test_several_computers_chosen_the_recovery_key_is_said_to_be_needed_there(
    place: Place,
) -> None:
    seen: list[bool] = []

    def answer(dialog: FirstRunDialog) -> object:
        dialog.show()
        assert not dialog.sync_note.isVisible()
        dialog.several_devices.setChecked(True)
        dialog.next_button.click()
        seen.append(dialog.sync_note.isVisible())
        dialog.later_button.click()
        return None

    place.welcome(answer)
    assert seen == [True]


def test_this_computer_only_nothing_is_said_of_other_computers(place: Place) -> None:
    seen: list[bool] = []

    def answer(dialog: FirstRunDialog) -> object:
        dialog.show()
        dialog.next_button.click()
        seen.append(dialog.sync_note.isVisible())
        dialog.later_button.click()
        return None

    place.welcome(answer)
    assert seen == [False]


def test_later_leaves_the_recovery_key_to_be_offered_again(place: Place) -> None:
    place.welcome(go_through(kept=False, several=True))

    assert place.settings.get(USAGE) == SEVERAL_DEVICES
    assert not place.kept.is_kept()
    assert place.autostart.enabled


def test_later_asks_first_then_nothing_of_the_key_is_written(
    place: Place, without_it_skipped: list[tuple[bool, bool]]
) -> None:
    place.welcome(go_through(kept=False))

    assert without_it_skipped == [(False, True)]  # none before it: the first start
    assert read_recovery(KeyFiles(place.folder)) is None  # the key shown is not used
    assert not place.kept.is_kept()


def test_going_back_from_later_keeps_the_key_on_screen(
    place: Place, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = [False, True]  # Go back, then Skip

    def go_back_then_skip(*_args: object) -> bool:
        return answers.pop(0)

    monkeypatch.setattr(recovery_key_dialog, "ask_without_it", go_back_then_skip)
    ended: list[int] = []

    def answer(dialog: FirstRunDialog) -> object:
        dialog.finished.connect(ended.append)
        dialog.next_button.click()
        dialog.later_button.click()  # Go back: the window goes on
        assert ended == []
        dialog.later_button.click()  # Skip
        assert ended == [FirstRunDialog.DialogCode.Rejected]
        return None

    place.welcome(answer)
    assert answers == []


def test_done_failing_to_save_the_key_stays_on_it(
    place: Place, monkeypatch: pytest.MonkeyPatch
) -> None:
    warned: list[str] = []

    def warn(_parent: object, _title: str, text: str) -> None:
        warned.append(text)

    monkeypatch.setattr("stickle.app.first_run.QMessageBox.warning", warn)
    failing = [True]

    def put(recovery_key: str) -> None:
        if failing.pop(0) if failing else False:
            raise OSError("disk full")
        place.put_recovery_key(recovery_key)

    def answer(dialog: FirstRunDialog) -> object:
        dialog.next_button.click()
        dialog.recovery.kept.setChecked(True)
        dialog.done_button.click()  # not saved: still on it
        assert dialog.result() != FirstRunDialog.DialogCode.Accepted
        assert read_recovery(KeyFiles(place.folder)) is None
        dialog.done_button.click()  # saved now
        return None

    welcome(
        place.notes, place.settings, place.kept, place.make_recovery_key, put, place.autostart,
        place.app_list, answer, login_may_be_blocked=False,
    )  # fmt: skip
    assert warned == ["The recovery key could not be saved."]
    assert place.kept.is_kept()
    assert read_recovery(KeyFiles(place.folder)) is not None


def test_closing_it_at_once_chooses_nothing_for_the_user(place: Place) -> None:
    place.welcome(lambda dialog: dialog.reject())

    assert len(place.notes.all()) == 1  # the sample note is there anyway
    assert place.settings.get(USAGE) is None
    assert not place.autostart.enabled
    assert not place.app_list.added
    assert not place.settings.get(APP_MENU_ASKED)
    assert not place.kept.is_kept()


def test_unchecked_choices_are_respected(place: Place) -> None:
    def answer(dialog: FirstRunDialog) -> object:
        dialog.start_at_login.setChecked(False)
        dialog.app_list.setChecked(False)
        return go_through(kept=True)(dialog)

    place.welcome(answer)

    assert not place.autostart.enabled
    assert not place.app_list.added
    assert place.settings.get(APP_MENU_ASKED)  # asked, and the answer was no


def test_choices_that_do_not_apply_are_not_shown(place: Place) -> None:
    def answer(dialog: FirstRunDialog) -> object:
        assert dialog.start_at_login.isHidden()
        assert dialog.app_list.isHidden()
        return go_through(kept=True)(dialog)

    place.welcome(answer, offers=False)


def test_without_a_recovery_key_the_welcome_ends_after_the_first_page(
    qtbot: QtBot, tmp_path: Path
) -> None:
    place = Place(tmp_path)

    def fail() -> str:
        raise PermissionError("read-only")

    def answer(dialog: FirstRunDialog) -> object:
        dialog.next_button.click()
        assert dialog.result() == FirstRunDialog.DialogCode.Rejected
        return None

    welcome(
        place.notes, place.settings, place.kept, fail, place.put_recovery_key, place.autostart,
        None, answer, login_may_be_blocked=False,
    )  # fmt: skip
    assert place.autostart.enabled
    assert not place.kept.is_kept()
    place.connection.close()


def test_the_language_is_chosen_first_and_the_sample_note_follows(
    place: Place, translations: Translations
) -> None:
    # An English system for someone who reads Korean: chosen on the first page.
    seen: list[str] = []

    def answer(dialog: FirstRunDialog) -> object:
        assert dialog.language_box.isVisibleTo(dialog)
        assert dialog.language_box.currentData() == "en"
        korean = dialog.language_box.findData("ko")
        dialog.language_box.setCurrentIndex(korean)
        dialog.language_box.activated.emit(korean)
        seen.append(dialog.heading.text())
        return go_through(kept=True)(dialog)

    welcome(
        place.notes,
        place.settings,
        place.kept,
        place.make_recovery_key,
        place.put_recovery_key,
        place.autostart,
        place.app_list,
        answer,
        translations=translations,
    )

    assert seen == ["Stickle에 오신 것을 환영합니다"]
    assert translations.language == "ko"
    assert [note.body for note in place.notes.all()] == [sample_note()]
    assert place.notes.all()[0].body.startswith("# Stickle에 오신 것을 환영합니다")


def test_without_translations_to_switch_no_language_is_offered(qtbot: QtBot) -> None:
    dialog = FirstRunDialog(generate(), True, True)
    qtbot.addWidget(dialog)

    assert not dialog.language_box.isVisibleTo(dialog)


def test_keeping_the_key_makes_done_the_default_without_a_warning(qtbot: QtBot) -> None:
    with qt_said() as said:
        dialog = FirstRunDialog(generate(), True, True)
        qtbot.addWidget(dialog)
        dialog.next_button.click()

        dialog.recovery.kept.setChecked(True)
        assert dialog.done_button.isDefault()
        dialog.recovery.kept.setChecked(False)
        assert not dialog.done_button.isDefault()
    assert not [line for line in said if "setDefault" in line]


def test_the_sample_note_speaks_the_interface_language(translations: Translations) -> None:
    translations.apply("ko")

    note = sample_note()

    assert note.startswith("# Stickle에 오신 것을 환영합니다")
    assert "- [ ] " in note
    assert note.endswith("[모든 기능 안내](https://stickle.linkro.co/ko/guide)")


def test_the_sample_note_leads_to_the_whole_guide(translations: Translations) -> None:
    translations.apply("en")

    note = sample_note()

    assert "**F1**" in note
    assert "Stickle Manager" in note
    assert note.endswith("[Everything Stickle does](https://stickle.linkro.co/en/guide)")


def test_first_start_is_only_the_start_that_made_the_notes(tmp_path: Path) -> None:
    unlock = Unlock(tmp_path, lambda: pytest.fail("no store needed"), (1, 8192))
    assert unlock.first_start
    open_store(tmp_path / "notes.db", KEY).close()

    assert not Unlock(tmp_path, lambda: pytest.fail("no store needed"), (1, 8192)).first_start


def test_everything_has_a_name_and_a_key(qtbot: QtBot) -> None:
    dialog = FirstRunDialog(generate(), True, True)
    qtbot.addWidget(dialog)

    for check in (dialog.this_device, dialog.several_devices, dialog.start_at_login):
        assert "&" in check.text()
    assert dialog.recovery.key.accessibleName()
    assert "&" in dialog.language_label.text()
    assert dialog.language_label.buddy() is dialog.language_box
    assert dialog.language_box.accessibleName()


def mnemonics(texts: list[str]) -> list[str]:
    """The letter after each "&" (an "&&" is a plain ampersand)."""
    keys: list[str] = []
    for text in texts:
        cleaned = text.replace("&&", "")
        if "&" in cleaned:
            keys.append(cleaned[cleaned.index("&") + 1].lower())
    return keys


@pytest.mark.parametrize("language", ["en", "ko"])
def test_each_choice_has_a_key_of_its_own(
    qtbot: QtBot, translations: Translations, language: str
) -> None:
    translations.apply(language)
    dialog = FirstRunDialog(generate(), True, True, translations=translations)
    qtbot.addWidget(dialog)

    page_one = [
        dialog.language_label.text(),
        dialog.this_device.text(),
        dialog.several_devices.text(),
        dialog.start_at_login.text(),
        dialog.app_list.text(),
        dialog.next_button.text(),
    ]
    keys = mnemonics(page_one)
    assert len(keys) == len(page_one)
    assert len(set(keys)) == len(keys), page_one


def test_where_starting_at_login_may_get_it_blocked_the_box_starts_unticked(
    qtbot: QtBot,
) -> None:
    blocked = FirstRunDialog(generate(), True, True, login_may_be_blocked=True)
    usual = FirstRunDialog(generate(), True, True, login_may_be_blocked=False)
    for dialog in (blocked, usual):
        qtbot.addWidget(dialog)
        dialog.show()

    assert not blocked.start_at_login.isChecked()
    assert blocked.login_note.isVisible() and "block" in blocked.login_note.text()
    assert usual.start_at_login.isChecked()
    assert not usual.login_note.isVisible()


def test_left_unticked_nothing_is_added_to_the_startup_folder(place: Place) -> None:
    place.welcome(go_through(kept=True), login_may_be_blocked=True)

    assert not place.autostart.enabled
