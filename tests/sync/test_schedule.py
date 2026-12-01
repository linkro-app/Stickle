"""When rounds of sync are due."""

import pytest

from stickle.sync.schedule import (
    BIG_EDIT_WAIT,
    DAY,
    EDIT_WAIT,
    EVERY,
    FOCUS_AT_LEAST,
    LOOK_AGAIN,
    OFFLINE_AGAIN,
    ONLY_ASKED,
    START_WAIT,
    WOKE_WAIT,
    Schedule,
)


def after_first(now: float = 0.0, **given: object) -> Schedule:
    """As it is once the first round, a full look, went through at now."""
    schedule = Schedule(now - START_WAIT, **given)  # pyright: ignore[reportArgumentType]
    assert schedule.begin(now) is True
    schedule.ended(now)
    return schedule


def due(schedule: Schedule) -> float:
    at = schedule.next_at()
    assert at is not None
    return at


def test_the_first_round_comes_soon_after_the_start_and_looks_at_everything() -> None:
    schedule = Schedule(100.0)
    assert due(schedule) == 100.0 + START_WAIT
    assert schedule.begin(due(schedule)) is True


def test_nothing_changed_a_look_every_five_minutes() -> None:
    schedule = after_first()
    assert due(schedule) == EVERY
    assert schedule.begin(EVERY) is False


def test_the_look_is_as_often_as_set() -> None:
    assert due(after_first(every=30.0)) == 30.0


def test_an_edit_goes_five_seconds_after_the_last_change() -> None:
    schedule = after_first()
    schedule.edited(10.0)
    assert due(schedule) == 10.0 + EDIT_WAIT
    schedule.edited(13.0)
    assert due(schedule) == 13.0 + EDIT_WAIT


def test_a_big_note_waits_a_minute() -> None:
    schedule = after_first()
    schedule.edited(10.0, big=True)
    assert due(schedule) == 10.0 + BIG_EDIT_WAIT


def test_a_big_note_goes_when_it_is_left() -> None:
    schedule = after_first()
    schedule.edited(10.0, big=True)
    schedule.left(12.0)
    assert due(schedule) == 12.0


def test_leaving_a_note_starts_nothing_if_no_big_one_waits() -> None:
    schedule = after_first()
    schedule.left(12.0)
    assert due(schedule) == EVERY


def test_a_small_edit_does_not_wait_for_a_big_one() -> None:
    schedule = after_first()
    schedule.edited(10.0, big=True)
    schedule.edited(11.0)
    assert due(schedule) == 11.0 + EDIT_WAIT


def test_coming_to_the_front_sends_what_waits_at_once() -> None:
    schedule = after_first()
    schedule.edited(10.0)
    schedule.focused(11.0)
    assert due(schedule) == 11.0


def test_coming_to_the_front_looks_only_if_the_last_look_is_old_enough() -> None:
    schedule = after_first(100.0)
    schedule.focused(100.0 + FOCUS_AT_LEAST - 1)
    assert due(schedule) == 100.0 + EVERY
    schedule.focused(100.0 + FOCUS_AT_LEAST)
    assert due(schedule) == 100.0 + FOCUS_AT_LEAST


def test_waking_looks_once_the_network_may_be_back() -> None:
    schedule = after_first()
    schedule.woke(50.0)
    assert due(schedule) == 50.0 + WOKE_WAIT


def test_an_edit_over_that_held_what_came_looks_at_once() -> None:
    schedule = after_first()
    schedule.let_go(50.0)
    assert due(schedule) == 50.0


def test_a_change_the_cloud_tells_of_looks_at_once() -> None:
    schedule = after_first()
    schedule.changed_elsewhere(50.0)
    assert due(schedule) == 50.0
    assert schedule.begin(50.0) is False


def test_a_change_told_while_a_round_runs_brings_another() -> None:
    schedule = after_first()
    schedule.woke(50.0)
    schedule.begin(50.0)
    schedule.changed_elsewhere(51.0)
    schedule.ended(52.0)
    assert due(schedule) == 51.0


def test_asking_is_a_full_look_at_once() -> None:
    schedule = after_first()
    schedule.asked(50.0)
    assert due(schedule) == 50.0
    assert schedule.begin(50.0) is True


def test_a_full_look_a_day_after_the_last() -> None:
    schedule = after_first()
    schedule.woke(DAY - 1)
    assert schedule.begin(DAY - 1) is False
    schedule.ended(DAY - 1)
    schedule.woke(DAY)
    assert schedule.begin(DAY) is True


def test_a_full_look_that_failed_is_done_again() -> None:
    schedule = after_first()
    schedule.asked(50.0)
    assert schedule.begin(50.0) is True
    schedule.ended(60.0, wait=15.0)
    assert schedule.begin(due(schedule)) is True


def test_a_failed_first_round_is_still_a_full_look_next() -> None:
    schedule = Schedule(0.0)
    assert schedule.begin(START_WAIT) is True
    schedule.ended(START_WAIT, wait=15.0)
    assert schedule.begin(due(schedule)) is True


def test_after_a_failure_it_tries_again_as_told() -> None:
    schedule = after_first()
    schedule.woke(50.0)
    schedule.begin(50.0)
    schedule.ended(51.0, wait=15.0)
    assert due(schedule) == 66.0


@pytest.mark.parametrize("event", ["edit", "focus", "wake", "left", "let go", "told"])
def test_while_it_fails_nothing_starts_a_round_sooner(event: str) -> None:
    schedule = after_first()
    schedule.woke(50.0)
    schedule.begin(50.0)
    schedule.ended(51.0, wait=120.0)
    if event == "edit":
        schedule.edited(52.0)
    elif event == "focus":
        schedule.focused(52.0)
    elif event == "wake":
        schedule.woke(52.0)
    elif event == "let go":
        schedule.let_go(52.0)
    elif event == "told":
        schedule.changed_elsewhere(52.0)
    else:
        schedule.edited(52.0, big=True)
        schedule.left(52.0)
    assert due(schedule) == 171.0


def test_asking_does_not_wait_out_a_failure() -> None:
    schedule = after_first()
    schedule.woke(50.0)
    schedule.begin(50.0)
    schedule.ended(51.0, wait=120.0)
    schedule.asked(52.0)
    assert due(schedule) == 52.0


def test_asking_during_a_round_that_fails_is_not_held_back_by_its_failing() -> None:
    schedule = after_first()
    schedule.woke(50.0)
    schedule.begin(50.0)
    schedule.asked(50.5)
    schedule.ended(51.0, wait=120.0)
    assert due(schedule) == 50.5
    assert schedule.held


def test_what_changed_during_a_round_is_not_forgotten() -> None:
    schedule = after_first()
    schedule.woke(50.0)
    schedule.begin(50.0)
    schedule.edited(51.0)
    schedule.ended(52.0)
    assert due(schedule) == 51.0 + EDIT_WAIT
    assert schedule.waiting_to_put


def test_a_round_takes_what_waited_with_it() -> None:
    schedule = after_first()
    schedule.edited(10.0)
    assert schedule.waiting_to_put
    schedule.begin(15.0)
    schedule.ended(16.0)
    assert not schedule.waiting_to_put
    assert due(schedule) == 16.0 + EVERY


@pytest.mark.parametrize("event", ["edit", "focus", "wake", "time"])
def test_stopped_nothing_starts_a_round_by_itself(event: str) -> None:
    schedule = after_first()
    schedule.woke(50.0)
    schedule.begin(50.0)
    schedule.ended(51.0, stopped=True)
    if event == "edit":
        schedule.edited(52.0)
    elif event == "focus":
        schedule.focused(100.0)
    elif event == "wake":
        schedule.woke(52.0)
    assert schedule.next_at() is None
    assert schedule.held


def test_stopped_when_it_starts_it_waits_for_the_user() -> None:
    schedule = Schedule(0.0, stopped=True)
    assert schedule.next_at() is None
    schedule.asked(10.0)
    assert due(schedule) == 10.0


def test_a_round_through_after_being_asked_goes_on_as_usual() -> None:
    schedule = Schedule(0.0, stopped=True)
    schedule.asked(10.0)
    schedule.begin(10.0)
    schedule.ended(11.0)
    assert due(schedule) == 11.0 + EVERY
    assert not schedule.held


def test_setting_the_interval_shorter_applies_at_once() -> None:
    schedule = after_first(100.0)
    schedule.set_every(30.0)
    assert due(schedule) == 130.0


def test_setting_the_interval_longer_does_not_put_off_what_is_due() -> None:
    schedule = after_first(100.0)
    schedule.set_every(3600.0)
    assert due(schedule) == 100.0 + EVERY


def test_a_failing_round_is_held() -> None:
    schedule = after_first()
    schedule.woke(50.0)
    schedule.begin(50.0)
    schedule.ended(51.0, wait=15.0)
    assert schedule.held
    schedule.begin(66.0)
    schedule.ended(67.0)
    assert not schedule.held


def test_hurrying_sends_what_waits_now() -> None:
    schedule = after_first()
    schedule.edited(10.0)
    schedule.edited(11.0, big=True)
    schedule.hurry(12.0)
    assert due(schedule) == 12.0
    schedule.begin(12.0)
    assert not schedule.waiting_to_put


def test_hurrying_with_nothing_waiting_starts_nothing() -> None:
    schedule = after_first()
    schedule.hurry(12.0)
    assert due(schedule) == EVERY


# With no answer at all (no network), what happens here tries again soon


def failed_offline(at: float = 51.0, wait: float = 120.0) -> Schedule:
    schedule = after_first()
    schedule.woke(40.0)
    schedule.begin(50.0)
    schedule.ended(at, wait=wait, offline=True)
    return schedule


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ("edit", 51.0 + OFFLINE_AGAIN),
        ("focus", 51.0 + OFFLINE_AGAIN),
        ("wake", 51.0 + OFFLINE_AGAIN),
        ("told", 51.0 + OFFLINE_AGAIN),
        ("late edit", 90.0 + EDIT_WAIT),
    ],
)
def test_offline_something_happening_tries_again_soon_but_not_at_once(
    event: str, expected: float
) -> None:
    schedule = failed_offline()
    match event:
        case "edit":
            schedule.edited(52.0)
        case "focus":
            schedule.focused(52.0)
        case "wake":
            schedule.woke(52.0)
        case "told":
            schedule.changed_elsewhere(52.0)
        case _:
            schedule.edited(90.0)
    assert due(schedule) == expected


def test_offline_with_nothing_happening_it_waits_as_told() -> None:
    assert due(failed_offline()) == 51.0 + 120.0


def test_failing_with_an_answer_nothing_pulls_it_sooner() -> None:
    schedule = after_first()
    schedule.begin(50.0)
    schedule.ended(51.0, wait=120.0)  # busy, or a server error: as it says
    schedule.edited(52.0)
    assert due(schedule) == 171.0


def test_through_again_it_is_no_longer_offline() -> None:
    schedule = failed_offline()
    schedule.begin(66.0)
    schedule.ended(67.0)
    schedule.begin(68.0)
    schedule.ended(69.0, wait=120.0)  # failing again, with an answer
    schedule.edited(70.0)
    assert due(schedule) == 189.0


# Stopped for what may be dealt with elsewhere, looked at again now and then


def stopped_looking_again() -> Schedule:
    schedule = after_first()
    schedule.begin(50.0)
    schedule.ended(51.0, stopped=True, looks_again=True)
    return schedule


def test_stopped_for_a_big_change_it_looks_again_in_an_hour() -> None:
    schedule = stopped_looking_again()
    assert due(schedule) == 51.0 + LOOK_AGAIN
    assert schedule.held


@pytest.mark.parametrize(
    ("event", "expected"), [("focus", 100.0), ("told", 60.0), ("wake", 60.0 + WOKE_WAIT)]
)
def test_stopped_for_a_big_change_the_cloud_the_front_or_waking_looks_again_sooner(
    event: str, expected: float
) -> None:
    schedule = stopped_looking_again()
    match event:
        case "focus":
            schedule.focused(100.0)
        case "told":
            schedule.changed_elsewhere(60.0)
        case _:
            schedule.woke(60.0)
    assert due(schedule) == expected


def test_stopped_for_a_big_change_an_edit_here_looks_at_nothing() -> None:
    schedule = stopped_looking_again()
    schedule.edited(60.0)
    assert due(schedule) == 51.0 + LOOK_AGAIN


def test_still_stopped_after_looking_again_it_looks_again_an_hour_on() -> None:
    schedule = stopped_looking_again()
    schedule.begin(51.0 + LOOK_AGAIN)
    schedule.ended(52.0 + LOOK_AGAIN, stopped=True, looks_again=True)
    assert due(schedule) == 52.0 + 2 * LOOK_AGAIN


# On a metered connection, as the user chose for it

HOUR = 60 * 60.0


def metered(every: float, now: float = 100.0) -> Schedule:
    schedule = after_first(now)
    schedule.set_metered(now, every)
    return schedule


def test_metered_what_changed_elsewhere_is_looked_for_as_chosen() -> None:
    schedule = metered(HOUR)
    assert due(schedule) == 100.0 + HOUR
    assert schedule.begin(100.0 + HOUR) is False
    schedule.ended(101.0 + HOUR)
    assert due(schedule) == 101.0 + 2 * HOUR


def test_metered_no_more_often_than_set_for_every_connection() -> None:
    schedule = metered(HOUR / 2)
    schedule.set_every(HOUR)  # longer, as set for every connection
    schedule.begin(100.0 + HOUR / 2)
    schedule.ended(100.0 + HOUR / 2)
    assert due(schedule) == 100.0 + HOUR / 2 + HOUR


def test_metered_what_changed_here_still_goes() -> None:
    schedule = metered(HOUR)
    schedule.edited(200.0)
    assert due(schedule) == 200.0 + EDIT_WAIT


@pytest.mark.parametrize("event", ["focus", "wake"])
def test_metered_the_front_and_waking_look_for_nothing(event: str) -> None:
    schedule = metered(HOUR)
    if event == "focus":
        schedule.focused(100.0 + 10 * FOCUS_AT_LEAST)
    else:
        schedule.woke(200.0)
    assert due(schedule) == 100.0 + HOUR


def test_metered_no_full_look_a_day_on_but_asked_for() -> None:
    schedule = metered(HOUR)
    for hour in range(1, 30):  # more than a day of looks
        assert schedule.begin(100.0 + hour * HOUR) is False
        schedule.ended(100.0 + hour * HOUR)
    schedule.asked(100.0 + 30 * HOUR)
    assert schedule.begin(100.0 + 30 * HOUR) is True


def test_metered_only_asked_nothing_starts_a_round_by_itself() -> None:
    schedule = metered(ONLY_ASKED)
    schedule.edited(200.0)
    schedule.focused(300.0)
    schedule.woke(400.0)
    schedule.changed_elsewhere(500.0)
    schedule.let_go(600.0)
    schedule.hurry(700.0)
    assert schedule.next_at() is None
    assert schedule.waiting_to_put
    assert schedule.held  # not even as the app ends


def test_metered_only_asked_asking_is_a_round_at_once_and_then_none() -> None:
    schedule = metered(ONLY_ASKED)
    schedule.edited(200.0)
    schedule.asked(300.0)
    assert due(schedule) == 300.0
    assert schedule.begin(300.0) is True
    schedule.ended(301.0)
    assert not schedule.waiting_to_put
    assert schedule.next_at() is None


def test_metered_only_asked_a_failure_is_not_tried_again_by_itself() -> None:
    schedule = metered(ONLY_ASKED)
    schedule.asked(300.0)
    schedule.begin(300.0)
    schedule.ended(301.0, wait=15.0, offline=True)
    schedule.edited(302.0)
    assert schedule.next_at() is None


@pytest.mark.parametrize("every", [HOUR, ONLY_ASKED])
def test_not_metered_any_more_a_round_at_once_then_as_usual(every: float) -> None:
    schedule = metered(every)
    schedule.set_metered(1000.0, None)
    assert due(schedule) <= 1000.0
    schedule.begin(1000.0)
    schedule.ended(1001.0)
    assert due(schedule) == 1001.0 + EVERY
    assert not schedule.held


def test_not_metered_any_more_soon_after_a_look_a_round_still_comes_at_once() -> None:
    schedule = metered(HOUR)  # a look at 100
    schedule.set_metered(150.0, None)  # before the usual five minutes are up
    assert due(schedule) == 150.0


def test_not_metered_any_more_what_changed_here_meanwhile_goes_at_once() -> None:
    schedule = metered(ONLY_ASKED)
    schedule.edited(200.0)
    schedule.set_metered(1000.0, None)
    assert due(schedule) <= 1000.0
    schedule.begin(1000.0)
    assert not schedule.waiting_to_put


def test_not_metered_any_more_a_full_look_put_off_goes_then() -> None:
    schedule = metered(HOUR)
    for hour in range(1, 26):
        schedule.begin(100.0 + hour * HOUR)
        schedule.ended(100.0 + hour * HOUR)
    schedule.set_metered(100.0 + 26 * HOUR, None)
    assert schedule.begin(due(schedule)) is True


def test_metered_from_the_start_the_first_round_still_comes_but_looks_at_less() -> None:
    schedule = Schedule(0.0)
    schedule.set_metered(0.0, HOUR)
    assert due(schedule) == START_WAIT
    assert schedule.begin(START_WAIT) is False
    schedule.ended(START_WAIT)
    assert due(schedule) == START_WAIT + HOUR


def test_metered_only_asked_from_the_start_no_first_round() -> None:
    schedule = Schedule(0.0)
    schedule.set_metered(0.0, ONLY_ASKED)
    assert schedule.next_at() is None


def test_metered_as_before_changes_nothing() -> None:
    schedule = metered(HOUR)
    schedule.set_metered(500.0, HOUR)
    assert due(schedule) == 100.0 + HOUR
