"""
Integration tests for tools built on garminconnect 0.3.22 methods:
food lookup and food log editing, custom meals, Health Status, sleep notes,
tracked lifestyle behaviours, sending scheduled workouts, exercise stats,
workout step details and gear management.
"""
import base64
import json
from unittest.mock import Mock, patch

import pytest
from garminconnect import GarminConnectConnectionError

from garmin_mcp import (
    activity_analysis,
    gear_management,
    health_wellness,
    nutrition,
    performance,
    workouts,
)
from tests.conftest import create_test_app


def _text(result):
    return result[0][0].text


def _json(result):
    return json.loads(_text(result))


MEALS = {"meals": [
    {"mealId": 11, "mealName": "BREAKFAST", "startTime": "07:00:00", "endTime": "09:00:00"},
    {"mealId": 12, "mealName": "LUNCH", "startTime": "12:00:00", "endTime": "14:00:00"},
    {"mealId": 13, "mealName": "DINNER", "startTime": "18:00:00", "endTime": "19:00:00"},
    {"mealId": 14, "mealName": "SNACKS"},
]}


def _food_day(entries):
    return {"mealDetails": [{"loggedFoods": entries}]}


def _entry(log_id, qty=1.0, meal_id=13, time="18:30:00"):
    return {
        "logId": log_id, "servingQty": qty, "mealId": meal_id, "mealTime": time,
        "foodMetaData": {"foodName": "Gousto Chicken Tikka Masala"},
        "nutritionContent": {"servingId": "s1", "calories": 513},
    }


def _connectapi_router(food_days):
    """connectapi mock: meals windows, and food log days from a dict of date -> list of responses."""
    calls = {d: list(v) for d, v in food_days.items()}

    def _route(url, *args, **kwargs):
        if url.startswith("/nutrition-service/meals/"):
            return MEALS
        date = url.rsplit("/", 1)[-1]
        queue = calls.get(date)
        if not queue:
            return _food_day([])
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return Mock(side_effect=_route)


@pytest.fixture
def nutrition_app(mock_garmin_client):
    return create_test_app(nutrition, mock_garmin_client)


@pytest.fixture
def health_app(mock_garmin_client):
    return create_test_app(health_wellness, mock_garmin_client)


# --- Food lookup -------------------------------------------------------------

@pytest.mark.asyncio
async def test_parse_food_description(nutrition_app, mock_garmin_client):
    mock_garmin_client.parse_food_description = Mock(return_value={"foods": [{"foodName": "Egg"}]})
    result = await nutrition_app.call_tool("parse_food_description", {"text": " 2 eggs "})
    assert "Egg" in _text(result)
    mock_garmin_client.parse_food_description.assert_called_once_with("2 eggs")


@pytest.mark.asyncio
async def test_parse_food_description_exception(nutrition_app, mock_garmin_client):
    mock_garmin_client.parse_food_description = Mock(side_effect=Exception("API Error"))
    result = await nutrition_app.call_tool("parse_food_description", {"text": "toast"})
    assert "Error parsing food description" in _text(result)


@pytest.mark.asyncio
async def test_lookup_food_by_barcode_keeps_leading_zeros(nutrition_app, mock_garmin_client):
    mock_garmin_client.lookup_food_by_barcode = Mock(return_value={"foodName": "Kefir"})
    result = await nutrition_app.call_tool("lookup_food_by_barcode", {"barcode": "0 5012345 67890"})
    assert "Kefir" in _text(result)
    mock_garmin_client.lookup_food_by_barcode.assert_called_once_with("0501234567890")


@pytest.mark.asyncio
async def test_lookup_food_by_barcode_rejects_non_barcode(nutrition_app, mock_garmin_client):
    mock_garmin_client.lookup_food_by_barcode = Mock()
    result = await nutrition_app.call_tool("lookup_food_by_barcode", {"barcode": "abc"})
    assert "doesn't look like a barcode" in _text(result)
    mock_garmin_client.lookup_food_by_barcode.assert_not_called()


@pytest.mark.asyncio
async def test_lookup_food_by_barcode_exception(nutrition_app, mock_garmin_client):
    mock_garmin_client.lookup_food_by_barcode = Mock(side_effect=Exception("API Error"))
    result = await nutrition_app.call_tool("lookup_food_by_barcode", {"barcode": "50123456"})
    assert "Error looking up barcode" in _text(result)


JPEG = b"\xff\xd8\xff\xe0" + b"0" * 32


@pytest.mark.asyncio
async def test_recognize_food_image_base64(nutrition_app, mock_garmin_client):
    seen = {}

    def _recognise(path):
        with open(path, "rb") as fh:
            seen["bytes"] = fh.read()
        return {"foods": [{"foodName": "Bagel"}]}

    mock_garmin_client.recognize_food_image = Mock(side_effect=_recognise)
    b64 = base64.b64encode(JPEG).decode()
    result = await nutrition_app.call_tool("recognize_food_image", {"image_base64": b64})
    assert "Bagel" in _text(result)
    assert seen["bytes"] == JPEG


@pytest.mark.asyncio
async def test_recognize_food_image_url(nutrition_app, mock_garmin_client):
    mock_garmin_client.recognize_food_image = Mock(return_value={"foods": [{"foodName": "Pie"}]})
    resp = Mock()
    resp.raise_for_status = Mock()
    resp.iter_content = Mock(return_value=[JPEG])
    with patch("garmin_mcp.nutrition.requests.get", return_value=resp) as get:
        result = await nutrition_app.call_tool("recognize_food_image", {"image_url": "https://x.test/p.jpg"})
    assert "Pie" in _text(result)
    get.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("args, message", [
    ({}, "either image_url or image_base64"),
    ({"image_url": "http://x.test/p.jpg"}, "https"),
    ({"image_base64": base64.b64encode(b"GIF89a....").decode()}, "isn't a JPEG or PNG"),
    ({"image_base64": "***"}, "isn't valid base64"),
])
async def test_recognize_food_image_refuses_bad_input(nutrition_app, mock_garmin_client, args, message):
    mock_garmin_client.recognize_food_image = Mock()
    result = await nutrition_app.call_tool("recognize_food_image", args)
    assert message in _text(result)
    mock_garmin_client.recognize_food_image.assert_not_called()


@pytest.mark.asyncio
async def test_recognize_food_image_exception(nutrition_app, mock_garmin_client):
    mock_garmin_client.recognize_food_image = Mock(side_effect=Exception("API Error"))
    result = await nutrition_app.call_tool(
        "recognize_food_image", {"image_base64": base64.b64encode(JPEG).decode()}
    )
    assert "Error recognising food photo" in _text(result)


# --- Editing logged food --------------------------------------------------------

@pytest.mark.asyncio
async def test_update_food_log_servings(nutrition_app, mock_garmin_client):
    mock_garmin_client.connectapi = _connectapi_router(
        {"2026-12-06": [_food_day([_entry("a" * 32, 1.0)]), _food_day([_entry("a" * 32, 1.5)])]}
    )
    mock_garmin_client.update_food_log = Mock(return_value=None)
    result = await nutrition_app.call_tool(
        "update_food_log", {"meal_date": "2026-12-06", "log_id": "a" * 32, "servings": 1.5}
    )
    data = _json(result)
    assert data["status"] == "updated"
    assert data["before"]["servings"] == 1.0 and data["after"]["servings"] == 1.5
    mock_garmin_client.update_food_log.assert_called_once_with(
        "2026-12-06", "a" * 32, servings=1.5, serving_id=None, meal_id=None, meal_time=None
    )


@pytest.mark.asyncio
async def test_update_food_log_new_time_moves_meal(nutrition_app, mock_garmin_client):
    mock_garmin_client.connectapi = _connectapi_router({"2026-12-06": [_food_day([_entry("b" * 32)])]})
    mock_garmin_client.update_food_log = Mock(return_value=None)
    await nutrition_app.call_tool(
        "update_food_log", {"meal_date": "2026-12-06", "log_id": "b" * 32, "meal_time": "12:30:00"}
    )
    assert mock_garmin_client.update_food_log.call_args.kwargs["meal_id"] == 12


@pytest.mark.asyncio
async def test_update_food_log_not_found_and_no_fields(nutrition_app, mock_garmin_client):
    mock_garmin_client.connectapi = _connectapi_router({})
    mock_garmin_client.update_food_log = Mock()
    result = await nutrition_app.call_tool(
        "update_food_log", {"meal_date": "2026-12-06", "log_id": "c" * 32, "servings": 2}
    )
    assert _json(result)["status"] == "not_found"
    result = await nutrition_app.call_tool("update_food_log", {"meal_date": "2026-12-06", "log_id": "c" * 32})
    assert "at least one" in _text(result)
    mock_garmin_client.update_food_log.assert_not_called()


@pytest.mark.asyncio
async def test_update_food_log_exception(nutrition_app, mock_garmin_client):
    mock_garmin_client.connectapi = _connectapi_router({"2026-12-06": [_food_day([_entry("d" * 32)])]})
    mock_garmin_client.update_food_log = Mock(side_effect=GarminConnectConnectionError("API Error"))
    result = await nutrition_app.call_tool(
        "update_food_log", {"meal_date": "2026-12-06", "log_id": "d" * 32, "servings": 2}
    )
    assert _json(result)["status"] == "error"


@pytest.mark.asyncio
async def test_move_food_logs(nutrition_app, mock_garmin_client):
    mock_garmin_client.connectapi = _connectapi_router({"2026-12-05": [_food_day([_entry("e" * 32)])]})
    mock_garmin_client.move_food_logs = Mock(return_value=None)
    result = await nutrition_app.call_tool("move_food_logs", {
        "from_date": "2026-12-05", "to_date": "2026-12-06", "log_ids": ["e" * 32], "meal_time": "18:30:00",
    })
    assert _json(result)["status"] == "moved"
    mock_garmin_client.move_food_logs.assert_called_once_with(
        "2026-12-05", "2026-12-06", ["e" * 32], target_meal_id=13, target_meal_time="18:30:00"
    )


@pytest.mark.asyncio
async def test_move_food_logs_refuses_missing_and_same_day(nutrition_app, mock_garmin_client):
    mock_garmin_client.connectapi = _connectapi_router({"2026-12-05": [_food_day([_entry("e" * 32)])]})
    mock_garmin_client.move_food_logs = Mock()
    result = await nutrition_app.call_tool("move_food_logs", {
        "from_date": "2026-12-05", "to_date": "2026-12-06", "log_ids": ["f" * 32],
    })
    assert _json(result)["missing_log_ids"] == ["f" * 32]
    result = await nutrition_app.call_tool("move_food_logs", {
        "from_date": "2026-12-05", "to_date": "2026-12-05", "log_ids": ["e" * 32],
    })
    assert "give meal_time" in _text(result)
    mock_garmin_client.move_food_logs.assert_not_called()


@pytest.mark.asyncio
async def test_move_food_logs_exception(nutrition_app, mock_garmin_client):
    mock_garmin_client.connectapi = _connectapi_router({"2026-12-05": [_food_day([_entry("e" * 32)])]})
    mock_garmin_client.move_food_logs = Mock(side_effect=GarminConnectConnectionError("API Error"))
    result = await nutrition_app.call_tool("move_food_logs", {
        "from_date": "2026-12-05", "to_date": "2026-12-06", "log_ids": ["e" * 32],
    })
    assert _json(result)["status"] == "error"


@pytest.mark.asyncio
async def test_copy_food_logs(nutrition_app, mock_garmin_client):
    mock_garmin_client.connectapi = _connectapi_router({"2026-12-05": [_food_day([_entry("g" * 32, meal_id=11)])]})
    mock_garmin_client.copy_food_logs = Mock(return_value=None)
    result = await nutrition_app.call_tool("copy_food_logs", {
        "from_date": "2026-12-05", "to_dates": ["2026-12-06", "2026-12-07"], "log_ids": ["g" * 32],
    })
    assert _json(result)["status"] == "copied"
    mock_garmin_client.copy_food_logs.assert_called_once_with(
        "2026-12-05", ["2026-12-06", "2026-12-07"], ["g" * 32], target_meal_id=None, target_meal_time=None
    )


@pytest.mark.asyncio
async def test_copy_food_logs_exception(nutrition_app, mock_garmin_client):
    mock_garmin_client.connectapi = _connectapi_router({"2026-12-05": [_food_day([_entry("g" * 32)])]})
    mock_garmin_client.copy_food_logs = Mock(side_effect=GarminConnectConnectionError("API Error"))
    result = await nutrition_app.call_tool("copy_food_logs", {
        "from_date": "2026-12-05", "to_dates": ["2026-12-06"], "log_ids": ["g" * 32],
    })
    assert _json(result)["status"] == "error"


# --- Custom meals ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_get_custom_meals(nutrition_app, mock_garmin_client):
    mock_garmin_client.get_custom_meals = Mock(return_value={"customMeals": [{"customMealId": 5, "name": "Usual breakfast"}]})
    result = await nutrition_app.call_tool("get_custom_meals", {"query": "breakfast"})
    assert "Usual breakfast" in _text(result)
    mock_garmin_client.get_custom_meals.assert_called_once_with(query="breakfast", start=0, limit=20)


@pytest.mark.asyncio
async def test_get_custom_meals_pages_20_at_a_time(nutrition_app, mock_garmin_client):
    first = {"customMeals": [{"customMealId": i} for i in range(20)], "hasMore": True}
    second = {"customMeals": [{"customMealId": 20}], "hasMore": False}
    mock_garmin_client.get_custom_meals = Mock(side_effect=[first, second])
    data = _json(await nutrition_app.call_tool("get_custom_meals", {}))
    assert len(data["customMeals"]) == 21
    assert mock_garmin_client.get_custom_meals.call_args_list[1].kwargs == {"query": None, "start": 20, "limit": 20}


@pytest.mark.asyncio
async def test_get_custom_meals_exception(nutrition_app, mock_garmin_client):
    mock_garmin_client.get_custom_meals = Mock(side_effect=Exception("API Error"))
    result = await nutrition_app.call_tool("get_custom_meals", {})
    assert "Error retrieving custom meals" in _text(result)


@pytest.mark.asyncio
async def test_create_custom_meal(nutrition_app, mock_garmin_client):
    mock_garmin_client.create_custom_meal = Mock(return_value={"customMealId": 7})
    foods = [{"food_id": "f1", "serving_id": "s1", "servings": 1}, {"food_id": "123", "serving_id": "9", "servings": 0.5, "source": "fatsecret"}]
    result = await nutrition_app.call_tool("create_custom_meal", {"name": "Usual breakfast", "foods": foods})
    assert _json(result)["status"] == "created"
    sent = mock_garmin_client.create_custom_meal.call_args.args[1]
    assert sent[0]["source"] == "GARMIN" and sent[1]["source"] == "FATSECRET"


@pytest.mark.asyncio
async def test_create_custom_meal_refuses_bad_food(nutrition_app, mock_garmin_client):
    mock_garmin_client.create_custom_meal = Mock()
    result = await nutrition_app.call_tool("create_custom_meal", {"name": "x", "foods": [{"food_id": "f1"}]})
    assert "needs food_id and serving_id" in _text(result)
    mock_garmin_client.create_custom_meal.assert_not_called()


@pytest.mark.asyncio
async def test_create_custom_meal_exception(nutrition_app, mock_garmin_client):
    mock_garmin_client.create_custom_meal = Mock(side_effect=GarminConnectConnectionError("API Error"))
    result = await nutrition_app.call_tool(
        "create_custom_meal", {"name": "x", "foods": [{"food_id": "f1", "serving_id": "s1"}]}
    )
    assert _json(result)["status"] == "error"


@pytest.mark.asyncio
async def test_log_custom_meal_picks_meal_from_time(nutrition_app, mock_garmin_client):
    mock_garmin_client.connectapi = _connectapi_router({})
    mock_garmin_client.log_custom_meal = Mock(return_value={"ok": True})
    result = await nutrition_app.call_tool(
        "log_custom_meal", {"meal_date": "2026-12-07", "meal_time": "08:15:00", "custom_meal_id": "7"}
    )
    assert _json(result)["status"] == "logged"
    mock_garmin_client.log_custom_meal.assert_called_once_with("2026-12-07", 11, "7", meal_time="08:15:00")


@pytest.mark.asyncio
async def test_log_custom_meal_exception(nutrition_app, mock_garmin_client):
    mock_garmin_client.connectapi = _connectapi_router({})
    mock_garmin_client.log_custom_meal = Mock(side_effect=GarminConnectConnectionError("API Error"))
    result = await nutrition_app.call_tool(
        "log_custom_meal", {"meal_date": "2026-12-07", "meal_time": "08:15:00", "custom_meal_id": "7"}
    )
    assert _json(result)["status"] == "error"


@pytest.mark.asyncio
async def test_delete_custom_meal_preview_then_confirm(nutrition_app, mock_garmin_client):
    mock_garmin_client.get_custom_meal = Mock(return_value={"customMealId": 7, "name": "Usual breakfast"})
    mock_garmin_client.delete_custom_meal = Mock(return_value=None)
    result = await nutrition_app.call_tool("delete_custom_meal", {"custom_meal_id": "7"})
    assert _json(result)["status"] == "needs_confirmation"
    mock_garmin_client.delete_custom_meal.assert_not_called()
    result = await nutrition_app.call_tool("delete_custom_meal", {"custom_meal_id": "7", "confirm": True})
    assert _json(result)["status"] == "deleted"
    mock_garmin_client.delete_custom_meal.assert_called_once_with("7")


@pytest.mark.asyncio
async def test_delete_custom_meal_exception(nutrition_app, mock_garmin_client):
    mock_garmin_client.delete_custom_meal = Mock(side_effect=GarminConnectConnectionError("API Error"))
    result = await nutrition_app.call_tool("delete_custom_meal", {"custom_meal_id": "7", "confirm": True})
    assert _json(result)["status"] == "error"


# --- Health Status and sleep notes ------------------------------------------------

@pytest.mark.asyncio
async def test_get_health_status(health_app, mock_garmin_client):
    mock_garmin_client.get_health_status = Mock(return_value={"metrics": [{"type": "HRV", "value": 47}]})
    result = await health_app.call_tool("get_health_status", {"date": "2026-12-09"})
    assert "HRV" in _text(result)


@pytest.mark.asyncio
async def test_get_health_status_exception(health_app, mock_garmin_client):
    mock_garmin_client.get_health_status = Mock(side_effect=Exception("API Error"))
    result = await health_app.call_tool("get_health_status", {"date": "2026-12-09"})
    assert "Error retrieving Health Status" in _text(result)


@pytest.mark.asyncio
async def test_get_health_status_range(health_app, mock_garmin_client):
    mock_garmin_client.get_health_status_range = Mock(return_value=[{"calendarDate": "2026-12-08"}])
    result = await health_app.call_tool(
        "get_health_status_range", {"start_date": "2026-12-01", "end_date": "2026-12-08"}
    )
    assert "2026-12-08" in _text(result)
    result = await health_app.call_tool(
        "get_health_status_range", {"start_date": "2026-12-08", "end_date": "2026-12-01"}
    )
    assert "on or after" in _text(result)


@pytest.mark.asyncio
async def test_get_health_status_range_exception(health_app, mock_garmin_client):
    mock_garmin_client.get_health_status_range = Mock(side_effect=Exception("API Error"))
    result = await health_app.call_tool(
        "get_health_status_range", {"start_date": "2026-12-01", "end_date": "2026-12-08"}
    )
    assert "Error retrieving Health Status range" in _text(result)


def _sleep(note):
    return {"dailySleepDTO": {"userNote": note}}


@pytest.mark.asyncio
async def test_set_sleep_note(health_app, mock_garmin_client):
    mock_garmin_client.get_sleep_data = Mock(side_effect=[_sleep(None), _sleep("Christmas party")])
    mock_garmin_client.set_sleep_note = Mock(return_value=None)
    result = await health_app.call_tool("set_sleep_note", {"date": "2026-12-04", "note": "Christmas party"})
    data = _json(result)
    assert data["status"] == "set" and data["previous"] is None
    mock_garmin_client.set_sleep_note.assert_called_once_with("2026-12-04", "Christmas party")


@pytest.mark.asyncio
async def test_set_sleep_note_exception(health_app, mock_garmin_client):
    mock_garmin_client.get_sleep_data = Mock(return_value=_sleep(None))
    mock_garmin_client.set_sleep_note = Mock(side_effect=GarminConnectConnectionError("API Error"))
    result = await health_app.call_tool("set_sleep_note", {"date": "2026-12-04", "note": "x"})
    assert _json(result)["status"] == "error"


@pytest.mark.asyncio
async def test_delete_sleep_note(health_app, mock_garmin_client):
    mock_garmin_client.get_sleep_data = Mock(side_effect=[_sleep("old"), _sleep(None)])
    mock_garmin_client.delete_sleep_note = Mock(return_value=None)
    result = await health_app.call_tool("delete_sleep_note", {"date": "2026-12-04"})
    assert _json(result) == {"status": "deleted", "date": "2026-12-04", "previous": "old"}


@pytest.mark.asyncio
async def test_delete_sleep_note_nothing_and_exception(health_app, mock_garmin_client):
    mock_garmin_client.get_sleep_data = Mock(return_value=_sleep(None))
    mock_garmin_client.delete_sleep_note = Mock()
    result = await health_app.call_tool("delete_sleep_note", {"date": "2026-12-04"})
    assert _json(result)["status"] == "nothing_to_delete"
    mock_garmin_client.delete_sleep_note.assert_not_called()
    mock_garmin_client.get_sleep_data = Mock(return_value=_sleep("old"))
    mock_garmin_client.delete_sleep_note = Mock(side_effect=GarminConnectConnectionError("API Error"))
    result = await health_app.call_tool("delete_sleep_note", {"date": "2026-12-04"})
    assert _json(result)["status"] == "error"


# --- Tracked lifestyle behaviours -------------------------------------------------

BEHAVIORS = [
    {"behaviourId": 1, "name": "Alcohol", "tracked": True},
    {"behaviourId": 43, "name": "Moderate Exercise", "tracked": True},
    {"behaviourId": 2, "name": "Morning Caffeine", "tracked": False},
    {"behaviourId": 6, "name": "Late Meals", "tracked": False},
]


@pytest.mark.asyncio
async def test_track_lifestyle_behaviors_merges(health_app, mock_garmin_client):
    after = [dict(b, tracked=b["behaviourId"] in (1, 2, 6)) for b in BEHAVIORS]
    mock_garmin_client.get_lifestyle_behaviors = Mock(side_effect=[BEHAVIORS, after])
    mock_garmin_client.set_tracked_lifestyle_behaviors = Mock(return_value={})
    result = await health_app.call_tool("track_lifestyle_behaviors", {
        "add": ["morning caffeine", "Late Meals"], "remove": ["Moderate Exercise"], "date": "2026-12-09",
    })
    data = _json(result)
    assert data["status"] == "updated"
    assert data["added"] == ["Morning Caffeine", "Late Meals"]
    assert data["removed"] == ["Moderate Exercise"]
    mock_garmin_client.set_tracked_lifestyle_behaviors.assert_called_once_with([1, 2, 6], "2026-12-09")


@pytest.mark.asyncio
async def test_track_lifestyle_behaviors_guards(health_app, mock_garmin_client):
    mock_garmin_client.set_tracked_lifestyle_behaviors = Mock()
    mock_garmin_client.get_lifestyle_behaviors = Mock(return_value=BEHAVIORS)
    result = await health_app.call_tool("track_lifestyle_behaviors", {"add": ["Alcohol"], "date": "2026-12-09"})
    assert _json(result)["status"] == "unchanged"
    result = await health_app.call_tool(
        "track_lifestyle_behaviors", {"remove": ["Alcohol", "Moderate Exercise"], "date": "2026-12-09"}
    )
    assert "keep at least one" in _text(result)
    mock_garmin_client.get_lifestyle_behaviors = Mock(return_value=[{"behaviourId": 1, "name": "Alcohol"}])
    result = await health_app.call_tool("track_lifestyle_behaviors", {"add": ["Alcohol"], "date": "2026-12-09"})
    assert "Couldn't read the current tracked list" in _text(result)
    mock_garmin_client.set_tracked_lifestyle_behaviors.assert_not_called()


@pytest.mark.asyncio
async def test_track_lifestyle_behaviors_exception(health_app, mock_garmin_client):
    mock_garmin_client.get_lifestyle_behaviors = Mock(return_value=BEHAVIORS)
    mock_garmin_client.set_tracked_lifestyle_behaviors = Mock(side_effect=GarminConnectConnectionError("API Error"))
    result = await health_app.call_tool("track_lifestyle_behaviors", {"add": ["Late Meals"], "date": "2026-12-09"})
    assert _json(result)["status"] == "error"


# --- Workouts, exercise stats, step details --------------------------------------

@pytest.mark.asyncio
async def test_send_scheduled_workouts_to_devices(mock_garmin_client):
    app = create_test_app(workouts, mock_garmin_client)
    mock_garmin_client.send_scheduled_workouts_to_devices = Mock(return_value=None)
    result = await app.call_tool("send_scheduled_workouts_to_devices", {})
    assert _json(result)["status"] == "sent"
    mock_garmin_client.send_scheduled_workouts_to_devices.side_effect = GarminConnectConnectionError("API Error")
    result = await app.call_tool("send_scheduled_workouts_to_devices", {})
    assert _json(result)["status"] == "error"


@pytest.mark.asyncio
async def test_get_exercise_stats(mock_garmin_client):
    app = create_test_app(performance, mock_garmin_client)
    mock_garmin_client.get_exercise_stats = Mock(return_value=[{"calendarDate": "2026-12-08", "exerciseSummaries": [{"category": "BENCH_PRESS"}]}])
    result = await app.call_tool("get_exercise_stats", {"start_date": "2026-12-01", "end_date": "2026-12-08"})
    assert "BENCH_PRESS" in _text(result)
    mock_garmin_client.get_exercise_stats.assert_called_once_with(
        "2026-12-01", "2026-12-08", aggregation="daily", activity_type="strength_training"
    )
    mock_garmin_client.get_exercise_stats.side_effect = Exception("API Error")
    result = await app.call_tool("get_exercise_stats", {"start_date": "2026-12-01", "end_date": "2026-12-08"})
    assert "Error retrieving exercise stats" in _text(result)


@pytest.mark.asyncio
async def test_get_activity_step_details(mock_garmin_client):
    app = create_test_app(activity_analysis, mock_garmin_client)
    mock_garmin_client.get_activity_step_details = Mock(return_value={"steps": [{"stepIndex": 1}]})
    result = await app.call_tool("get_activity_step_details", {"activity_id": 25310039700})
    assert "stepIndex" in _text(result)
    mock_garmin_client.get_activity_step_details.return_value = {"activityId": 0, "detailsAvailable": False}
    result = await app.call_tool("get_activity_step_details", {"activity_id": 25301782427})
    assert "No workout step details" in _text(result)
    mock_garmin_client.get_activity_step_details.side_effect = Exception("API Error")
    result = await app.call_tool("get_activity_step_details", {"activity_id": 25310039700})
    assert "Error retrieving workout step details" in _text(result)


# --- Gear -------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_gear(mock_garmin_client):
    app = create_test_app(gear_management, mock_garmin_client)
    mock_garmin_client.create_gear = Mock(return_value={"uuid": "abc"})
    result = await app.call_tool("create_gear", {
        "brand": "Nike", "model": "Pegasus 41", "name": "Pegs", "first_use_date": "2026-12-09",
        "max_distance_km": 800, "default_for": ["Running"],
    })
    assert _json(result)["status"] == "created"
    mock_garmin_client.create_gear.assert_called_once_with(
        "SHOES", "Nike", "Pegasus 41", "Pegs", "2026-12-09", usage_type="DISTANCE",
        max_usage_distance_km=800, notes="", activity_type_keys=["running"],
    )
    mock_garmin_client.create_gear.side_effect = GarminConnectConnectionError("API Error")
    result = await app.call_tool("create_gear", {
        "brand": "Nike", "model": "Pegasus 41", "name": "Pegs", "first_use_date": "2026-12-09",
    })
    assert _json(result)["status"] == "error"


@pytest.mark.asyncio
async def test_update_gear_dashes_uuid(mock_garmin_client):
    app = create_test_app(gear_management, mock_garmin_client)
    mock_garmin_client.update_gear = Mock(return_value={"notes": "Race shoes"})
    result = await app.call_tool("update_gear", {"gear_uuid": "0" * 8 + "1" * 24, "notes": "Race shoes"})
    assert _json(result)["status"] == "updated"
    mock_garmin_client.update_gear.assert_called_once_with(
        "00000000-1111-1111-1111-111111111111", notes="Race shoes"
    )
    result = await app.call_tool("update_gear", {"gear_uuid": "x"})
    assert "at least one field" in _text(result)
    mock_garmin_client.update_gear.side_effect = GarminConnectConnectionError("API Error")
    result = await app.call_tool("update_gear", {"gear_uuid": "x", "name": "y"})
    assert _json(result)["status"] == "error"


@pytest.mark.asyncio
async def test_set_gear_status(mock_garmin_client):
    app = create_test_app(gear_management, mock_garmin_client)
    mock_garmin_client.set_gear_status = Mock(return_value=None)
    result = await app.call_tool("set_gear_status", {"gear_uuid": "a" * 32, "status": "retired"})
    assert _json(result)["gear_status"] == "RETIRED"
    result = await app.call_tool("set_gear_status", {"gear_uuid": "a" * 32, "status": "gone"})
    assert "must be 'retired' or 'active'" in _text(result)
    mock_garmin_client.set_gear_status.side_effect = GarminConnectConnectionError("API Error")
    result = await app.call_tool("set_gear_status", {"gear_uuid": "a" * 32, "status": "active"})
    assert _json(result)["status"] == "error"
