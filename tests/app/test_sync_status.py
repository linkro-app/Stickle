"""The one line that says how sync stands: which of them shows, and what it says."""

import pytest
from PySide6.QtCore import QDate, QDateTime, QLocale, QTime
from pytestqt.qtbot import QtBot

from stickle.app.sync_status import SyncStatus
from stickle.app.syncing import Ended
from stickle.app.times import moment_text
from stickle.data.sync_connection import ONEDRIVE, WEBDAV
from stickle.sync.engine import GETTING, PUTTING, Report
from stickle.sync.outcome import Outcome, Stopped
from stickle.sync.schedule import ONLY_ASKED

CLOUD = WEBDAV


class Line:
    """The line, and what it is told of."""

    def __init__(self, stopped: Stopped | None = None) -> None:
        self.to_put = 0
        self.changed_here: set[str] = set()  # notes changed here, not in the cloud yet
        self.synced: QDateTime | None = QDateTime(QDate.currentDate(), QTime(14, 5))
        self.status = SyncStatus(
            CLOUD,
            stopped,
            lambda among: self.to_put if among is None else len(set(among) & self.changed_here),
            lambda: self.synced,
        )
        self.changes = 0
        self.status.changed.connect(self._changed)

    def _changed(self) -> None:
        self.changes += 1

    def ended(self, outcome: Outcome = Outcome(), report: Report | None = None) -> str:  # noqa: B008
        self.status.round_ended(Ended(report or Report(), outcome))
        return self.status.text()


def at_two_past_five() -> str:
    return QLocale().toString(QTime(14, 5), QLocale.FormatType.ShortFormat)


def test_it_says_when_it_last_went_through(qtbot: QtBot) -> None:
    line = Line()
    assert line.status.text() == f"Synced with WebDAV · {at_two_past_five()}"


def test_a_day_that_was_not_today_is_said_too(qtbot: QtBot) -> None:
    line = Line()
    line.synced = QDateTime(QDate.currentDate().addDays(-1), QTime(14, 5))
    text = line.ended()
    assert text == f"Synced with WebDAV · {moment_text(line.synced)}"


def test_before_anything_is_known_it_says_nothing(qtbot: QtBot) -> None:
    line = Line()
    line.synced = None
    assert line.ended() == ""


def test_stopped_as_it_was_left_is_said_before_any_round(qtbot: QtBot) -> None:
    line = Line(Stopped.SIGN_IN)
    assert line.status.text() == "Sync stopped — check your server password"


def test_a_round_going_through_ends_that(qtbot: QtBot) -> None:
    line = Line(Stopped.SIGN_IN)
    assert line.ended().startswith("Synced with")


def test_a_full_cloud_is_said_until_there_is_room(qtbot: QtBot) -> None:
    line = Line()
    assert line.ended(Outcome(full=True)) == "Uploads stopped — your WebDAV is full"
    assert line.ended().startswith("Synced with")


def test_stopped_goes_before_full(qtbot: QtBot) -> None:
    line = Line()
    text = line.ended(Outcome(Stopped.BIG_CHANGE, full=True))
    assert text == "Sync stopped — check a big change from another computer"


def test_how_far_it_has_got_is_said_of_more_than_twenty_notes(qtbot: QtBot) -> None:
    line = Line()
    line.status.moved(PUTTING, 340, 1000)
    number = QLocale().toString(1000)
    assert line.status.text() == f"Uploading to WebDAV · 340 of {number} notes"
    line.status.moved(GETTING, 3, 21)
    assert line.status.text() == "Downloading from WebDAV · 3 of 21 notes"


def test_a_few_notes_on_the_move_are_not_said(qtbot: QtBot) -> None:
    line = Line()
    before, told = line.status.text(), line.changes
    line.status.moved(PUTTING, 1, 20)
    assert line.status.text() == before
    assert line.changes == told


def test_how_far_is_gone_once_the_round_is_over(qtbot: QtBot) -> None:
    line = Line()
    line.status.moved(PUTTING, 340, 1000)
    assert line.ended().startswith("Synced with")


def test_with_no_answer_it_says_offline(qtbot: QtBot) -> None:
    line = Line()
    assert line.ended(Outcome(wait=15.0, failures=1, offline=True)) == "Offline"


def test_offline_says_what_waits_to_go_up(qtbot: QtBot) -> None:
    line = Line()
    line.to_put = 3
    text = line.ended(Outcome(wait=15.0, failures=1, offline=True))
    assert text == "Offline · 3 note(s) to upload"


def test_an_answer_that_says_it_failed_is_not_offline(qtbot: QtBot) -> None:
    line = Line()
    line.to_put = 3
    assert (
        line.ended(Outcome(wait=15.0, failures=1)) == "3 note(s) to upload · trying again shortly"
    )


def test_failing_with_nothing_to_upload_stays_as_it_was(qtbot: QtBot) -> None:
    line = Line()
    assert line.ended(Outcome(wait=15.0, failures=1)).startswith("Synced with")


def test_notes_a_round_passed_over_are_said_though_it_went_through(qtbot: QtBot) -> None:
    line = Line()
    line.changed_here = {"a", "b"}
    text = line.ended(report=Report(left=["a", "b", "a"]))
    assert text == "2 note(s) to upload · trying again shortly"


def test_notes_left_only_to_be_read_again_are_not_said_to_upload(qtbot: QtBot) -> None:
    # A file that did not open, a secret note waiting for its key's box: to get,
    # not to put.
    line = Line()
    line.changed_here = {"mine"}
    assert line.ended(report=Report(left=["mine", "theirs"])) == (
        "1 note(s) to upload · trying again shortly"
    )
    assert line.ended(report=Report(left=["theirs"])).startswith("Synced with")


def test_how_far_is_told_at_most_twice_a_second(qtbot: QtBot) -> None:
    line = Line()
    line.status.moved(PUTTING, 21, 1000)
    for done in range(22, 60):
        line.status.moved(PUTTING, done, 1000)
    assert line.changes == 1
    assert line.status.text().startswith("Uploading to WebDAV · 59 of")  # the line is up to date
    # Past half a second for sure: a wait's timer may end up to 5% early (Qt's
    # coarse timers), and 520 ms once ended before 500 had gone by.
    qtbot.wait(600)
    line.status.moved(PUTTING, 60, 1000)
    assert line.changes == 2


def test_a_new_round_tells_how_far_at_once(qtbot: QtBot) -> None:
    line = Line()
    line.status.moved(PUTTING, 21, 1000)
    line.ended()
    told = line.changes
    line.status.moved(PUTTING, 22, 1000)
    assert line.changes == told + 1


def test_it_says_whether_there_was_no_answer_and_what_is_to_do(qtbot: QtBot) -> None:
    line = Line()
    assert not line.status.offline and not line.status.halted
    line.ended(Outcome(wait=15.0, failures=1, offline=True))
    assert line.status.offline and not line.status.halted
    line.ended(Outcome(full=True))
    assert line.status.halted and not line.status.offline
    line.ended(Outcome(Stopped.SIGN_IN))
    assert line.status.halted and not line.status.update_carries_on
    line.ended(Outcome(Stopped.NEWER))
    assert line.status.update_carries_on
    line.ended()
    assert not line.status.halted and not line.status.offline


def test_stopped_as_it_was_left_is_what_there_is_to_do(qtbot: QtBot) -> None:
    assert Line(Stopped.BIG_CHANGE).status.halted


def test_changing_what_a_round_changed_happens_once(qtbot: QtBot) -> None:
    line = Line()
    line.ended()
    assert line.changes == 1
    line.status.moved(PUTTING, 21, 22)
    assert line.changes == 2


# OneDrive: signed in through Microsoft, and the app registered there


def onedrive_line(stopped: Stopped | None = None) -> SyncStatus:
    moment = QDateTime(QDate.currentDate(), QTime(14, 5))
    return SyncStatus(ONEDRIVE, stopped, lambda _among: 0, lambda: moment)


def test_onedrive_is_named_as_it_names_itself(qtbot: QtBot) -> None:
    assert onedrive_line().text() == f"Synced with OneDrive · {at_two_past_five()}"


def test_onedrive_signed_out_asks_for_signing_in_again(qtbot: QtBot) -> None:
    status = onedrive_line(Stopped.SIGN_IN)
    assert status.text() == "Sync stopped — sign in to OneDrive again"
    assert status.notice() == (
        "Stickle was signed out of OneDrive, so sync stopped. Sign in again to carry on."
        " Your notes are still on this computer."
    )
    assert status.way_on() == "Sign &in again…"
    assert status.asks_sign_in


def test_microsoft_blocking_stickle_is_said_as_microsoft(qtbot: QtBot) -> None:
    status = onedrive_line(Stopped.NO_ACCESS)
    assert status.text() == "Sync stopped — Microsoft has blocked Stickle"
    assert status.notice() == (
        "Microsoft has blocked Stickle, so sync stopped. Your notes are still on this"
        " computer. Until a new version fixes this, you can use another cloud."
    )
    assert status.way_on() == "&Open connection settings"
    assert not status.asks_sign_in


def test_what_is_the_same_for_every_cloud_names_onedrive(qtbot: QtBot) -> None:
    assert onedrive_line(Stopped.VAULT_GONE).text() == (
        "Sync stopped — the Stickle folder is gone from OneDrive"
    )
    status = onedrive_line()
    status.round_ended(Ended(Report(), Outcome(full=True)))
    assert status.text() == "Uploads stopped — your OneDrive is full"
    assert status.notice().startswith("OneDrive is full, so uploads stopped.")


# On a metered connection, as chosen for it


@pytest.mark.parametrize(
    ("every", "said"),
    [
        (30 * 60.0, "Metered connection: every 30 minutes"),
        (60 * 60.0, "Metered connection: every hour"),
        (ONLY_ASKED, "Metered connection: only when you choose Sync now"),
    ],
)
def test_on_a_metered_connection_it_says_how_it_goes_after_when(
    qtbot: QtBot, every: float, said: str
) -> None:
    line = Line()
    line.status.set_metered(every)
    assert line.changes == 1
    # A line of its own: appended to the line of how sync stands, it ran on too long.
    assert line.status.text() == f"Synced with WebDAV · {at_two_past_five()}"
    assert line.status.metered_text() == said
    line.status.set_metered(None)
    assert line.status.text() == f"Synced with WebDAV · {at_two_past_five()}"
    assert line.status.metered_text() == ""


def test_only_asked_for_what_waits_to_go_up_waits_for_that(qtbot: QtBot) -> None:
    line = Line()
    line.status.set_metered(ONLY_ASKED)
    line.to_put = 3
    text = line.ended(Outcome(wait=15.0, failures=1))
    assert text == "3 note(s) to upload"  # not "trying again shortly": no round does
    assert line.status.metered_text() == "Metered connection: only when you choose Sync now"


def test_while_something_else_is_told_first_it_does_not_say_it_is_metered(
    qtbot: QtBot,
) -> None:
    line = Line()
    line.status.set_metered(60 * 60.0)
    line.ended(Outcome(wait=15.0, failures=1, offline=True))
    assert line.status.metered_text() == ""
    line.ended(Outcome(Stopped.SIGN_IN))
    assert line.status.metered_text() == ""
    line.ended()
    assert line.status.metered_text() == "Metered connection: every hour"


def test_before_anything_is_known_it_says_it_is_metered(qtbot: QtBot) -> None:
    line = Line()
    line.synced = None
    line.ended()
    line.status.set_metered(60 * 60.0)
    assert line.status.text() == ""
    assert line.status.metered_text() == "Metered connection: every hour"
