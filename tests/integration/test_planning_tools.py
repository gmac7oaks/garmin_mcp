"""
Integration tests for the planning module MCP tools: calendar week, race
events, notes, moving items, training plans, and editing or copying saved
workouts. Uses a mocked Garmin client; no network access.
"""
import copy
import json

import pytest
from mcp.server.fastmcp import FastMCP

from garmin_mcp import planning


@pytest.fixture
def app_with_planning(mock_garmin_client):
    planning.configure(mock_garmin_client)
    app = FastMCP("Test Planning")
    return planning.register_tools(app)


def _text(result):
    return result[0][0].text


def _json(result):
    return json.loads(_text(result))


def _week():
    return {
        "calendarItems": [
            {"id": 5, "itemType": "note", "title": "Physio", "date": "2026-11-30"},
            {"id": 9, "itemType": "workout", "title": "Push", "date": "2026-11-29"},
        ]
    }


def _event():
    return {
        "id": 77,
        "eventName": "Ultra Tour of Arran",
        "date": "2027-04-24",
        "isRace": True,
        "location": "Brodick",
        "note": "",
    }


def _strength_workout(weight=60.0, reps=8.0):
    return {
        "workoutId": 111,
        "workoutName": "Push",
        "sportType": {"sportTypeId": 5, "sportTypeKey": "strength_training"},
        "workoutSegments": [{
            "segmentOrder": 1,
            "sportType": {"sportTypeId": 5, "sportTypeKey": "strength_training"},
            "workoutSteps": [{
                "type": "ExecutableStepDTO",
                "stepOrder": 1,
                "stepType": {"stepTypeId": 3, "stepTypeKey": "interval"},
                "endCondition": {"conditionTypeId": 10, "conditionTypeKey": "reps"},
                "endConditionValue": reps,
                "targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target"},
                "category": "BENCH_PRESS",
                "exerciseName": "BARBELL_BENCH_PRESS",
                "weightValue": weight,
                "weightUnit": {"unitId": 8, "unitKey": "kilogram", "factor": 1000.0},
            }],
        }],
    }


# --- read tools -------------------------------------------------------------

READ_CASES = [
    ("get_calendar_week", {}, "get_calendar_week", (None, 1)),
    (
        "get_calendar_week",
        {"date": "2026-11-28", "week_starts_on": "sunday"},
        "get_calendar_week",
        ("2026-11-28", 0),
    ),
    ("get_calendar_event", {"event_id": 77}, "get_calendar_event", (77,)),
    ("get_active_training_plans", {}, "get_active_training_plans", (None,)),
    ("get_training_plan_tasks", {"plan_id": 3}, "get_training_plan_tasks", (3,)),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, args, method, expected", READ_CASES)
async def test_read_tools_pass_arguments_and_return_data(
    app_with_planning, mock_garmin_client, tool, args, method, expected
):
    payload = {"trainingPlanList": [{"trainingPlanId": 3}], "calendarItems": []}
    getattr(mock_garmin_client, method).return_value = payload

    result = await app_with_planning.call_tool(tool, args)

    getattr(mock_garmin_client, method).assert_called_once_with(*expected)
    assert _json(result) == payload


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, args, method, expected", READ_CASES)
async def test_read_tools_report_errors(
    app_with_planning, mock_garmin_client, tool, args, method, expected
):
    getattr(mock_garmin_client, method).side_effect = Exception("API Error")

    text = _text(await app_with_planning.call_tool(tool, args))

    assert text.startswith("Error") and "API Error" in text


@pytest.mark.asyncio
async def test_active_training_plans_with_an_empty_list(app_with_planning, mock_garmin_client):
    mock_garmin_client.get_active_training_plans.return_value = {"trainingPlanList": []}

    text = _text(await app_with_planning.call_tool("get_active_training_plans", {}))

    assert text == "No active training plans."


@pytest.mark.asyncio
async def test_search_training_plans_pages(app_with_planning, mock_garmin_client):
    mock_garmin_client.search_training_plans.return_value = {"trainingPlanList": [{"name": "5K"}]}

    result = await app_with_planning.call_tool("search_training_plans", {"start": 21, "limit": 10})

    mock_garmin_client.search_training_plans.assert_called_once_with(start=21, limit=10)
    assert _json(result)["trainingPlanList"][0]["name"] == "5K"


@pytest.mark.asyncio
async def test_search_training_plans_error(app_with_planning, mock_garmin_client):
    mock_garmin_client.search_training_plans.side_effect = Exception("API Error")

    text = _text(await app_with_planning.call_tool("search_training_plans", {}))

    assert text.startswith("Error")


@pytest.mark.asyncio
async def test_get_training_plan_falls_back_to_the_adaptive_endpoint(
    app_with_planning, mock_garmin_client
):
    mock_garmin_client.get_training_plan_by_id.side_effect = Exception("API Error 404")
    mock_garmin_client.get_adaptive_training_plan_by_id.return_value = {"name": "Coach Jeff 10K"}

    data = _json(await app_with_planning.call_tool("get_training_plan", {"plan_id": 3}))

    assert data == {"name": "Coach Jeff 10K"}


@pytest.mark.asyncio
async def test_get_training_plan_not_found(app_with_planning, mock_garmin_client):
    mock_garmin_client.get_training_plan_by_id.return_value = {}
    mock_garmin_client.get_adaptive_training_plan_by_id.return_value = {}

    text = _text(await app_with_planning.call_tool("get_training_plan", {"plan_id": 3}))

    assert text == "No training plan found with ID 3."


# --- race events ------------------------------------------------------------

@pytest.mark.asyncio
async def test_update_calendar_event_merges_changes_into_the_full_event(
    app_with_planning, mock_garmin_client
):
    mock_garmin_client.get_calendar_event.return_value = _event()

    data = _json(await app_with_planning.call_tool(
        "update_calendar_event", {"event_id": 77, "changes": {"note": "Goal: finish"}}
    ))

    sent_id, sent = mock_garmin_client.update_calendar_event.call_args.args
    assert sent_id == 77
    assert sent == {**_event(), "note": "Goal: finish"}
    assert data["status"] == "success"
    assert data["after"]["note"] == "Goal: finish"
    assert data["changed_fields"] == ["note"]


@pytest.mark.asyncio
async def test_update_calendar_event_refuses_id_fields(app_with_planning, mock_garmin_client):
    text = _text(await app_with_planning.call_tool(
        "update_calendar_event", {"event_id": 77, "changes": {"id": 78}}
    ))

    assert "can't be changed: id" in text
    mock_garmin_client.update_calendar_event.assert_not_called()


@pytest.mark.asyncio
async def test_update_calendar_event_needs_changes(app_with_planning, mock_garmin_client):
    text = _text(await app_with_planning.call_tool(
        "update_calendar_event", {"event_id": 77, "changes": {}}
    ))

    assert "non-empty" in text
    mock_garmin_client.update_calendar_event.assert_not_called()


@pytest.mark.asyncio
async def test_update_calendar_event_error_is_structured(app_with_planning, mock_garmin_client):
    mock_garmin_client.get_calendar_event.return_value = _event()
    mock_garmin_client.update_calendar_event.side_effect = Exception("API Error 500 - boom")

    data = _json(await app_with_planning.call_tool(
        "update_calendar_event", {"event_id": 77, "changes": {"note": "x"}}
    ))

    assert data["status"] == "error"
    assert data["tool"] == "update_calendar_event"
    assert data["write_committed"] == "unknown"


@pytest.mark.asyncio
async def test_delete_calendar_event_previews_then_deletes(app_with_planning, mock_garmin_client):
    mock_garmin_client.get_calendar_event.return_value = _event()

    preview = _json(await app_with_planning.call_tool("delete_calendar_event", {"event_id": 77}))
    assert preview["status"] == "needs_confirmation"
    assert preview["event"]["eventName"] == "Ultra Tour of Arran"
    mock_garmin_client.delete_calendar_event.assert_not_called()

    done = _json(await app_with_planning.call_tool(
        "delete_calendar_event", {"event_id": 77, "confirm": True}
    ))
    mock_garmin_client.delete_calendar_event.assert_called_once_with(77)
    assert done["status"] == "success"


@pytest.mark.asyncio
async def test_delete_calendar_event_not_found(app_with_planning, mock_garmin_client):
    mock_garmin_client.get_calendar_event.return_value = {}

    data = _json(await app_with_planning.call_tool(
        "delete_calendar_event", {"event_id": 77, "confirm": True}
    ))

    assert data["status"] == "not_found"
    mock_garmin_client.delete_calendar_event.assert_not_called()


# --- notes ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_calendar_note(app_with_planning, mock_garmin_client):
    mock_garmin_client.create_calendar_note.return_value = {"id": 5, "noteName": "Physio"}

    data = _json(await app_with_planning.call_tool(
        "create_calendar_note", {"date": "2026-11-30", "name": "Physio", "content": "10am"}
    ))

    mock_garmin_client.create_calendar_note.assert_called_once_with("2026-11-30", "Physio", "10am")
    assert data == {"status": "success", "note": {"id": 5, "noteName": "Physio"}}


@pytest.mark.asyncio
async def test_create_calendar_note_error(app_with_planning, mock_garmin_client):
    mock_garmin_client.create_calendar_note.side_effect = Exception("API Error 400 - bad date")

    data = _json(await app_with_planning.call_tool(
        "create_calendar_note", {"date": "2026-11-30", "name": "Physio"}
    ))

    assert data["status"] == "error"
    assert data["upstream_status"] == 400


@pytest.mark.asyncio
async def test_update_calendar_note(app_with_planning, mock_garmin_client):
    data = _json(await app_with_planning.call_tool(
        "update_calendar_note",
        {"note_id": 5, "date": "2026-12-01", "name": "Physio", "content": "moved"},
    ))

    mock_garmin_client.update_calendar_note.assert_called_once_with(5, "2026-12-01", "Physio", "moved")
    assert data["status"] == "success"


@pytest.mark.asyncio
async def test_update_calendar_note_error(app_with_planning, mock_garmin_client):
    mock_garmin_client.update_calendar_note.side_effect = Exception("API Error")

    data = _json(await app_with_planning.call_tool(
        "update_calendar_note", {"note_id": 5, "date": "2026-12-01", "name": "Physio"}
    ))

    assert data["status"] == "error"


@pytest.mark.asyncio
async def test_delete_calendar_note_previews_then_deletes(app_with_planning, mock_garmin_client):
    mock_garmin_client.get_calendar_week.return_value = _week()

    preview = _json(await app_with_planning.call_tool(
        "delete_calendar_note", {"note_id": 5, "date": "2026-11-30"}
    ))
    assert preview["status"] == "needs_confirmation"
    assert preview["note"]["title"] == "Physio"
    mock_garmin_client.delete_calendar_note.assert_not_called()

    done = _json(await app_with_planning.call_tool(
        "delete_calendar_note", {"note_id": 5, "date": "2026-11-30", "confirm": True}
    ))
    mock_garmin_client.delete_calendar_note.assert_called_once_with(5)
    assert done["status"] == "success"


@pytest.mark.asyncio
async def test_delete_calendar_note_preview_warns_when_not_in_that_week(
    app_with_planning, mock_garmin_client
):
    mock_garmin_client.get_calendar_week.return_value = _week()

    preview = _json(await app_with_planning.call_tool(
        "delete_calendar_note", {"note_id": 99, "date": "2026-11-30"}
    ))

    assert preview["status"] == "needs_confirmation"
    assert "No note 99" in preview["warning"]


# --- moving items -----------------------------------------------------------

@pytest.mark.asyncio
async def test_move_calendar_item_sends_the_item(app_with_planning, mock_garmin_client):
    mock_garmin_client.get_calendar_week.return_value = _week()

    data = _json(await app_with_planning.call_tool(
        "move_calendar_item",
        {"item_type": "workout", "item_id": 9, "current_date": "2026-11-29", "new_date": "2026-12-01"},
    ))

    mock_garmin_client.get_calendar_week.assert_called_once_with("2026-11-29")
    mock_garmin_client.move_calendar_item.assert_called_once_with(
        "workout", 9, "2026-12-01", _week()["calendarItems"][1]
    )
    assert data == {
        "status": "success", "item_type": "workout", "item_id": 9,
        "from": "2026-11-29", "to": "2026-12-01", "title": "Push",
    }


@pytest.mark.asyncio
async def test_move_calendar_item_not_found_does_not_move(app_with_planning, mock_garmin_client):
    mock_garmin_client.get_calendar_week.return_value = _week()

    data = _json(await app_with_planning.call_tool(
        "move_calendar_item",
        {"item_type": "note", "item_id": 9, "current_date": "2026-11-29", "new_date": "2026-12-01"},
    ))

    assert data["status"] == "not_found"
    mock_garmin_client.move_calendar_item.assert_not_called()


@pytest.mark.asyncio
async def test_move_calendar_item_error(app_with_planning, mock_garmin_client):
    mock_garmin_client.get_calendar_week.side_effect = Exception("API Error")

    data = _json(await app_with_planning.call_tool(
        "move_calendar_item",
        {"item_type": "workout", "item_id": 9, "current_date": "2026-11-29", "new_date": "2026-12-01"},
    ))

    assert data["status"] == "error"
    assert data["write_committed"] is False


# --- training plans ---------------------------------------------------------

@pytest.mark.asyncio
async def test_schedule_training_plan(app_with_planning, mock_garmin_client):
    mock_garmin_client.schedule_training_plan.return_value = {"trainingPlanId": 3}

    data = _json(await app_with_planning.call_tool(
        "schedule_training_plan", {"plan_id": 3, "start_date": "2026-12-07"}
    ))

    mock_garmin_client.schedule_training_plan.assert_called_once_with(3, "2026-12-07")
    assert data["status"] == "success"


@pytest.mark.asyncio
async def test_schedule_training_plan_error(app_with_planning, mock_garmin_client):
    mock_garmin_client.schedule_training_plan.side_effect = Exception("API Error 400 - no")

    data = _json(await app_with_planning.call_tool(
        "schedule_training_plan", {"plan_id": 3, "start_date": "2026-12-07"}
    ))

    assert data["status"] == "error"


@pytest.mark.asyncio
async def test_delete_training_plan_previews_then_removes(app_with_planning, mock_garmin_client):
    mock_garmin_client.get_training_plan_by_id.return_value = {
        "trainingPlanId": 3, "name": "10K Plan", "trainingStatus": {"statusKey": "Scheduled"},
    }

    preview = _json(await app_with_planning.call_tool("delete_training_plan", {"plan_id": 3}))
    assert preview["status"] == "needs_confirmation"
    assert preview["plan"] == {"trainingPlanId": 3, "name": "10K Plan", "trainingStatus": "Scheduled"}
    mock_garmin_client.delete_training_plan.assert_not_called()

    done = _json(await app_with_planning.call_tool(
        "delete_training_plan", {"plan_id": 3, "confirm": True}
    ))
    mock_garmin_client.delete_training_plan.assert_called_once_with(3)
    assert done["status"] == "success"


@pytest.mark.asyncio
async def test_delete_training_plan_not_found(app_with_planning, mock_garmin_client):
    mock_garmin_client.get_training_plan_by_id.return_value = {}
    mock_garmin_client.get_adaptive_training_plan_by_id.return_value = {}

    data = _json(await app_with_planning.call_tool(
        "delete_training_plan", {"plan_id": 3, "confirm": True}
    ))

    assert data["status"] == "not_found"
    mock_garmin_client.delete_training_plan.assert_not_called()


# --- workout library ----------------------------------------------------------

@pytest.mark.asyncio
async def test_update_workout_previews_before_and_after(app_with_planning, mock_garmin_client):
    mock_garmin_client.get_workout_by_id.return_value = _strength_workout(60.0, 8.0)

    preview = _json(await app_with_planning.call_tool(
        "update_workout", {"workout_id": 111, "workout_data": _strength_workout(62.5, 6.0)}
    ))

    assert preview["status"] == "needs_confirmation"
    before = json.dumps(preview["before"])
    after = json.dumps(preview["after"])
    assert "60.0" in before and "62.5" in after
    mock_garmin_client.update_workout.assert_not_called()


@pytest.mark.asyncio
async def test_update_workout_saves_in_place_when_confirmed(app_with_planning, mock_garmin_client):
    mock_garmin_client.get_workout_by_id.return_value = _strength_workout()
    edited = _strength_workout(62.5)
    del edited["workoutId"]

    data = _json(await app_with_planning.call_tool(
        "update_workout", {"workout_id": 111, "workout_data": edited, "confirm": True}
    ))

    sent_id, sent = mock_garmin_client.update_workout.call_args.args
    assert sent_id == 111
    assert sent["workoutId"] == 111
    assert sent["workoutSegments"][0]["workoutSteps"][0]["weightValue"] == 62.5
    assert data["status"] == "success"


@pytest.mark.asyncio
async def test_update_workout_does_not_change_the_callers_dict(app_with_planning, mock_garmin_client):
    mock_garmin_client.get_workout_by_id.return_value = _strength_workout()
    edited = _strength_workout(62.5)
    original = copy.deepcopy(edited)

    await app_with_planning.call_tool(
        "update_workout", {"workout_id": 222, "workout_data": edited, "confirm": True}
    )

    assert edited == original


@pytest.mark.asyncio
async def test_update_workout_needs_the_complete_workout(app_with_planning, mock_garmin_client):
    text = _text(await app_with_planning.call_tool(
        "update_workout", {"workout_id": 111, "workout_data": {"workoutName": "Push"}}
    ))

    assert "complete workout" in text
    mock_garmin_client.update_workout.assert_not_called()


@pytest.mark.asyncio
async def test_update_workout_rejects_invalid_steps(app_with_planning, mock_garmin_client):
    mock_garmin_client.get_workout_by_id.return_value = _strength_workout()
    bad = _strength_workout()
    bad["workoutSegments"][0]["workoutSteps"][0]["endCondition"] = {
        "conditionTypeId": 4, "conditionTypeKey": "heart.rate",
    }

    data = _json(await app_with_planning.call_tool(
        "update_workout", {"workout_id": 111, "workout_data": bad, "confirm": True}
    ))

    assert data["status"] == "error"
    assert data["write_committed"] is False
    mock_garmin_client.update_workout.assert_not_called()


@pytest.mark.asyncio
async def test_update_workout_not_found(app_with_planning, mock_garmin_client):
    mock_garmin_client.get_workout_by_id.return_value = {}

    data = _json(await app_with_planning.call_tool(
        "update_workout", {"workout_id": 111, "workout_data": _strength_workout(), "confirm": True}
    ))

    assert data["status"] == "not_found"
    mock_garmin_client.update_workout.assert_not_called()


@pytest.mark.asyncio
async def test_copy_workout(app_with_planning, mock_garmin_client):
    mock_garmin_client.copy_workout.return_value = {"workoutId": 112, "workoutName": "Push (heavy)"}

    data = _json(await app_with_planning.call_tool(
        "copy_workout", {"workout_id": 111, "name": "Push (heavy)"}
    ))

    mock_garmin_client.copy_workout.assert_called_once_with(111, "Push (heavy)")
    assert data == {
        "status": "success", "source_workout_id": 111,
        "workout_id": 112, "name": "Push (heavy)",
    }


@pytest.mark.asyncio
async def test_copy_workout_error(app_with_planning, mock_garmin_client):
    mock_garmin_client.copy_workout.side_effect = Exception("API Error 404 - missing")

    data = _json(await app_with_planning.call_tool(
        "copy_workout", {"workout_id": 111, "name": "x"}
    ))

    assert data["status"] == "error"
    assert data["upstream_status"] == 404
