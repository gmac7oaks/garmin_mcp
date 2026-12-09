"""
Nutrition/food logging functions for Garmin Connect MCP Server
"""
import datetime
import json
import math
import re
from copy import deepcopy
from typing import Optional

import requests
from garminconnect import GarminConnectConnectionError

from garmin_mcp.write_errors import WriteTracker

# The garmin_client will be set by the main file
garmin_client = None


def _num_to_str(value: float) -> str:
    """Format a number as string, dropping .0 for whole numbers.

    Garmin's API expects integer strings like "160" not "160.0".
    """
    return str(int(value)) if value == int(value) else str(value)


def resolve_weight_goal_target_date(stored_target, date, target_date=None):
    """Decide which ``targetDate`` a nutrition-settings update should carry.

    ``/nutrition-service/settings/{date}`` is a full-object PUT, and the object
    it returns includes ``targetDate`` -- the *weight goal's* target, not a
    nutrition field. Garmin validates it on write and rejects the entire
    request unless it is after the day being written::

        API Error 400 - Goal targetDate must be after the asOfDate provided.

    So once a user's weight-goal target date has passed, every nutrition
    update fails for every current or future date, with an error that names
    neither the field nor the weight goal.

    The stored value is deliberately never dropped or silently rewritten: it
    belongs to the user's weight goal, and changing it as a side effect of a
    calorie update would alter something they did not ask to change.

    Returns ``(target_date_to_set, error)``. At most one is not ``None``; both
    ``None`` means the stored value is valid and must be left untouched.
    """
    if target_date is not None:
        try:
            datetime.date.fromisoformat(target_date)
        except (ValueError, TypeError):
            return None, f"Invalid target_date {target_date!r}. Use YYYY-MM-DD."
        if target_date <= date:
            return None, (
                f"target_date ({target_date}) must be after date ({date}); Garmin "
                f"requires the weight goal's target to be later than the day being written."
            )
        return target_date, None

    if stored_target and str(stored_target) <= date:
        return None, (
            f"Cannot update nutrition settings for {date}: the weight goal's targetDate "
            f"({stored_target}) is not after {date}, and Garmin rejects the whole settings "
            f"update in that case.\n"
            f"Either set a new target date on the weight goal in Garmin Connect (or end the "
            f"goal) and retry, or pass target_date=YYYY-MM-DD (after {date}) to move the "
            f"weight goal's target date as part of this update."
        )

    return None, None


def _extract_http_status(exc: Exception) -> Optional[int]:
    """Return an HTTP status code from structured exception fields when available.

    The installed garminconnect client sometimes raises bare
    GarminConnectConnectionError instances with only a status-bearing message,
    so fall back to parsing the numeric code from that stable library format.
    """
    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]

    while pending:
        current = pending.pop(0)
        if current is None:
            continue

        current_id = id(current)
        if current_id in seen:
            continue
        seen.add(current_id)

        response = getattr(current, "response", None)
        if response is not None:
            status = getattr(response, "status_code", None)
            if isinstance(status, int):
                return status

        error = getattr(current, "error", None)
        error_response = getattr(error, "response", None)
        if error_response is not None:
            status = getattr(error_response, "status_code", None)
            if isinstance(status, int):
                return status

        pending.append(getattr(current, "__cause__", None))
        pending.append(getattr(current, "__context__", None))

    message = str(exc)
    match = re.search(r"\b(?:API Error|HTTP)\s+(\d{3})\b", message)
    if match:
        return int(match.group(1))
    return None


def _has_http_status(exc: Exception, status_code: int) -> bool:
    return _extract_http_status(exc) == status_code


def _iter_exception_texts(exc: Exception) -> list[str]:
    """Collect human-readable exception/response text for predicate matching."""
    texts: list[str] = []
    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]

    while pending:
        current = pending.pop(0)
        if current is None:
            continue

        current_id = id(current)
        if current_id in seen:
            continue
        seen.add(current_id)

        message = str(current)
        if message:
            texts.append(message)

        response = getattr(current, "response", None)
        response_text = getattr(response, "text", None)
        if isinstance(response_text, str) and response_text:
            texts.append(response_text)

        error = getattr(current, "error", None)
        error_response = getattr(error, "response", None)
        error_text = getattr(error_response, "text", None)
        if isinstance(error_text, str) and error_text:
            texts.append(error_text)

        pending.append(getattr(current, "__cause__", None))
        pending.append(getattr(current, "__context__", None))

    return texts


def _is_custom_food_unsupported_403(exc: Exception) -> bool:
    """Return True only for the known Garmin 403 unsupported-feature response."""
    if not _has_http_status(exc, 403):
        return False

    patterns = (
        "custom food unsupported",
        "custom foods unsupported",
        "custom food not supported",
        "custom foods not supported",
    )
    return any(
        any(pattern in text.lower() for pattern in patterns)
        for text in _iter_exception_texts(exc)
    )


_CUSTOM_FOOD_PAGE_SIZE = 20
_CUSTOM_FOOD_MAX_SCAN = 500


def _find_custom_food(food_id: str, food_name: str) -> Optional[dict]:
    """Return the stored custom food with ``food_id``, or None if not found.

    Garmin has no read-by-ID for custom foods, so search by ``food_name``
    first (the usual case) and fall back to paging through the unfiltered
    list: after a rename, the new name does not match the stored record.
    """
    for search in (food_name, ""):
        for start in range(0, _CUSTOM_FOOD_MAX_SCAN, _CUSTOM_FOOD_PAGE_SIZE):
            data = garmin_client.connectapi(
                "/nutrition-service/customFood",
                params={
                    "searchExpression": search,
                    "start": start,
                    "limit": _CUSTOM_FOOD_PAGE_SIZE,
                    "includeContent": "true",
                },
            )
            foods = (data.get("customFoods") or []) if isinstance(data, dict) else []
            for food in foods:
                meta = (food.get("foodMetaData") or {}) if isinstance(food, dict) else {}
                if str(meta.get("foodId", "")) == food_id:
                    return food
            if len(foods) < _CUSTOM_FOOD_PAGE_SIZE:
                break
    return None


def _find_custom_food_by_name(food_name: str) -> Optional[dict]:
    """Find an exact name across substring-search pages before creating a food.

    If the bounded scan is exhausted, refuse to guess that the food is absent:
    creating in that case could duplicate a record on a later page.
    """
    for start in range(0, _CUSTOM_FOOD_MAX_SCAN, _CUSTOM_FOOD_PAGE_SIZE):
        data = garmin_client.connectapi(
            "/nutrition-service/customFood",
            params={
                "searchExpression": food_name,
                "start": start,
                "limit": _CUSTOM_FOOD_PAGE_SIZE,
                "includeContent": "true",
            },
        )
        foods = (data.get("customFoods") or []) if isinstance(data, dict) else []
        for food in foods:
            if not isinstance(food, dict):
                continue
            meta = food.get("foodMetaData") or food
            if (meta.get("foodName") or "").lower() == food_name.lower():
                return food
        if len(foods) < _CUSTOM_FOOD_PAGE_SIZE:
            return None
    raise ValueError("Custom food search limit reached; cannot safely determine whether the food exists.")


def _custom_food_ids(food):
    """Read the food and first-serving IDs from a search or create response."""
    if not food:
        return None, None
    meta = food.get("foodMetaData") or food
    contents = food.get("nutritionContents") or []
    serving = (contents[0] or {}) if contents else {}
    food_id = meta.get("foodId") or food.get("foodId")
    serving_id = serving.get("servingId")
    return (
        str(food_id) if food_id is not None else None,
        str(serving_id) if serving_id is not None else None,
    )


def _validate_meal_datetime(meal_date: str, meal_time: str) -> None:
    """Validate the local clock fields before matching string meal windows."""
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", meal_date):
        raise ValueError("meal_date must be a valid date in YYYY-MM-DD format")
    try:
        datetime.date.fromisoformat(meal_date)
    except ValueError:
        raise ValueError("meal_date must be a valid date in YYYY-MM-DD format") from None
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}:[0-9]{2}", meal_time):
        raise ValueError("meal_time must be a valid time in HH:MM:SS format")
    try:
        datetime.time.fromisoformat(meal_time)
    except ValueError:
        raise ValueError("meal_time must be a valid time in HH:MM:SS format") from None


def _find_food_log_entry(data, log_id):
    """Find a logId in the daily log's nested JSON without assuming a meal layout."""
    if isinstance(data, dict):
        if data.get("logId") is not None and str(data["logId"]) == log_id:
            return data
        values = data.values()
    elif isinstance(data, list):
        values = data
    else:
        return None
    for value in values:
        entry = _find_food_log_entry(value, log_id)
        if entry is not None:
            return entry
    return None


def _meal_id_for_time(meal_date: str, meal_time: str):
    """The mealId whose time window contains meal_time on meal_date (Snacks if none)."""
    meals_data = garmin_client.connectapi(f"/nutrition-service/meals/{meal_date}")
    meals = (meals_data or {}).get("meals", [])
    for m in meals:
        start = m.get("startTime")
        end = m.get("endTime")
        if start and end and start <= meal_time <= end:
            return m["mealId"]
    snacks = next((m for m in meals if m.get("mealName") == "SNACKS"), None)
    if snacks is None:
        raise ValueError(f"No nutrition meal windows found for {meal_date}")
    return snacks["mealId"]


def _food_log_entry_summary(entry):
    """The parts of a logged food worth showing: name, amount, meal and time."""
    if not entry:
        return None
    meta = entry.get("foodMetaData") or {}
    serving = entry.get("nutritionContent") or {}
    return {
        "food": meta.get("foodName"),
        "servings": entry.get("servingQty"),
        "serving_id": serving.get("servingId"),
        "meal_id": entry.get("mealId"),
        "meal_time": entry.get("mealTime"),
        "calories_per_serving": serving.get("calories"),
    }


def configure(client):
    """Configure the module with the Garmin client instance"""
    global garmin_client
    garmin_client = client


def _micronutrient_items(settings) -> list:
    """The micronutrient entries in a nutrition settings object ([] if none)."""
    micro = settings.get("micronutrientsSettings") if isinstance(settings, dict) else None
    items = micro.get("micronutrients") if isinstance(micro, dict) else None
    return items if isinstance(items, list) else []


def _tracked_micronutrients(settings) -> tuple:
    """Tracking switch plus each enabled micronutrient's goal, for before/after checks."""
    micro = settings.get("micronutrientsSettings") if isinstance(settings, dict) else None
    tracking = micro.get("isTrackingEnabled") if isinstance(micro, dict) else None
    enabled = {
        item.get("key"): item.get("goalValue")
        for item in _micronutrient_items(settings)
        if isinstance(item, dict) and item.get("enabled")
    }
    return tracking, enabled


def _strip_goalless_micronutrients(settings) -> Optional[str]:
    """Make a settings object's micronutrients acceptable to Garmin's PUT.

    Garmin's GET leaves goalValue out for micronutrients that have no goal
    (ones that aren't switched on), but its PUT rejects any micronutrient
    without a goalValue. Those entries are removed from ``settings`` in place.

    Returns an error message, and changes nothing, if a micronutrient that is
    switched on has no goal: that one cannot be left out without turning its
    tracking off.
    """
    items = _micronutrient_items(settings)
    no_goal = [i for i in items if isinstance(i, dict) and i.get("goalValue") is None]
    enabled_no_goal = [str(i.get("name") or i.get("key")) for i in no_goal if i.get("enabled")]
    if enabled_no_goal:
        return (
            "Could not update: Garmin has micronutrient tracking on for "
            f"{', '.join(enabled_no_goal)} without a goal, and rejects settings "
            "like that. Set a goal for it in the Garmin Connect app, then try again."
        )
    if no_goal:
        settings["micronutrientsSettings"]["micronutrients"] = [
            i for i in items if not any(i is n for n in no_goal)
        ]
    return None


def _micronutrient_change_warning(before: tuple, stored) -> Optional[str]:
    """A warning if the tracked micronutrients differ from ``before`` after a write."""
    after = _tracked_micronutrients(stored)
    if after == before:
        return None
    tracking, enabled = after
    was_tracking, was_enabled = before
    return (
        "Micronutrient settings changed after the update: tracking "
        f"{was_tracking} -> {tracking}, goals {was_enabled} -> {enabled}. "
        "Check them in the Garmin Connect app."
    )


# The weight goal lives in the same settings object as the calorie and macro
# goals. Weights and the weekly rate are stored in grams.
_WEIGHT_GOAL_TYPES = ("GAIN", "LOSS")
_MIN_WEIGHT_KG = 20
_MAX_WEIGHT_KG = 400
_MAX_WEEKLY_RATE_KG = 2


def _kg_to_grams(kg: float) -> int:
    return int(round(kg * 1000))


def _grams_to_kg(grams) -> Optional[float]:
    try:
        return round(float(grams) / 1000, 2)
    except (TypeError, ValueError):
        return None


def _kg_text(kg) -> str:
    """A weight in kg for a message: "90", "82.5", or "unknown"."""
    return _num_to_str(kg) if isinstance(kg, (int, float)) and not isinstance(kg, bool) else "unknown"


def _positive_number(value) -> Optional[float]:
    """``value`` as a float if it is a number above zero, otherwise None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value > 0 else None


def _weight_goal_days(starting_grams, target_grams, rate_grams_per_week) -> Optional[int]:
    """Days a weight goal takes at a weekly rate, or None if it cannot be worked out."""
    start = _positive_number(starting_grams)
    target = _positive_number(target_grams)
    rate = _positive_number(rate_grams_per_week)
    if start is None or target is None or rate is None:
        return None
    return math.ceil(abs(target - start) / rate * 7)


def project_weight_goal_target_date(
    stored, date, starting_grams, target_grams, rate_grams_per_week, restart=False
) -> Optional[str]:
    """The date a changed weight goal should finish on, or None if unknown.

    Garmin stores the weight goal's ``targetDate`` alongside the starting
    weight, target weight and weekly rate, and the date follows from the other
    three: start day + (distance to the target / weekly rate). A goal of 82 kg
    to 90 kg at 250 g a week set on 2026-11-14 is stored with a target date of
    2027-06-26, 32 weeks later. Changing the target or the rate without moving
    the date would leave the plan contradicting itself.

    The plan's start day is not stored, so it is worked back from the stored
    values (stored target date minus the stored plan's length). ``restart``
    counts from ``date`` instead, for a plan that begins again from a new
    starting weight; so does a stored plan whose start day cannot be worked
    out.
    """
    new_days = _weight_goal_days(starting_grams, target_grams, rate_grams_per_week)
    if new_days is None:
        return None
    day = datetime.date.fromisoformat(date)
    anchor = day
    if not restart and isinstance(stored, dict):
        stored_days = _weight_goal_days(
            stored.get("startingWeight"),
            stored.get("targetWeightGoal"),
            stored.get("weightChangeRate"),
        )
        try:
            stored_target = datetime.date.fromisoformat(str(stored.get("targetDate")))
        except ValueError:
            stored_target = None
        if stored_days is not None and stored_target is not None:
            # A stored plan that works back to a start after ``date`` does not
            # add up, so it is no guide to when this one began.
            anchor = min(day, stored_target - datetime.timedelta(days=stored_days))
    return (anchor + datetime.timedelta(days=new_days)).isoformat()


def register_tools(app):
    """Register all nutrition tools with the MCP server app"""

    @app.tool()
    async def get_nutrition_daily_food_log(date: str) -> str:
        """Get daily food consumption records for a date

        Returns food items logged throughout the day including calories,
        macronutrients, and meal associations.

        Args:
            date: Date in YYYY-MM-DD format
        """
        try:
            url = f"/nutrition-service/food/logs/{date}"
            data = garmin_client.connectapi(url)
            if not data:
                return f"No food log data found for {date}."
            return json.dumps(data, indent=2)
        except Exception as e:
            return f"Error retrieving food log data: {str(e)}"

    @app.tool()
    async def get_nutrition_summary_between_dates(start_date: str, end_date: str) -> str:
        """Get per-day nutrition totals for every day in a date range.

        Returns one lightweight entry per day (date, calories, carbs, protein,
        fat, item_count, goals) instead of the full per-item food log that
        get_nutrition_daily_food_log returns for a single date. Use this for
        multi-day intake analysis (e.g. mean intake for a TDEE estimate)
        instead of calling get_nutrition_daily_food_log once per day.

        item_count is the number of logged food items that day. A day with
        item_count == 0 has no logged food at all, and a low but nonzero
        item_count may mean only part of the day was logged (e.g. breakfast
        only). Both cases read as low intake in the totals alone -- exclude
        low-item_count days explicitly before averaging intake or deriving
        TDEE; don't infer "unlogged" from a low calorie total.

        Each day also carries that day's nutrition goals, when Garmin
        returns them (it does even for unlogged days). calories / carbs /
        protein / fat are the base goals from the nutrition settings, and
        they change when the settings change, so read them per day. The
        adjusted_* values are Garmin's activity-adjusted targets for that
        day: the figures the Connect app compares intake against.

        Maximum range: 61 days per call (Garmin's own limit for this endpoint).

        Args:
            start_date: Start date in YYYY-MM-DD format
            end_date: End date in YYYY-MM-DD format
        """
        MAX_DAYS = 61
        try:
            start = datetime.date.fromisoformat(start_date)
            end = datetime.date.fromisoformat(end_date)
        except ValueError as e:
            return f"Invalid date format: {e}. Use YYYY-MM-DD."

        days = (end - start).days + 1
        if days < 1:
            return "end_date must be on or after start_date."
        if days > MAX_DAYS:
            return f"Date range too large ({days} days). Maximum is {MAX_DAYS} days."

        try:
            data = garmin_client.connectapi(
                "/nutrition-service/food/logs/range",
                params={"startDate": start_date, "endDate": end_date},
            )
        except Exception as e:
            return f"Error retrieving nutrition summary: {str(e)}"

        summaries = (data or {}).get("dailyNutritionSummaries") or []
        if not summaries:
            return f"No nutrition data found between {start_date} and {end_date}."

        daily = []
        for day in summaries:
            content = day.get("dailyNutritionContent") or {}
            item_count = sum(
                len(meal.get("loggedFoods") or [])
                for meal in (day.get("mealDetails") or [])
            )
            entry = {
                "date": day.get("mealDate"),
                "calories": content.get("calories"),
                "carbs": content.get("carbs"),
                "protein": content.get("protein"),
                "fat": content.get("fat"),
                "item_count": item_count,
            }
            goals = day.get("dailyNutritionGoals")
            if isinstance(goals, dict):
                entry["goals"] = {
                    "calories": goals.get("calories"),
                    "adjusted_calories": goals.get("adjustedCalories"),
                    "carbs": goals.get("carbs"),
                    "adjusted_carbs": goals.get("adjustedCarbs"),
                    "protein": goals.get("protein"),
                    "adjusted_protein": goals.get("adjustedProtein"),
                    "fat": goals.get("fat"),
                    "adjusted_fat": goals.get("adjustedFat"),
                }
            daily.append(entry)

        return json.dumps({
            "start_date": start_date,
            "end_date": end_date,
            "days": daily,
        }, indent=2)

    @app.tool()
    async def get_nutrition_daily_meals(date: str) -> str:
        """Get daily meal summaries for a date

        Returns meal-level summaries (breakfast, lunch, dinner, snacks)
        with nutritional totals for each meal. Each meal includes a mealId
        needed for logging food items to that meal.

        Args:
            date: Date in YYYY-MM-DD format
        """
        try:
            url = f"/nutrition-service/meals/{date}"
            data = garmin_client.connectapi(url)
            if not data:
                return f"No meal data found for {date}."
            return json.dumps(data, indent=2)
        except Exception as e:
            return f"Error retrieving meal data: {str(e)}"

    @app.tool()
    async def get_nutrition_daily_settings(date: str) -> str:
        """Get nutrition plan/settings for a date

        Returns the user's nutrition goals and targets including
        calorie targets, macronutrient goals, and plan configuration.

        Args:
            date: Date in YYYY-MM-DD format
        """
        try:
            url = f"/nutrition-service/settings/{date}"
            data = garmin_client.connectapi(url)
            if not data:
                return f"No nutrition settings found for {date}."
            return json.dumps(data, indent=2)
        except Exception as e:
            return f"Error retrieving nutrition settings: {str(e)}"

    @app.tool()
    async def set_nutrition_daily_settings(
        date: str,
        calorie_goal: Optional[int] = None,
        carbs_grams: Optional[int] = None,
        fat_grams: Optional[int] = None,
        protein_grams: Optional[int] = None,
        target_date: Optional[str] = None,
    ) -> str:
        """Update daily nutrition goals (calorie target and macronutrient targets).

        Reads the current settings for the date, applies the supplied overrides
        to Garmin's goal fields (calorieGoal and macroGoals), writes the whole
        object back, then reads the settings again to confirm what Garmin
        stored. Only the fields you provide are changed; omitted fields keep
        their existing values. If Garmin stored something different from what
        was asked, the result includes a "warning" saying so.

        This does not change the weight goal itself (gain / loss, rate, target
        weight); use set_weight_goal for that. Its type is reported back as
        weight_goal_type.

        Macros are grams. Keep calorie_goal close to 4*carbs + 4*protein + 9*fat.

        Args:
            date: Date in YYYY-MM-DD format (settings are typically set once and
                  inherited across days, but Garmin accepts per-day overrides).
                  Garmin rejects a date in the future.
            calorie_goal: Daily calorie target in kcal
            carbs_grams: Daily carbohydrate target in grams
            fat_grams: Daily fat target in grams
            protein_grams: Daily protein target in grams
            target_date: Optional new target date (YYYY-MM-DD) for the weight
                  goal that this endpoint carries. Only needed when the stored
                  target date has already passed, which otherwise makes Garmin
                  reject the update; must be after `date`.
        """
        if all(v is None for v in (calorie_goal, carbs_grams, fat_grams, protein_grams)):
            return "No fields to update — supply at least one of calorie_goal, carbs_grams, fat_grams, protein_grams."
        tracker = WriteTracker("set_nutrition_daily_settings", "Error updating nutrition settings")
        try:
            day = datetime.date.fromisoformat(date)
        except ValueError:
            return f"Invalid date {date!r} — use YYYY-MM-DD."
        try:
            url = f"/nutrition-service/settings/{date}"
            current = garmin_client.connectapi(url)
            if not current or not isinstance(current, dict):
                return f"Could not read current nutrition settings for {date} — cannot apply update."
            current = deepcopy(current)
            new_target, target_error = resolve_weight_goal_target_date(
                current.get("targetDate"), date, target_date
            )
            if target_error:
                return target_error
            if new_target:
                current["targetDate"] = new_target

            micros_before = _tracked_micronutrients(current)
            micro_error = _strip_goalless_micronutrients(current)
            if micro_error:
                return micro_error

            if calorie_goal is not None:
                current["calorieGoal"] = calorie_goal
            macro_overrides = {"carbs": carbs_grams, "fat": fat_grams, "protein": protein_grams}
            if any(v is not None for v in macro_overrides.values()):
                macros = current.get("macroGoals")
                if macros is None:
                    macros = {}
                if not isinstance(macros, dict):
                    return "Could not read current macro goals — cannot apply update."
                macros.update({k: v for k, v in macro_overrides.items() if v is not None})
                current["macroGoals"] = macros

            tracker.sending()
            resp = garmin_client.client.put("connectapi", url, json=current, api=True)
            tracker.committed()

            # Read back what Garmin actually stored rather than trusting the PUT.
            try:
                stored = garmin_client.connectapi(url)
            except Exception:
                stored = None
            read_back = isinstance(stored, dict) and bool(stored)
            if not read_back:
                stored = resp if isinstance(resp, dict) and resp else None
            if stored is None:
                return "Nutrition update submitted, but could not read back the stored settings to confirm it."

            stored_macros = stored.get("macroGoals") or {}
            mismatches = []
            if calorie_goal is not None and stored.get("calorieGoal") != calorie_goal:
                mismatches.append(f"calories {stored.get('calorieGoal')} (asked {calorie_goal})")
            for key, wanted in macro_overrides.items():
                if wanted is None:
                    continue
                got = stored_macros.get(key)
                try:
                    differs = got is None or abs(float(got) - wanted) > 0.5
                except (TypeError, ValueError):
                    differs = True
                if differs:
                    mismatches.append(f"{key} {got} (asked {wanted})")

            out = {
                "status": "updated" if not mismatches else "not_applied",
                "date": date,
                "calorie_goal": stored.get("calorieGoal"),
                "carbs_grams": stored_macros.get("carbs"),
                "fat_grams": stored_macros.get("fat"),
                "protein_grams": stored_macros.get("protein"),
                "weight_goal_type": stored.get("weightChangeType"),
                "weight_goal_target_date": stored.get("targetDate"),
            }
            warnings = []
            if mismatches:
                warnings.append(
                    "Garmin stored different goals from the ones requested: "
                    + "; ".join(mismatches)
                    + ". It may be recalculating them from the weight goal set in the Garmin Connect app."
                )
            micro_warning = _micronutrient_change_warning(micros_before, stored) if read_back else None
            if micro_warning:
                warnings.append(micro_warning)
            if warnings:
                out["warning"] = " ".join(warnings)
            return json.dumps(out, indent=2)
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def set_weight_goal(
        date: str,
        target_weight_kg: Optional[float] = None,
        weekly_rate_kg: Optional[float] = None,
        goal_type: Optional[str] = None,
        starting_weight_kg: Optional[float] = None,
        target_date: Optional[str] = None,
    ) -> str:
        """Change the weight goal behind the nutrition plan (target weight, weekly rate, gain or loss).

        The weight goal is stored in the same settings object as the calorie
        and macro goals. This reads the settings for the date, changes only the
        weight-goal fields you supply, writes the whole object back, then reads
        it again to confirm what Garmin stored. If Garmin stored something
        different from what was asked, status is "not_applied" and "warning"
        says what differs. The result also gives the goal as it was before
        ("previous") and the calorie and macro goals after the change, with a
        warning if Garmin recalculated them.

        Unless you pass target_date, the goal's target date is moved to match:
        the plan's start day plus (distance from starting weight to target
        weight / weekly rate). Passing starting_weight_kg restarts the plan
        from `date`.

        Weights are kilograms. Garmin Connect offers a fixed set of weekly
        rates and may reject one it does not offer.

        Args:
            date: Day the change takes effect, YYYY-MM-DD. Use today's date:
                  Garmin rejects a date in the future.
            target_weight_kg: Weight to reach, in kg
            weekly_rate_kg: Weight change per week, in kg (e.g. 0.25)
            goal_type: "GAIN" or "LOSS". Only needed to switch direction; the
                  target must be above the starting weight for GAIN and below
                  it for LOSS. A maintenance goal is set in the Garmin Connect app.
            starting_weight_kg: Weight the plan starts from, in kg. Pass the
                  current weight to restart the plan from `date`.
            target_date: Date to reach the target by (YYYY-MM-DD, after `date`).
                  Leave out to have it worked out from the rate.
        """
        if all(
            v is None
            for v in (target_weight_kg, weekly_rate_kg, goal_type, starting_weight_kg, target_date)
        ):
            return (
                "No fields to update — supply at least one of target_weight_kg, "
                "weekly_rate_kg, goal_type, starting_weight_kg, target_date."
            )
        try:
            datetime.date.fromisoformat(date)
        except (ValueError, TypeError):
            return f"Invalid date {date!r} — use YYYY-MM-DD."
        if goal_type is not None:
            goal_type = str(goal_type).strip().upper()
            if goal_type not in _WEIGHT_GOAL_TYPES:
                return (
                    f"Invalid goal_type {goal_type!r} — use GAIN or LOSS. "
                    "A maintenance goal is set in the Garmin Connect app."
                )
        for name, kg in (("target_weight_kg", target_weight_kg), ("starting_weight_kg", starting_weight_kg)):
            if kg is not None and not (
                _positive_number(kg) and _MIN_WEIGHT_KG <= kg <= _MAX_WEIGHT_KG
            ):
                return f"Invalid {name} {kg!r} — use a weight in kg between {_MIN_WEIGHT_KG} and {_MAX_WEIGHT_KG}."
        if weekly_rate_kg is not None and not (
            _positive_number(weekly_rate_kg) and weekly_rate_kg <= _MAX_WEEKLY_RATE_KG
        ):
            return (
                f"Invalid weekly_rate_kg {weekly_rate_kg!r} — use kg per week, above 0 "
                f"and no more than {_MAX_WEEKLY_RATE_KG}."
            )

        tracker = WriteTracker("set_weight_goal", "Error updating weight goal")
        try:
            url = f"/nutrition-service/settings/{date}"
            current = garmin_client.connectapi(url)
            if not current or not isinstance(current, dict):
                return f"Could not read current nutrition settings for {date} — cannot apply update."
            before = deepcopy(current)
            current = deepcopy(current)

            new_type = goal_type or current.get("weightChangeType")
            if new_type not in _WEIGHT_GOAL_TYPES:
                return (
                    f"The stored weight goal type is {new_type!r}, which has no target to "
                    "move towards. Pass goal_type GAIN or LOSS to set one."
                )
            new_start = (
                _kg_to_grams(starting_weight_kg)
                if starting_weight_kg is not None
                else current.get("startingWeight")
            )
            new_target = (
                _kg_to_grams(target_weight_kg)
                if target_weight_kg is not None
                else current.get("targetWeightGoal")
            )
            new_rate = (
                _kg_to_grams(weekly_rate_kg)
                if weekly_rate_kg is not None
                else current.get("weightChangeRate")
            )

            start_n, target_n = _positive_number(new_start), _positive_number(new_target)
            if start_n is not None and target_n is not None:
                if (new_type == "GAIN" and target_n <= start_n) or (
                    new_type == "LOSS" and target_n >= start_n
                ):
                    return (
                        f"A {new_type} goal needs a target weight "
                        f"{'above' if new_type == 'GAIN' else 'below'} the starting weight, "
                        f"but the target is {_kg_text(_grams_to_kg(target_n))} kg and the starting "
                        f"weight is {_kg_text(_grams_to_kg(start_n))} kg. Change target_weight_kg or "
                        "starting_weight_kg, or pass the other goal_type."
                    )

            # Keep the target date in step with a changed target, rate or start.
            date_projected = False
            plan_changed = any(
                v is not None for v in (target_weight_kg, weekly_rate_kg, starting_weight_kg)
            )
            if target_date is None and plan_changed:
                target_date = project_weight_goal_target_date(
                    before, date, new_start, new_target, new_rate,
                    restart=starting_weight_kg is not None,
                )
                if target_date is not None:
                    if target_date <= date:
                        return (
                            f"From {_kg_text(_grams_to_kg(new_start))} kg at "
                            f"{_kg_text(_grams_to_kg(new_rate))} kg a week, the plan would have reached "
                            f"{_kg_text(_grams_to_kg(new_target))} kg on {target_date}, "
                            f"which is not after {date}, and Garmin needs the target date to be later. "
                            "Pass starting_weight_kg (the current weight) to restart the plan from "
                            f"{date}, or pass target_date."
                        )
                    date_projected = True
            new_target_date, target_error = resolve_weight_goal_target_date(
                current.get("targetDate"), date, target_date
            )
            if target_error:
                return target_error

            micros_before = _tracked_micronutrients(current)
            micro_error = _strip_goalless_micronutrients(current)
            if micro_error:
                return micro_error

            current["weightChangeType"] = new_type
            if starting_weight_kg is not None:
                current["startingWeight"] = new_start
            if target_weight_kg is not None:
                current["targetWeightGoal"] = new_target
            if weekly_rate_kg is not None:
                current["weightChangeRate"] = new_rate
            if new_target_date:
                current["targetDate"] = new_target_date

            tracker.sending()
            resp = garmin_client.client.put("connectapi", url, json=current, api=True)
            tracker.committed()

            # Read back what Garmin actually stored rather than trusting the PUT.
            try:
                stored = garmin_client.connectapi(url)
            except Exception:
                stored = None
            read_back = isinstance(stored, dict) and bool(stored)
            if not read_back:
                stored = resp if isinstance(resp, dict) and resp else None
            if stored is None:
                return "Weight goal update submitted, but could not read back the stored settings to confirm it."

            def _differs(got, wanted) -> bool:
                try:
                    return got is None or abs(float(got) - float(wanted)) > 0.5
                except (TypeError, ValueError):
                    return True

            mismatches = []
            if goal_type is not None and stored.get("weightChangeType") != goal_type:
                mismatches.append(f"goal type {stored.get('weightChangeType')} (asked {goal_type})")
            for label, key, asked, wanted in (
                ("target weight", "targetWeightGoal", target_weight_kg, new_target),
                ("weekly rate", "weightChangeRate", weekly_rate_kg, new_rate),
                ("starting weight", "startingWeight", starting_weight_kg, new_start),
            ):
                if asked is not None and _differs(stored.get(key), wanted):
                    mismatches.append(
                        f"{label} {_kg_text(_grams_to_kg(stored.get(key)))} kg (asked {_kg_text(asked)} kg)"
                    )
            date_moved_by_garmin = bool(new_target_date) and stored.get("targetDate") != new_target_date
            if date_moved_by_garmin and not date_projected:
                mismatches.append(f"target date {stored.get('targetDate')} (asked {new_target_date})")

            def _goal(settings) -> dict:
                return {
                    "goal_type": settings.get("weightChangeType"),
                    "starting_weight_kg": _grams_to_kg(settings.get("startingWeight")),
                    "target_weight_kg": _grams_to_kg(settings.get("targetWeightGoal")),
                    "weekly_rate_kg": _grams_to_kg(settings.get("weightChangeRate")),
                    "target_date": settings.get("targetDate"),
                }

            def _nutrition(settings) -> dict:
                macros = settings.get("macroGoals")
                macros = macros if isinstance(macros, dict) else {}
                return {
                    "calorie_goal": settings.get("calorieGoal"),
                    "carbs_grams": macros.get("carbs"),
                    "fat_grams": macros.get("fat"),
                    "protein_grams": macros.get("protein"),
                }

            out = {
                "status": "updated" if not mismatches else "not_applied",
                "date": date,
                **_goal(stored),
                **_nutrition(stored),
                "previous": _goal(before),
            }
            warnings = []
            if mismatches:
                warnings.append(
                    "Garmin stored a different weight goal from the one requested: "
                    + "; ".join(mismatches)
                    + "."
                )
            if date_moved_by_garmin and date_projected:
                warnings.append(
                    f"Garmin set the target date to {stored.get('targetDate')} rather than "
                    f"the {new_target_date} worked out from the rate."
                )
            if _nutrition(stored) != _nutrition(before):
                changed = ", ".join(
                    f"{key} {was} -> {_nutrition(stored)[key]}"
                    for key, was in _nutrition(before).items()
                    if _nutrition(stored)[key] != was
                )
                warnings.append(
                    f"Garmin changed the calorie and macro goals with the weight goal: {changed}. "
                    "Use set_nutrition_daily_settings to set them again if that was not wanted."
                )
            micro_warning = _micronutrient_change_warning(micros_before, stored) if read_back else None
            if micro_warning:
                warnings.append(micro_warning)
            if warnings:
                out["warning"] = " ".join(warnings)
            return json.dumps(out, indent=2)
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def search_foods(
        query: str,
        start: int = 0,
        limit: int = 20,
    ) -> str:
        """Search Garmin's general food catalog (FatSecret + Garmin custom foods)

        Searches across the entire food catalog including FatSecret-sourced
        branded and generic foods, not just the user's Garmin custom foods.
        Use this to find branded packaged foods by name before logging them.

        Returns food_id, source, name, brand, and all available servings with
        macros. The source field ("FATSECRET" or "GARMIN") and food_id together
        identify the right routing for log_custom_food — pass both to
        log_custom_food's food_id and source parameters respectively.

        For the user's own custom foods only, use get_custom_foods instead.

        Args:
            query: Food name or brand to search for (e.g. "Cheerios", "Greek yogurt")
            start: Starting index for pagination (default 0)
            limit: Maximum number of results per page (default 20)
        """
        try:
            data = garmin_client.connectapi(
                "/nutrition-service/food/search",
                params={"searchExpression": query, "start": start, "limit": limit},
            )
            if not data:
                return "No foods found."

            raw_results = (data.get("results") or []) if isinstance(data, dict) else []
            has_more = bool(data.get("moreDataAvailable", False)) if isinstance(data, dict) else False

            results = []
            for item in raw_results:
                if not isinstance(item, dict):
                    continue
                meta = item.get("foodMetaData")
                if not isinstance(meta, dict):
                    continue
                servings = []
                for s in (item.get("nutritionContents") or []):
                    if not isinstance(s, dict):
                        continue
                    serving: dict = {
                        "serving_id": s.get("servingId"),
                        "serving_unit": s.get("servingUnit"),
                        "number_of_units": s.get("numberOfUnits"),
                        "calories": s.get("calories"),
                        "carbs_g": s.get("carbs"),
                        "protein_g": s.get("protein"),
                        "fat_g": s.get("fat"),
                        "fiber_g": s.get("fiber"),
                        "sodium_mg": s.get("sodium"),
                    }
                    servings.append({k: v for k, v in serving.items() if v is not None})

                entry: dict = {
                    "food_id": meta.get("foodId"),
                    "name": meta.get("foodName"),
                    "food_type": meta.get("foodType"),
                    "source": meta.get("source"),
                    "region": meta.get("regionCode"),
                    "language": meta.get("languageCode"),
                    "servings": servings,
                }
                if meta.get("brandName"):
                    entry["brand"] = meta["brandName"]
                results.append({k: v for k, v in entry.items() if v is not None})

            return json.dumps({
                "count": len(results),
                "has_more": has_more,
                "results": results,
            }, indent=2)
        except Exception as e:
            return f"Error searching foods: {str(e)}"

    @app.tool()
    async def get_custom_foods(
        search: str = "",
        start: int = 0,
        limit: int = 20,
    ) -> str:
        """Search or list user's custom foods

        Returns custom foods the user has created. Use the search parameter
        to find existing foods by name before creating duplicates — the
        response includes foodId and servingId needed for log_custom_food.

        For branded catalog foods (FatSecret), use search_foods instead.

        Args:
            search: Search term to filter foods by name (default: list all)
            start: Starting index for pagination (default 0)
            limit: Maximum number of results (default 20)
        """
        try:
            data = garmin_client.connectapi(
                "/nutrition-service/customFood",
                params={
                    "searchExpression": search,
                    "start": start,
                    "limit": limit,
                    "includeContent": "true",
                },
            )
            if not data:
                return "No custom foods found."
            return json.dumps(data, indent=2)
        except Exception as e:
            if _is_custom_food_unsupported_403(e):
                return "No custom foods found; Garmin custom food API returned HTTP 403 Forbidden."
            return f"Error retrieving custom foods: {str(e)}"

    @app.tool()
    async def get_custom_food_serving_units() -> str:
        """Get available serving units for custom foods

        Returns the list of valid serving units (e.g. G, ML, OZ)
        that can be used when creating custom foods.
        """
        try:
            url = "/nutrition-service/metadata/customFoodServingUnits"
            data = garmin_client.connectapi(url)
            if not data:
                return "No serving units found."
            return json.dumps(data, indent=2)
        except Exception as e:
            if _is_custom_food_unsupported_403(e):
                return "No serving units found; Garmin custom food API returned HTTP 403 Forbidden."
            return f"Error retrieving serving units: {str(e)}"

    @app.tool()
    async def create_custom_food(
        food_name: str,
        calories: float,
        serving_unit: str = "G",
        number_of_units: float = 100,
        brand_name: Optional[str] = None,
        carbs: Optional[float] = None,
        protein: Optional[float] = None,
        fat: Optional[float] = None,
        fiber: Optional[float] = None,
        sugar: Optional[float] = None,
        saturated_fat: Optional[float] = None,
        sodium: Optional[float] = None,
        cholesterol: Optional[float] = None,
        potassium: Optional[float] = None,
        trans_fat: Optional[float] = None,
        calcium: Optional[float] = None,
        iron: Optional[float] = None,
        vitamin_d: Optional[float] = None,
    ) -> str:
        """Create a custom food in the user's Garmin nutrition library

        Creates a new food item with nutritional information per serving.
        On success the response includes foodId and servingId needed for
        log_custom_food. If the API returns no data (204), use
        get_custom_foods(search=food_name) to retrieve those IDs.

        All nutrient amounts are ABSOLUTE values per serving, not %DV.
        Nutrition labels often print %DV for calcium/iron/vitamin D —
        convert to absolute units before passing.

        Args:
            food_name: Name of the custom food (e.g. "Homemade Chocolate Cookies")
            calories: Calories per serving
            serving_unit: Unit for serving size (e.g. "G", "ML", "OZ"). Default "G"
            number_of_units: Serving size in the specified unit. Default 100
            brand_name: Brand or vendor name (e.g. "Three Bridges")
            carbs: Carbohydrates in grams per serving
            protein: Protein in grams per serving
            fat: Total fat in grams per serving
            fiber: Fiber in grams per serving
            sugar: Sugar in grams per serving
            saturated_fat: Saturated fat in grams per serving
            sodium: Sodium in mg per serving
            cholesterol: Cholesterol in mg per serving
            potassium: Potassium in mg per serving
            trans_fat: Trans fat in grams per serving
            calcium: Calcium in mg per serving (NOT %DV)
            iron: Iron in mg per serving (NOT %DV)
            vitamin_d: Vitamin D in mcg per serving (NOT %DV)
        """
        tracker = WriteTracker("create_custom_food", "Error creating custom food")
        try:
            nutrition = {
                "servingUnit": serving_unit,
                "numberOfUnits": _num_to_str(number_of_units),
                "calories": _num_to_str(calories),
            }
            # Only include optional fields that have values
            optional_fields = {
                "carbs": carbs,
                "protein": protein,
                "fat": fat,
                "fiber": fiber,
                "sugar": sugar,
                "saturatedFat": saturated_fat,
                "sodium": sodium,
                "cholesterol": cholesterol,
                "potassium": potassium,
                "transFat": trans_fat,
                "calcium": calcium,
                "iron": iron,
                "vitaminD": vitamin_d,
            }
            for key, value in optional_fields.items():
                if value is not None:
                    nutrition[key] = _num_to_str(value)

            food_meta: dict = {
                "foodName": food_name,
                "foodType": "GENERIC",
                "source": "GARMIN",
                "regionCode": "US",
                "languageCode": "en",
            }
            if brand_name is not None:
                food_meta["brandName"] = brand_name

            payload = {
                "foodMetaData": food_meta,
                "nutritionContents": [nutrition],
            }
            url = "/nutrition-service/customFood"
            tracker.sending()
            resp = garmin_client.client.put(
                "connectapi", url, json=payload, api=True
            )
            tracker.committed()
            if not resp:
                return "Custom food created (no response data returned)."
            return json.dumps(resp, indent=2)
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def update_custom_food(
        food_id: str,
        serving_id: str,
        food_name: str,
        calories: float,
        serving_unit: Optional[str] = None,
        number_of_units: Optional[float] = None,
        brand_name: Optional[str] = None,
        carbs: Optional[float] = None,
        protein: Optional[float] = None,
        fat: Optional[float] = None,
        fiber: Optional[float] = None,
        sugar: Optional[float] = None,
        saturated_fat: Optional[float] = None,
        sodium: Optional[float] = None,
        cholesterol: Optional[float] = None,
        potassium: Optional[float] = None,
        trans_fat: Optional[float] = None,
        calcium: Optional[float] = None,
        iron: Optional[float] = None,
        vitamin_d: Optional[float] = None,
    ) -> str:
        """Update an existing custom food in the user's Garmin nutrition library

        Fetches the food's current record (by food_id, so renaming is safe)
        before writing so that omitted optional fields (brand, carbs, protein,
        fat, micros, etc.) preserve their existing values rather than being
        cleared. Only the fields you explicitly pass are changed; everything
        else is carried forward from the current record.

        Garmin replaces the whole record on update. If the current record
        cannot be read, the update is refused unless serving_unit and
        number_of_units are given; the call then replaces the record in full,
        and any brand or nutrient you omit is cleared.

        Only future logs see the change. Each food-log entry stores its own
        copy of the food's nutrition from when it was logged, so entries
        already logged, and those days' summaries, keep the old values. To
        correct a past day, delete_food_log each affected entry and log it
        again after the update.

        All nutrient amounts are ABSOLUTE values per serving, not %DV.
        Nutrition labels often print %DV for calcium/iron/vitamin D —
        convert to absolute units before passing.

        Use get_custom_foods first to find the foodId and servingId.

        Args:
            food_id: ID of the custom food to update (from get_custom_foods)
            serving_id: Serving ID of the food (from get_custom_foods)
            food_name: Name of the custom food
            calories: Calories per serving
            serving_unit: Unit for serving size (e.g. "G", "ML", "OZ");
                omit to preserve the existing value
            number_of_units: Serving size in the specified unit;
                omit to preserve the existing value
            brand_name: Brand or vendor name; omit to preserve the existing value
            carbs: Carbohydrates in grams per serving
            protein: Protein in grams per serving
            fat: Total fat in grams per serving
            fiber: Fiber in grams per serving
            sugar: Sugar in grams per serving
            saturated_fat: Saturated fat in grams per serving
            sodium: Sodium in mg per serving
            cholesterol: Cholesterol in mg per serving
            potassium: Potassium in mg per serving
            trans_fat: Trans fat in grams per serving
            calcium: Calcium in mg per serving (NOT %DV)
            iron: Iron in mg per serving (NOT %DV)
            vitamin_d: Vitamin D in mcg per serving (NOT %DV)
        """
        tracker = WriteTracker("update_custom_food", "Error updating custom food")
        try:
            # Fetch current record so omitted fields are preserved (not wiped).
            try:
                existing = _find_custom_food(food_id, food_name)
            except Exception:
                existing = None
            if existing is None and (serving_unit is None or number_of_units is None):
                # The PUT is a full replace: writing without the stored record
                # would silently wipe the brand, nutrients and serving size.
                return (
                    f"Error updating custom food: could not read the current record "
                    f"for food_id {food_id}, so omitted fields cannot be preserved. "
                    "Check the food_id with get_custom_foods, or pass serving_unit "
                    "and number_of_units (plus every nutrient and brand to keep) to "
                    "replace the record in full."
                )
            existing_nutrition: dict = (
                ((existing or {}).get("nutritionContents") or [{}])[0] or {}
            )
            existing_brand: Optional[str] = (
                (existing or {}).get("foodMetaData") or {}
            ).get("brandName")

            # API field name → optional param value (None means "not supplied by caller")
            optional_updates = {
                "carbs": carbs,
                "protein": protein,
                "fat": fat,
                "fiber": fiber,
                "sugar": sugar,
                "saturatedFat": saturated_fat,
                "sodium": sodium,
                "cholesterol": cholesterol,
                "potassium": potassium,
                "transFat": trans_fat,
                "calcium": calcium,
                "iron": iron,
                "vitaminD": vitamin_d,
            }
            # Effective serving basis: caller-supplied wins, else preserve existing,
            # else fall back to the create-time defaults (stored record lacks them).
            effective_serving_unit = serving_unit
            if effective_serving_unit is None:
                effective_serving_unit = existing_nutrition.get("servingUnit", "G")
            effective_number_of_units = number_of_units
            if effective_number_of_units is None:
                effective_number_of_units = existing_nutrition.get("numberOfUnits", 100)

            nutrition: dict = {
                "servingId": serving_id,
                "servingUnit": effective_serving_unit,
                "numberOfUnits": _num_to_str(effective_number_of_units),
                "calories": _num_to_str(calories),
            }
            # Carry forward existing optional fields, then overlay caller-supplied values.
            preserved_keys = set(optional_updates.keys())
            for key, existing_val in existing_nutrition.items():
                if key in preserved_keys and existing_val is not None:
                    nutrition[key] = _num_to_str(existing_val)
            for key, value in optional_updates.items():
                if value is not None:
                    nutrition[key] = _num_to_str(value)

            # Effective brand: caller-supplied wins, else preserve existing, else omit.
            effective_brand = brand_name if brand_name is not None else existing_brand

            food_meta: dict = {
                "foodId": food_id,
                "foodName": food_name,
                "foodType": "GENERIC",
                "source": "GARMIN",
                "regionCode": "US",
                "languageCode": "en",
            }
            if effective_brand is not None:
                food_meta["brandName"] = effective_brand

            payload = {
                "foodMetaData": food_meta,
                "nutritionContents": [nutrition],
            }
            url = "/nutrition-service/customFood"
            tracker.sending()
            resp = garmin_client.client.put(
                "connectapi", url, json=payload, api=True
            )
            tracker.committed()
            if not resp:
                return "Custom food updated (no response data returned)."
            return json.dumps(resp, indent=2)
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def delete_custom_food(food_id: str, confirm: bool = False) -> str:
        """Delete a custom food from the user's Garmin nutrition library

        Permanently removes a custom food entry — this cannot be undone and
        the deleted food's name/brand/nutrition data cannot be recovered from
        the API afterward. The default call previews the food without deleting
        it. Review that preview, then call again with confirm=true.

        Deleting a food does NOT require it to be unreferenced: existing food
        log entries that already reference this food are NOT blocked or
        removed — they remain in the log (their nutrition still counts toward
        daily totals) but are marked inactive (foodInactive: true) and can no
        longer be edited/re-logged from the library.

        Use get_custom_foods to find the foodId, and match on the exact
        foodId (not just a name search) — Garmin's search can return loosely
        related results for a given search term, not just exact matches.

        Args:
            food_id: ID of the custom food to delete — a 32-char hex string
                (from get_custom_foods or create_custom_food)
            confirm: Set true to delete after reviewing the default preview
        """
        tracker = WriteTracker("delete_custom_food", "Error deleting custom food")
        try:
            if not confirm:
                food = _find_custom_food(food_id, "")
                if food is None:
                    return json.dumps({"status": "not_found", "food_id": food_id})
                return json.dumps({
                    "status": "needs_confirmation", "food_id": food_id, "food": food,
                    "message": "Review this food, then call again with confirm=true to permanently delete it.",
                }, indent=2)
            url = f"/nutrition-service/customFood/{food_id}"
            tracker.sending()
            garmin_client.client.delete("connectapi", url, api=True)
            tracker.committed()
            return json.dumps(
                {"status": "success", "food_id": food_id,
                 "message": f"Custom food {food_id} deleted successfully."},
                indent=2,
            )
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def log_custom_food(
        meal_date: str,
        meal_time: str,
        food_id: str,
        serving_id: str,
        serving_qty: float = 1,
        source: str = "GARMIN",
    ) -> str:
        """Log a food item to a meal on a date

        Adds a food entry to the nutrition log. The meal is determined
        automatically by matching meal_time against each meal's
        startTime/endTime window; falls back to SNACKS if no window matches.

        Food sources:
          - "GARMIN" (default): user's custom food library. Use
            get_custom_foods to find food_id and serving_id.
          - "FATSECRET": branded/catalog food from FatSecret. Use
            search_foods to find food_id and serving_id. Pass the source
            value from the search_foods result (e.g. "FATSECRET").

        Garmin custom food IDs are 32-char hex UUIDs; FatSecret IDs are
        numeric strings (e.g. "4132350"). Passing the wrong source for a
        given food_id returns a 400 from Garmin.

        Args:
            meal_date: Date in YYYY-MM-DD format
            meal_time: Time in HH:MM:SS format (e.g. "12:30:00", account timezone)
            food_id: Food ID from get_custom_foods (GARMIN) or search_foods (FATSECRET)
            serving_id: Serving ID from get_custom_foods or search_foods
            serving_qty: Number of servings (default 1)
            source: Food namespace — "GARMIN" (default) or "FATSECRET"
        """
        tracker = WriteTracker("log_custom_food", "Error logging food")
        try:
            from datetime import datetime, timezone

            _validate_meal_datetime(meal_date, meal_time)

            meals_url = f"/nutrition-service/meals/{meal_date}"
            meals_data = garmin_client.connectapi(meals_url)
            meals = (meals_data or {}).get("meals", [])

            meal_id = None
            for m in meals:
                start = m.get("startTime")
                end = m.get("endTime")
                if start and end and start <= meal_time <= end:
                    meal_id = m["mealId"]
                    break
            if meal_id is None:
                snacks = next((m for m in meals if m.get("mealName") == "SNACKS"), None)
                if snacks is None:
                    return f"No nutrition meal windows found for {meal_date}; cannot log custom food at '{meal_time}'."
                meal_id = snacks["mealId"]

            log_timestamp = datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S.000Z"
            )
            payload = {
                "mealDate": meal_date,
                "foodLogItems": [
                    {
                        "logTimestamp": log_timestamp,
                        "logSource": "GCW",
                        "logCategory": "REGULAR_LOG",
                        "mealTime": meal_time,
                        "action": "ADD",
                        "mealId": meal_id,
                        "foodId": food_id,
                        "servingId": serving_id,
                        "source": source,
                        "regionCode": "US",
                        "languageCode": "en",
                        "servingQty": serving_qty,
                    }
                ],
            }
            url = "/nutrition-service/food/logs"
            tracker.sending()
            resp = garmin_client.client.put(
                "connectapi", url, json=payload, api=True
            )
            tracker.committed()
            if not resp:
                return "Food logged successfully."
            return json.dumps(resp, indent=2)
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def log_food(
        meal_date: str,
        meal_time: str,
        name: str,
        calories: float,
        carbs: float,
        protein: float,
        fat: float,
    ) -> str:
        """Quick-add a food entry with macro values to the nutrition log

        Logs food directly by name and macros without requiring a food ID.
        Uses Garmin's Quick Add feature. The meal is determined automatically
        by matching meal_time against each meal's startTime/endTime window;
        falls back to SNACKS if no window matches.

        Args:
            meal_date: Date in YYYY-MM-DD format
            name: Display name for the food entry
            calories: Calories (kcal)
            carbs: Carbohydrates in grams
            protein: Protein in grams
            fat: Fat in grams
            meal_time: Time in HH:MM:SS format (account timezone)
        """
        tracker = WriteTracker("log_food", "Error logging food")
        try:
            from datetime import datetime, timezone

            _validate_meal_datetime(meal_date, meal_time)

            meals_url = f"/nutrition-service/meals/{meal_date}"
            meals_data = garmin_client.connectapi(meals_url)
            meals = (meals_data or {}).get("meals", [])

            # Match meal_time against startTime/endTime windows; fall back to SNACKS
            meal_id = None
            for m in meals:
                start = m.get("startTime")
                end = m.get("endTime")
                if start and end and start <= meal_time <= end:
                    meal_id = m["mealId"]
                    break
            if meal_id is None:
                snacks = next((m for m in meals if m.get("mealName") == "SNACKS"), None)
                if snacks is None:
                    return f"No nutrition meal windows found for {meal_date}; cannot log food at '{meal_time}'."
                meal_id = snacks["mealId"]

            now = datetime.now(timezone.utc)
            log_timestamp = now.strftime("%Y-%m-%dT%H:%M:%S.000Z")
            payload = {
                "mealDate": meal_date,
                "quickAddItems": [
                    {
                        "name": name,
                        "logId": None,
                        "logTimestamp": log_timestamp,
                        "logSource": "GCW",
                        "logCategory": "QUICK_ADD",
                        "mealTime": meal_time,
                        "mealId": meal_id,
                        "action": "ADD",
                        "calories": _num_to_str(calories),
                        "carbs": _num_to_str(carbs),
                        "protein": _num_to_str(protein),
                        "fat": _num_to_str(fat),
                    }
                ],
            }
            url = "/nutrition-service/food/logs/quickAdd"
            tracker.sending()
            resp = garmin_client.client.put(
                "connectapi", url, json=payload, api=True
            )
            tracker.committed()
            if not resp:
                return "Food logged successfully."
            return json.dumps(resp, indent=2)
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def delete_food_log(log_id: str, meal_date: str, confirm: bool = False) -> str:
        """Delete a food log entry

        Permanently removes a logged food item from the nutrition log.
        Works for both QUICK_ADD and REGULAR_LOG entry types.
        Use get_nutrition_daily_food_log to find the logId and date. The default
        call previews the matching entry; call again with confirm=true to delete.

        Args:
            log_id: Log entry ID to delete — a 32-char hex UUID
                (from get_nutrition_daily_food_log)
            meal_date: Date of the log entry in YYYY-MM-DD format
            confirm: Set true to delete after reviewing the default preview
        """
        tracker = WriteTracker("delete_food_log", "Error deleting food log")
        try:
            url = f"/nutrition-service/food/logs/{meal_date}"
            if not confirm:
                entry = _find_food_log_entry(garmin_client.connectapi(url), log_id)
                if entry is None:
                    return json.dumps({"status": "not_found", "log_id": log_id, "meal_date": meal_date})
                return json.dumps({
                    "status": "needs_confirmation", "log_id": log_id,
                    "meal_date": meal_date, "entry": entry,
                    "message": "Review this entry, then call again with confirm=true to permanently delete it.",
                }, indent=2)
            tracker.sending()
            garmin_client.client.delete("connectapi", url, json={"logIds": [log_id]}, api=True)
            tracker.committed()
            return json.dumps({"status": "success", "log_id": log_id, "message": f"Food log entry {log_id} deleted successfully."}, indent=2)
        except GarminConnectConnectionError as e:
            if _has_http_status(e, 404):
                return json.dumps(
                    {
                        "status": "not_found",
                        "log_id": log_id,
                        "message": f"Food log entry {log_id} was not found.",
                    },
                    indent=2,
                )
            return tracker.error(e)
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def upsert_and_log(
        meal_date: str,
        meal_time: str,
        food_name: str,
        calories: float,
        carbs: Optional[float] = None,
        protein: Optional[float] = None,
        fat: Optional[float] = None,
        brand_name: Optional[str] = None,
        serving_unit: str = "G",
        number_of_units: float = 100,
        serving_qty: float = 1,
    ) -> str:
        """Find-or-create a custom food then log it in one step

        Searches the user's custom food library for food_name. If found, logs
        it immediately. If not found, creates it with the provided nutrition
        data and then logs it. This avoids duplicate food entries and removes
        the need for separate search → create → log round-trips.

        Matching is by food_name alone (case-insensitive) — brand_name never
        affects find-or-create lookup, so it can't cause a duplicate by missing
        an existing unbranded record. If an existing match is found, it is
        logged as stored, using its first serving: calories, carbs, protein,
        fat, brand_name, serving_unit and number_of_units are all ignored and
        the stored food is not changed; only serving_qty applies. Those values
        only take effect when creating a new food. To change an existing
        food's nutrition, serving size or brand, use update_custom_food.

        On an error after creation, custom_food_created is true and
        write_committed describes the food log, not the library food. A failed
        or exhausted lookup never triggers another create automatically.

        Args:
            meal_date: Date in YYYY-MM-DD format
            meal_time: Time in HH:MM:SS format (account timezone); used to
                determine the meal automatically
            food_name: Name of the food to find or create
            calories: Calories per serving (new food only)
            carbs: Carbohydrates in grams per serving (new food only)
            protein: Protein in grams per serving (new food only)
            fat: Total fat in grams per serving (new food only)
            brand_name: Brand or vendor name (new food only)
            serving_unit: Unit for serving size (e.g. "G", "ML", "OZ"). Default "G"
                (new food only)
            number_of_units: Serving size in the specified unit. Default 100
                (new food only)
            serving_qty: Number of servings to log (default 1)
        """
        tracker = WriteTracker("upsert_and_log", "Error in upsert_and_log")
        created = False
        food_id = None
        serving_id = None
        try:
            from datetime import datetime, timezone

            _validate_meal_datetime(meal_date, meal_time)

            # 1. Exhaust the bounded name search before deciding to create.
            existing = _find_custom_food_by_name(food_name)
            food_id, serving_id = _custom_food_ids(existing)
            if existing is not None and (not food_id or not serving_id):
                raise ValueError(
                    "Existing custom food has no usable foodId/servingId; not creating a duplicate."
                )

            # 2. Create if not found
            if not food_id or not serving_id:
                nutrition = {
                    "servingUnit": serving_unit,
                    "numberOfUnits": _num_to_str(number_of_units),
                    "calories": _num_to_str(calories),
                }
                optional_fields = {"carbs": carbs, "protein": protein, "fat": fat}
                for key, value in optional_fields.items():
                    if value is not None:
                        nutrition[key] = _num_to_str(value)
                food_meta: dict = {
                    "foodName": food_name,
                    "foodType": "GENERIC",
                    "source": "GARMIN",
                    "regionCode": "US",
                    "languageCode": "en",
                }
                if brand_name is not None:
                    food_meta["brandName"] = brand_name
                create_payload = {
                    "foodMetaData": food_meta,
                    "nutritionContents": [nutrition],
                }
                tracker.sending()
                try:
                    create_resp = garmin_client.client.put(
                        "connectapi", "/nutrition-service/customFood", json=create_payload, api=True
                    )
                except requests.exceptions.JSONDecodeError:
                    # Client.put(api=True) decodes only after Garmin accepts
                    # the create. The library food exists, but no log was sent.
                    created = True
                    tracker = WriteTracker(
                        "upsert_and_log", "Error in upsert_and_log (custom food was created)"
                    )
                    raise
                tracker.committed()
                created = True
                # Creation is committed, but the food log has not been sent.
                # Re-scope before parsing or looking up the create response.
                tracker = WriteTracker(
                    "upsert_and_log", "Error in upsert_and_log (custom food was created)"
                )
                food_id, serving_id = _custom_food_ids(create_resp)
                if not food_id or not serving_id:
                    found_id, found_serving = _custom_food_ids(
                        _find_custom_food_by_name(food_name)
                    )
                    food_id = found_id or food_id
                    serving_id = found_serving or serving_id
                if not food_id or not serving_id:
                    raise ValueError(f"could not retrieve foodId/servingId for '{food_name}' after creation")

            tracker = WriteTracker(
                "upsert_and_log",
                f"Error in upsert_and_log (custom food {food_id} was created)"
                if created
                else "Error in upsert_and_log",
            )

            # 3. Resolve meal_id from meal_time
            meals_data = garmin_client.connectapi(f"/nutrition-service/meals/{meal_date}")
            meals = (meals_data or {}).get("meals", [])
            meal_id = None
            for m in meals:
                start = m.get("startTime")
                end = m.get("endTime")
                if start and end and start <= meal_time <= end:
                    meal_id = m["mealId"]
                    break
            if meal_id is None:
                snacks = next((m for m in meals if m.get("mealName") == "SNACKS"), None)
                if snacks is None:
                    message = f"No nutrition meal windows found for {meal_date}; cannot log food at '{meal_time}'."
                    if created:
                        raise ValueError(message)
                    return message
                meal_id = snacks["mealId"]

            # 4. Log
            log_timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            log_payload = {
                "mealDate": meal_date,
                "foodLogItems": [
                    {
                        "logTimestamp": log_timestamp,
                        "logSource": "GCW",
                        "logCategory": "REGULAR_LOG",
                        "mealTime": meal_time,
                        "action": "ADD",
                        "mealId": meal_id,
                        "foodId": food_id,
                        "servingId": serving_id,
                        "source": "GARMIN",
                        "regionCode": "US",
                        "languageCode": "en",
                        "servingQty": serving_qty,
                    }
                ],
            }
            tracker.sending()
            log_resp = garmin_client.client.put(
                "connectapi", "/nutrition-service/food/logs", json=log_payload, api=True
            )
            tracker.committed()
            if not log_resp:
                return "Food logged successfully."
            return json.dumps(log_resp, indent=2)
        except Exception as e:
            error = json.loads(tracker.error(e))
            if created:
                error["custom_food_created"] = True
                if food_id:
                    error["food_id"] = food_id
                if error["write_committed"] is False:
                    error["hint"] = (
                        "The custom food was created but not logged. Check the custom "
                        "food library before retrying; reuse the existing food to log it."
                    )
            return json.dumps(error, indent=2)

    # --- Food lookup: description, barcode, photo ---------------------------

    @app.tool()
    async def parse_food_description(text: str) -> str:
        """Turn a plain-English description into foods from Garmin's database

        For example "2 eggs and a slice of toast". Returns the matching foods
        with their servings and macros; nothing is logged. Log a result with
        log_custom_food (pass its food_id, serving_id and source).

        Args:
            text: What was eaten, in plain words
        """
        if not text or not text.strip():
            return "Describe the food, e.g. '2 eggs and toast'."
        try:
            result = garmin_client.parse_food_description(text.strip())
            if not result:
                return f"Garmin found no foods for '{text}'."
            return json.dumps(result, indent=2)
        except Exception as e:
            return f"Error parsing food description: {str(e)}"

    @app.tool()
    async def lookup_food_by_barcode(barcode: str) -> str:
        """Look up a packaged food by its barcode (EAN or UPC)

        Returns the matching food with its servings and macros; nothing is
        logged. Log it with log_custom_food (pass its food_id, serving_id and
        source).

        Args:
            barcode: The digits under the barcode, as a string so leading zeros are kept
        """
        code = re.sub(r"[\s-]", "", barcode or "")
        if not code.isdigit() or not 6 <= len(code) <= 14:
            return f"'{barcode}' doesn't look like a barcode: give the 8-14 digits under it."
        try:
            result = garmin_client.lookup_food_by_barcode(code)
            if not result:
                return f"No food found for barcode {code}."
            return json.dumps(result, indent=2)
        except GarminConnectConnectionError as e:
            if _has_http_status(e, 404):
                return f"No food found for barcode {code}."
            return f"Error looking up barcode: {str(e)}"
        except Exception as e:
            return f"Error looking up barcode: {str(e)}"

    @app.tool()
    async def recognize_food_image(
        image_url: Optional[str] = None, image_base64: Optional[str] = None
    ) -> str:
        """Ask Garmin which foods are in a meal photo

        Garmin's photo recognition (as in the Garmin Connect app) returns the
        foods it sees, shaped like search_foods results; nothing is logged.
        Give the photo as an https link to a JPEG or PNG, or as base64 (only
        practical for small images). Photos over 10 MB are refused.

        Args:
            image_url: https link to the photo
            image_base64: The photo's bytes as base64, instead of a link
        """
        import base64
        import os
        import tempfile

        if bool(image_url) == bool(image_base64):
            return "Give either image_url or image_base64."
        max_bytes = 10 * 1024 * 1024
        try:
            if image_url:
                if not image_url.lower().startswith("https://"):
                    return "image_url must be an https link."
                resp = requests.get(image_url, timeout=20, stream=True)
                resp.raise_for_status()
                data = b""
                for chunk in resp.iter_content(64 * 1024):
                    data += chunk
                    if len(data) > max_bytes:
                        return "That photo is over 10 MB."
            else:
                payload = image_base64.split(",", 1)[-1] if image_base64.startswith("data:") else image_base64
                try:
                    data = base64.b64decode(payload, validate=True)
                except Exception:
                    return "image_base64 isn't valid base64."
                if len(data) > max_bytes:
                    return "That photo is over 10 MB."
            if data[:3] == b"\xff\xd8\xff":
                suffix = ".jpg"
            elif data[:8] == b"\x89PNG\r\n\x1a\n":
                suffix = ".png"
            else:
                return "That isn't a JPEG or PNG photo."
            fd, path = tempfile.mkstemp(suffix=suffix)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                result = garmin_client.recognize_food_image(path)
            finally:
                try:
                    os.unlink(path)
                except OSError:
                    pass
            foods = (result or {}).get("foods") if isinstance(result, dict) else result
            if not foods:
                return "Garmin didn't recognise any foods in that photo."
            return json.dumps(result, indent=2)
        except Exception as e:
            return f"Error recognising food photo: {str(e)}"

    # --- Editing logged food ---------------------------------------------------

    @app.tool()
    async def update_food_log(
        meal_date: str,
        log_id: str,
        servings: Optional[float] = None,
        serving_id: Optional[str] = None,
        meal_time: Optional[str] = None,
    ) -> str:
        """Change the amount, serving or time/meal of a logged food

        Use get_nutrition_daily_food_log to find the logId. Only the fields
        given change; everything else stays as logged. A new meal_time also
        moves the entry to the meal whose time window contains it (Snacks if
        none). Reads the day back to confirm and returns the entry before and
        after.

        Args:
            meal_date: Date of the logged food in YYYY-MM-DD format
            log_id: The entry's logId (32-char hex) from get_nutrition_daily_food_log
            servings: New number of servings, e.g. 1.5
            serving_id: New serving id (one of the food's servings)
            meal_time: New time in HH:MM:SS format
        """
        if servings is None and serving_id is None and meal_time is None:
            return "Give at least one of servings, serving_id or meal_time to change."
        if servings is not None and not (0 < servings <= 100):
            return "servings must be more than 0 and at most 100."
        tracker = WriteTracker("update_food_log", "Error updating food log")
        try:
            _validate_meal_datetime(meal_date, meal_time or "12:00:00")
            url = f"/nutrition-service/food/logs/{meal_date}"
            before = _find_food_log_entry(garmin_client.connectapi(url), log_id)
            if before is None:
                return json.dumps({"status": "not_found", "log_id": log_id, "meal_date": meal_date})
            meal_id = _meal_id_for_time(meal_date, meal_time) if meal_time else None
            tracker.sending()
            garmin_client.update_food_log(
                meal_date, log_id, servings=servings, serving_id=serving_id,
                meal_id=meal_id, meal_time=meal_time,
            )
            tracker.committed()
            after = None
            try:
                after = _find_food_log_entry(garmin_client.connectapi(url), log_id)
            except Exception:
                pass
            verified = after is not None and (servings is None or math.isclose(float(after.get("servingQty") or 0), servings))
            return json.dumps({
                "status": "updated" if verified else "not_verified",
                "log_id": log_id,
                "meal_date": meal_date,
                "before": _food_log_entry_summary(before),
                "after": _food_log_entry_summary(after),
            }, indent=2)
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def move_food_logs(
        from_date: str,
        to_date: str,
        log_ids: list[str],
        meal_time: Optional[str] = None,
    ) -> str:
        """Move logged foods to another day, or to another meal on the same day

        Use get_nutrition_daily_food_log to find the logIds. Without
        meal_time the entries keep their meal and time; with meal_time they go
        to the meal whose time window contains it on to_date (Snacks if none).

        Args:
            from_date: Date the foods are logged on, YYYY-MM-DD
            to_date: Date to move them to, YYYY-MM-DD (can be the same day)
            log_ids: logIds of the entries to move
            meal_time: Optional new time HH:MM:SS, which also picks the meal
        """
        if not log_ids:
            return "Give at least one log_id."
        tracker = WriteTracker("move_food_logs", "Error moving food logs")
        try:
            _validate_meal_datetime(from_date, "12:00:00")
            _validate_meal_datetime(to_date, meal_time or "12:00:00")
            if from_date == to_date and not meal_time:
                return "Same day: give meal_time to move the entries to another meal."
            day = garmin_client.connectapi(f"/nutrition-service/food/logs/{from_date}")
            missing = [i for i in log_ids if _find_food_log_entry(day, i) is None]
            if missing:
                return json.dumps({"status": "not_found", "from_date": from_date, "missing_log_ids": missing})
            meal_id = _meal_id_for_time(to_date, meal_time) if meal_time else None
            tracker.sending()
            garmin_client.move_food_logs(
                from_date, to_date, list(log_ids),
                target_meal_id=meal_id, target_meal_time=meal_time,
            )
            tracker.committed()
            return json.dumps({
                "status": "moved", "from_date": from_date, "to_date": to_date,
                "log_ids": list(log_ids), "meal_time": meal_time,
            }, indent=2)
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def copy_food_logs(
        from_date: str,
        to_dates: list[str],
        log_ids: list[str],
        meal_time: Optional[str] = None,
    ) -> str:
        """Copy logged foods to one or more other days (e.g. a repeat breakfast)

        Use get_nutrition_daily_food_log to find the logIds. The copies keep
        their meal and time unless meal_time is given, which also picks the
        meal on each target day. Not safe to repeat: every call adds copies.

        Args:
            from_date: Date the foods are logged on, YYYY-MM-DD
            to_dates: Dates to copy them to, YYYY-MM-DD
            log_ids: logIds of the entries to copy
            meal_time: Optional time HH:MM:SS for the copies
        """
        if not log_ids or not to_dates:
            return "Give at least one log_id and one target date."
        tracker = WriteTracker("copy_food_logs", "Error copying food logs")
        try:
            _validate_meal_datetime(from_date, "12:00:00")
            for d in to_dates:
                _validate_meal_datetime(d, meal_time or "12:00:00")
            day = garmin_client.connectapi(f"/nutrition-service/food/logs/{from_date}")
            missing = [i for i in log_ids if _find_food_log_entry(day, i) is None]
            if missing:
                return json.dumps({"status": "not_found", "from_date": from_date, "missing_log_ids": missing})
            meal_id = None
            if meal_time:
                meal_ids = {_meal_id_for_time(d, meal_time) for d in to_dates}
                if len(meal_ids) != 1:
                    return "meal_time falls in different meals on the target days; copy them one day at a time."
                meal_id = meal_ids.pop()
            tracker.sending()
            garmin_client.copy_food_logs(
                from_date, list(to_dates), list(log_ids),
                target_meal_id=meal_id, target_meal_time=meal_time,
            )
            tracker.committed()
            return json.dumps({
                "status": "copied", "from_date": from_date, "to_dates": list(to_dates),
                "log_ids": list(log_ids), "meal_time": meal_time,
            }, indent=2)
        except Exception as e:
            return tracker.error(e)

    # --- Custom meals (several foods logged together) ------------------------

    @app.tool()
    async def get_custom_meals(query: Optional[str] = None) -> str:
        """List saved custom meals (groups of foods logged in one go)

        Args:
            query: Optional part of the meal name to filter by
        """
        try:
            # Garmin answers 400 to a page larger than 20, so page through
            # 20 at a time as the web app does.
            meals: list = []
            while len(meals) < 200:
                page = garmin_client.get_custom_meals(query=(query or "").strip() or None, start=len(meals), limit=20)
                batch = (page or {}).get("customMeals") if isinstance(page, dict) else page
                if not batch:
                    break
                meals.extend(batch)
                if not (isinstance(page, dict) and page.get("hasMore")):
                    break
            if not meals:
                return "No custom meals found."
            return json.dumps({"customMeals": meals}, indent=2)
        except Exception as e:
            return f"Error retrieving custom meals: {str(e)}"

    @app.tool()
    async def create_custom_meal(name: str, foods: list[dict]) -> str:
        """Save several foods as one custom meal, to log together later

        Each food is {"food_id", "serving_id", "servings", "source"} with the
        ids from get_custom_foods (source "GARMIN") or search_foods (source
        "FATSECRET"). Log it with log_custom_meal. Not safe to repeat: every
        call creates another meal, so check get_custom_meals first.

        Args:
            name: Meal name, e.g. "Usual breakfast"
            foods: The foods, e.g. [{"food_id": "abc...", "serving_id": "def...", "servings": 1, "source": "GARMIN"}]
        """
        if not name or not name.strip():
            return "Give the meal a name."
        if not foods:
            return "Give at least one food."
        clean = []
        for i, f in enumerate(foods, 1):
            if not isinstance(f, dict) or not f.get("food_id") or not f.get("serving_id"):
                return f"Food {i} needs food_id and serving_id."
            servings = f.get("servings", 1)
            if not isinstance(servings, (int, float)) or isinstance(servings, bool) or servings <= 0:
                return f"Food {i}: servings must be a number above 0."
            clean.append({
                "food_id": str(f["food_id"]),
                "serving_id": str(f["serving_id"]),
                "servings": servings,
                "source": str(f.get("source") or "GARMIN").upper(),
            })
        tracker = WriteTracker("create_custom_meal", "Error creating custom meal")
        try:
            tracker.sending()
            result = garmin_client.create_custom_meal(name.strip(), clean)
            tracker.committed()
            return json.dumps({"status": "created", "name": name.strip(), "custom_meal": result}, indent=2)
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def log_custom_meal(meal_date: str, meal_time: str, custom_meal_id: str) -> str:
        """Log every food of a saved custom meal

        The meal of the day is picked from meal_time's window (Snacks if none),
        as log_custom_food does. Each food becomes its own entry that
        delete_food_log can remove. Not safe to repeat: every call logs the
        foods again.

        Args:
            meal_date: Date in YYYY-MM-DD format
            meal_time: Time in HH:MM:SS format
            custom_meal_id: Id from get_custom_meals
        """
        tracker = WriteTracker("log_custom_meal", "Error logging custom meal")
        try:
            _validate_meal_datetime(meal_date, meal_time)
            meal_id = _meal_id_for_time(meal_date, meal_time)
            tracker.sending()
            result = garmin_client.log_custom_meal(meal_date, meal_id, custom_meal_id, meal_time=meal_time)
            tracker.committed()
            return json.dumps({
                "status": "logged", "meal_date": meal_date, "meal_time": meal_time,
                "custom_meal_id": custom_meal_id, "response": result,
            }, indent=2)
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def delete_custom_meal(custom_meal_id: str, confirm: bool = False) -> str:
        """Delete a saved custom meal (foods already logged from it stay logged)

        The default call previews the meal; call again with confirm=true to
        delete it.

        Args:
            custom_meal_id: Id from get_custom_meals
            confirm: Set true to delete after reviewing the preview
        """
        tracker = WriteTracker("delete_custom_meal", "Error deleting custom meal")
        try:
            if not confirm:
                meal = garmin_client.get_custom_meal(custom_meal_id)
                if not meal:
                    return json.dumps({"status": "not_found", "custom_meal_id": custom_meal_id})
                return json.dumps({
                    "status": "needs_confirmation", "custom_meal_id": custom_meal_id, "custom_meal": meal,
                    "message": "Review this meal, then call again with confirm=true to delete it.",
                }, indent=2)
            tracker.sending()
            garmin_client.delete_custom_meal(custom_meal_id)
            tracker.committed()
            return json.dumps({"status": "deleted", "custom_meal_id": custom_meal_id}, indent=2)
        except Exception as e:
            return tracker.error(e)

    return app
