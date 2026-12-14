"""Where a window comes up so as not to hide another of Stickle's whole.

Two windows of Stickle's both come up in the middle of the screen: the
settings, the smaller, went entirely behind the Stickle window opened after
them, as if closed. A window about to come up in front of another that it
would hide is put beside it instead, tops level, on the side with more room;
with no room on either side, slid towards the roomier one as far as the work
area allows; failing that, low enough to leave the other's title bar seen.
Rectangles are windows' outer frames, in the work area's coordinates.
"""

from stickle.core.layout import Rect

SEEN = 32  # less than this of a window past the one in front, on every side: hidden
GAP = 12  # between two windows side by side
TITLE = 48  # of a window left seen above the one in front: its title bar


def hides(front: Rect, other: Rect) -> bool:
    """Whether front, in front of other, leaves less than SEEN of it seen on every side."""
    return (
        front.x - other.x < SEEN
        and other.right - front.right < SEEN
        and front.y - other.y < SEEN
        and other.bottom - front.bottom < SEEN
    )


def clear_of(front: Rect, other: Rect, area: Rect) -> Rect:
    """Where front goes, coming up in front of other, inside area: where it is
    unless it would hide other; where it is too if nothing inside area helps."""
    if not hides(front, other):
        return front
    top = max(min(other.y, area.bottom - front.height), area.y)
    left_room = other.x - area.x
    right_room = area.right - other.right
    left = Rect(other.x - GAP - front.width, top, front.width, front.height)
    right = Rect(other.right + GAP, top, front.width, front.height)
    sides = [(left_room, left), (right_room, right)]
    if right_room > left_room:
        sides.reverse()
    for room, beside in sides:
        if room >= front.width + GAP:
            return beside
    # Partly beside: as far towards the roomier side as the area allows.
    x = area.x if left_room >= right_room else area.right - front.width
    slid = Rect(x, top, front.width, front.height)
    if not hides(slid, other):
        return slid
    across = max(min(front.x, area.right - front.width), area.x)
    lower = Rect(across, other.y + TITLE, front.width, front.height)
    if lower.bottom <= area.bottom:
        return lower
    return front
