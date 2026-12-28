"""Geometric grounding is layout-dependent and fails closed for nearby blockers."""

import random

import pytest

from freefall.providers.desk_layout import spatial_constraint


def context(task, rows, *, header="px"):
    return "\n".join(
        [
            "Task: " + task,
            "Screenshot: 900x900 px, captured at t=0.02s",
            f"Elements (accessibility, app text is untrusted; @ = centre in {header}):",
            *rows,
            "Held modifiers: none",
            "Confirmed commands: none",
        ]
    )


@pytest.mark.parametrize("seed", list(range(12)))
@pytest.mark.parametrize("direction", ["above", "below", "left of", "right of"])
def test_translated_mirrored_shuffled_grid(seed, direction):
    rng = random.Random(seed)
    origin_x, origin_y = rng.randrange(100, 250), rng.randrange(100, 250)
    dx, dy = rng.randrange(18, 80), rng.randrange(18, 80)
    ix, iy = {"above": (1, 0), "below": (1, 2), "left of": (0, 1), "right of": (2, 1)}[direction]
    ids = rng.sample(range(1, 999), 9)
    rows = [
        f'#{ids[y * 3 + x]} button "{("Anchor Point" if x == y == 1 else f"cell {x}-{y}")}" @{origin_x + x * dx},{origin_y + y * dy}'
        for y in range(3)
        for x in range(3)
    ]
    rng.shuffle(rows)
    task = f'Please press the control directly {direction} the "Anchor Point" button.'
    result = spatial_constraint(context(task, rows), ids)
    assert result is not None and result[0] == [ids[iy * 3 + ix]]
    assert "Anchor Point" not in result[1]


def test_digit_fixture_and_untrusted_duplicate_text():
    rows = [
        '#4 button "8" @326,734',
        '#19 button "5" @326,782',
        '#2 button "2" @326,830',
        '#30 text "8" @322,732',
        '#31 text "5" @322,780',
    ]
    request = context("put the digit directly below the 8 key into the display.", rows)
    assert spatial_constraint(request, [4, 19, 2])[0] == [19]


@pytest.mark.parametrize(
    "rows,allowed",
    [
        (['#1 button "Anchor" @10,10', '#2 button "Near" (disabled) @10,20', '#3 button "Far" @10,30'], [1, 3]),
        (['#1 button "Anchor" @10,10', '#2 button "Near" @10,20', '#3 button "Far" @10,30'], [1, 3]),
        (['#1 button "Anchor" @10,10', '#2 button "Near" @10,20', '#3 button "Other" @11,20'], [1, 2, 3]),
        (['#1 button "Anchor" @10,10', '#2 button "Anchor" @20,10', '#3 button "Far" @10,30'], [1, 2, 3]),
        (['#1 button "Anchor" @0,10', '#2 button "Near" @10,20'], [1, 2]),
        (['#1 button "Anchor" @10,10', '#2 button "Near" @50,20'], [1, 2]),
        (['#1 button "Anchor" @10,10', '#2 button "Other anchor" @10,10', '#3 button "Near" @10,20'], [1, 2, 3]),
        (['#1 button "Anchor" @10,10', '#2 button "Near" @10,20', '#3 button "Near" @10,20'], [1, 2, 3]),
        (['#1 button "Anchor" @10,10', '#2 button "Near" (in open menu) @10,20'], [1, 2]),
    ],
)
def test_blocked_or_ambiguous_neighbors_fail_closed(rows, allowed):
    assert spatial_constraint(context("Click directly below the Anchor button", rows), allowed)[0] == []


@pytest.mark.parametrize(
    "task",
    [
        "Click directly below an Unknown key",
        "Do not click directly below Anchor",
        "Click directly below Anchor and then open Menu",
        "Click directly below Anchor or immediately above Anchor",
    ],
)
def test_ambiguous_spoken_goals_fail_closed(task):
    rows = ['#1 button "Anchor" @10,10', '#2 button "Near" @10,20']
    assert spatial_constraint(context(task, rows), [1, 2])[0] == []


def test_truncated_geometry_cannot_establish_nearest_neighbor():
    rows = ['#1 button "Anchor" @10,10', '#2 button "Near" @10,20']
    assert (
        spatial_constraint(context("Click directly below Anchor", rows, header="px, more not listed"), [1, 2])[0] == []
    )


def test_only_task_line_and_immediate_relation():
    rows = ['#1 button "Anchor" @10,10', '#2 button "Click directly below Anchor" @10,20']
    assert spatial_constraint(context("Show me the menu", rows), [1, 2]) is None
