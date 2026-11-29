"""Working out a weight goal's target date from its start, target and rate.

Garmin stores the weight goal's `targetDate` next to the starting weight,
target weight and weekly rate it follows from. `set_weight_goal` moves the date
when one of the others changes, so the stored plan keeps adding up.
"""
import pytest

from garmin_mcp.nutrition import _weight_goal_days, project_weight_goal_target_date

# A real plan: 82 kg -> 90 kg at 250 g a week, set on 2026-11-14.
STORED = {
    "weightChangeType": "GAIN",
    "startingWeight": 82000,
    "targetWeightGoal": 90000,
    "weightChangeRate": 250,
    "targetDate": "2027-06-26",
}


def test_stored_plan_projects_to_its_own_target_date():
    """The rule reproduces the date Garmin stored for the unchanged plan."""
    assert project_weight_goal_target_date(STORED, "2026-11-29", 82000, 90000, 250) == "2027-06-26"


def test_faster_rate_brings_the_date_forward_from_the_plan_start():
    # 32 weeks becomes 16, counted from 2026-11-14 rather than from the day of the change.
    assert project_weight_goal_target_date(STORED, "2026-11-29", 82000, 90000, 500) == "2027-03-06"


def test_new_target_weight_moves_the_date():
    assert project_weight_goal_target_date(STORED, "2026-11-29", 82000, 88000, 250) == "2027-05-01"


def test_loss_goal_uses_the_distance_not_the_sign():
    stored = {**STORED, "weightChangeType": "LOSS", "startingWeight": 90000, "targetWeightGoal": 82000}
    assert project_weight_goal_target_date(stored, "2026-11-29", 90000, 82000, 500) == "2027-03-06"


def test_restart_counts_from_the_day_given():
    assert (
        project_weight_goal_target_date(STORED, "2026-11-29", 85000, 90000, 250, restart=True)
        == "2027-04-18"
    )


@pytest.mark.parametrize("stored", [
    {},
    None,
    {**STORED, "targetDate": None},
    {**STORED, "targetDate": "soon"},
    {**STORED, "weightChangeRate": 0},
    {**STORED, "startingWeight": None},
])
def test_counts_from_the_day_given_when_the_stored_start_is_unknown(stored):
    assert project_weight_goal_target_date(stored, "2026-11-29", 85000, 90000, 250) == "2027-04-18"


def test_stored_plan_starting_after_the_day_is_ignored():
    """A stored plan that works back to a later start cannot have begun then."""
    stored = {**STORED, "targetDate": "2028-01-01"}
    assert project_weight_goal_target_date(stored, "2026-11-29", 85000, 90000, 250) == "2027-04-18"


def test_part_weeks_round_up_to_a_whole_day():
    # 1 kg at 0.3 kg a week is 23.33 days.
    assert project_weight_goal_target_date({}, "2026-11-29", 85000, 86000, 300) == "2026-12-23"


@pytest.mark.parametrize("start, target, rate", [
    (None, 90000, 250),
    (82000, None, 250),
    (82000, 90000, None),
    (82000, 90000, 0),
    (82000, 90000, -250),
    ("82000", 90000, 250),
    (True, 90000, 250),
])
def test_no_date_without_a_start_target_and_rate(start, target, rate):
    assert _weight_goal_days(start, target, rate) is None
    assert project_weight_goal_target_date(STORED, "2026-11-29", start, target, rate) is None


def test_goal_already_at_target_takes_no_days():
    assert _weight_goal_days(90000, 90000, 250) == 0
