"""A window coming up in front of another of Stickle's does not hide it whole."""

from hypothesis import given
from hypothesis import strategies as st

from stickle.core.apart import GAP, SEEN, TITLE, clear_of, hides
from stickle.core.layout import Rect

AREA = Rect(0, 0, 1600, 1152)
# As a Windows 11 VM showed them: the settings, then the Stickle window over them.
SETTINGS = Rect(561, 240, 456, 631)
MANAGER = Rect(562, 195, 476, 739)


def test_the_stickle_window_over_the_settings_hides_them() -> None:
    # One pixel of them was left on the left: as good as gone.
    assert hides(MANAGER, SETTINGS)
    assert not hides(SETTINGS, MANAGER)


def test_a_window_seen_enough_past_the_one_in_front_is_not_hidden() -> None:
    other = Rect(500, 300, 400, 400)
    for seen in (
        Rect(500 + SEEN, 300, 400, 400),  # its left strip
        Rect(500 - SEEN, 300, 400, 400),  # its right strip
        Rect(500, 300 + SEEN, 400, 400),  # its top: the title bar
        Rect(500, 300 - SEEN, 400, 400),  # its bottom
    ):
        assert not hides(seen, other)
        assert clear_of(seen, other, AREA) == seen
    assert hides(Rect(500 + SEEN - 1, 300, 400, 400), other)


def test_it_comes_up_beside_on_the_side_with_more_room_tops_level() -> None:
    placed = clear_of(MANAGER, SETTINGS, AREA)
    assert placed == Rect(SETTINGS.right + GAP, SETTINGS.y, MANAGER.width, MANAGER.height)

    nearer_the_right = Rect(1000, 240, 456, 631)
    placed = clear_of(Rect(990, 195, 476, 739), nearer_the_right, AREA)
    assert placed == Rect(1000 - GAP - 476, 240, 476, 739)


def test_beside_it_stays_inside_the_work_area_from_top_to_bottom() -> None:
    low = Rect(561, 500, 456, 631)
    placed = clear_of(Rect(562, 450, 476, 739), low, AREA)
    assert placed.y == AREA.bottom - 739
    assert placed.bottom == AREA.bottom


def test_with_no_room_beside_it_slides_towards_the_roomier_side() -> None:
    area = Rect(0, 0, 800, 600)
    other = Rect(200, 100, 400, 400)
    placed = clear_of(Rect(150, 50, 500, 500), other, area)
    assert placed == Rect(0, 100, 500, 500)
    assert not hides(placed, other)


def test_with_no_room_across_it_leaves_the_title_bar_seen() -> None:
    area = Rect(0, 0, 520, 700)
    other = Rect(10, 100, 500, 400)
    placed = clear_of(Rect(0, 50, 520, 520), other, area)
    assert placed == Rect(0, 100 + TITLE, 520, 520)


def test_lowered_it_is_brought_inside_the_work_area_across_too() -> None:
    # Nearly as wide as the screen, it had come up past its right edge.
    other = Rect(100, 60, 516, 478)
    placed = clear_of(Rect(90, 50, 788, 522), other, Rect(0, 0, 800, 800))
    assert placed == Rect(12, 60 + TITLE, 788, 522)


def test_where_nothing_helps_it_comes_up_where_it_would_have() -> None:
    area = Rect(0, 0, 520, 560)
    front = Rect(0, 0, 520, 560)
    assert clear_of(front, Rect(10, 10, 500, 500), area) == front


def test_on_a_second_monitor_it_stays_on_that_one() -> None:
    area = Rect(-1600, 0, 1600, 900)
    other = Rect(-1100, 150, 456, 631)
    placed = clear_of(Rect(-1110, 100, 476, 739), other, area)
    assert area.x <= placed.x and placed.right <= area.right
    assert not hides(placed, other)


def inside(window: Rect, area: Rect) -> bool:
    return (
        area.x <= window.x
        and window.right <= area.right
        and area.y <= window.y
        and window.bottom <= area.bottom
    )


areas = st.builds(
    Rect,
    st.integers(-3000, 3000),
    st.integers(-2000, 2000),
    st.integers(640, 4000),
    st.integers(480, 3000),
)


@st.composite
def windows_in(draw: st.DrawFn, area: Rect) -> Rect:
    width = draw(st.integers(120, area.width))
    height = draw(st.integers(60, area.height))
    x = draw(st.integers(area.x, area.right - width))
    y = draw(st.integers(area.y, area.bottom - height))
    return Rect(x, y, width, height)


@st.composite
def two_windows(draw: st.DrawFn) -> tuple[Rect, Rect, Rect]:
    area = draw(areas)
    return draw(windows_in(area)), draw(windows_in(area)), area


@given(two_windows())
def test_moved_or_not_it_never_leaves_the_work_area_nor_hides_the_other(
    windows: tuple[Rect, Rect, Rect],
) -> None:
    front, other, area = windows
    placed = clear_of(front, other, area)

    assert (placed.width, placed.height) == (front.width, front.height)
    if not hides(front, other):
        assert placed == front
    if placed != front:
        assert inside(placed, area)
        assert not hides(placed, other)
