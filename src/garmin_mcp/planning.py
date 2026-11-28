"""
Calendar and training plan tools for Garmin Connect MCP Server.

Covers the calendar week view, race events, calendar notes, moving calendar
items between days, Garmin's training plan catalogue, and editing or copying
a saved workout in place (all added to garminconnect after 0.3.2). Deletes
and workout edits follow the server's preview-then-confirm pattern; every
write reports its outcome through WriteTracker.
"""
import copy
import json
from typing import Any, Dict, List, Literal, Optional

from . import workouts as _workouts
from .write_errors import WriteTracker

garmin_client = None

_WEEK_START = {"monday": 1, "sunday": 0, "saturday": 6}

# Garmin's event object identifies itself with these keys; they must not be
# overwritten by an update or the PUT targets a different event.
_EVENT_IDENTITY_KEYS = ("id", "eventId", "uuid", "eventUuid", "shareableEventUuid")


def configure(client):
    """Configure the module with the Garmin client instance"""
    global garmin_client
    garmin_client = client


def _dump(data: Any) -> str:
    return json.dumps(data, indent=2, default=str)


def _calendar_items(week: Any) -> List[Dict[str, Any]]:
    items = week.get("calendarItems") if isinstance(week, dict) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _find_item(week: Any, item_type: str, item_id: Any) -> Optional[Dict[str, Any]]:
    """Return the calendar item with this type and id from a week view."""
    for item in _calendar_items(week):
        if str(item.get("id")) == str(item_id) and item.get("itemType") == item_type:
            return item
    return None


def _event_summary(event: Any) -> Dict[str, Any]:
    if not isinstance(event, dict):
        return {}
    keys = ("id", "eventName", "title", "date", "eventType", "location", "isRace", "note")
    return {k: event[k] for k in keys if event.get(k) is not None}


def _plan_summary(plan: Any) -> Dict[str, Any]:
    if not isinstance(plan, dict):
        return {}
    keys = (
        "trainingPlanId", "name", "trainingPlanCategory", "trainingStatus",
        "startDate", "endDate", "durationInWeeks", "trainingType",
    )
    summary = {k: plan[k] for k in keys if plan.get(k) is not None}
    status = plan.get("trainingStatus")
    if isinstance(status, dict) and status.get("statusKey"):
        summary["trainingStatus"] = status["statusKey"]
    return summary


def _training_plan_details(plan_id: int) -> Dict[str, Any]:
    """Fetch a plan, trying the adaptive (Garmin Coach) endpoint if needed."""
    try:
        plan = garmin_client.get_training_plan_by_id(plan_id)
        if plan:
            return plan
    except Exception:
        pass
    return garmin_client.get_adaptive_training_plan_by_id(plan_id) or {}


def register_tools(app):
    """Register the calendar and training plan tools with the MCP server app"""

    # --- Calendar ---------------------------------------------------------

    @app.tool()
    async def get_calendar_week(
        date: Optional[str] = None,
        week_starts_on: Literal["monday", "sunday", "saturday"] = "monday",
    ) -> str:
        """Get everything on the Garmin calendar for the week containing a date.

        Returns workouts, races, notes, activities and other items, each with
        its itemType and id (the values move_calendar_item and the note tools
        need).

        Args:
            date: Any date in the week, YYYY-MM-DD (default today)
            week_starts_on: monday, sunday or saturday
        """
        try:
            data = garmin_client.get_calendar_week(date, _WEEK_START[week_starts_on])
            if not data:
                return "No calendar data found for that week."
            return _dump(data)
        except Exception as e:
            return f"Error retrieving calendar week: {str(e)}"

    @app.tool()
    async def get_calendar_event(event_id: int) -> str:
        """Get the full details of one race or goal event on the calendar.

        Find event IDs with get_calendar_week.

        Args:
            event_id: Calendar event ID
        """
        try:
            data = garmin_client.get_calendar_event(event_id)
            if not data:
                return f"No calendar event found with ID {event_id}."
            return _dump(data)
        except Exception as e:
            return f"Error retrieving calendar event: {str(e)}"

    @app.tool()
    async def update_calendar_event(event_id: int, changes: Dict[str, Any]) -> str:
        """Change fields on an existing race or goal event.

        Fetches the event, applies the changes to its top-level fields, and
        saves the whole event back, so fields you don't mention are kept. Use
        get_calendar_event first to see the field names (e.g. eventName, date,
        note). The event's own ID fields can't be changed.

        Args:
            event_id: Calendar event ID
            changes: Top-level fields to change, e.g. {"eventName": "Arran Ultra"}
        """
        tracker = WriteTracker("update_calendar_event", "Error updating calendar event")
        try:
            if not isinstance(changes, dict) or not changes:
                return "Error updating calendar event: changes must be a non-empty object."
            blocked = sorted(k for k in changes if k in _EVENT_IDENTITY_KEYS)
            if blocked:
                return (
                    "Error updating calendar event: these ID fields can't be changed: "
                    + ", ".join(blocked)
                )
            current = garmin_client.get_calendar_event(event_id)
            if not isinstance(current, dict) or not current:
                return f"No calendar event found with ID {event_id}."
            updated = {**current, **changes}
            tracker.sending()
            garmin_client.update_calendar_event(event_id, updated)
            tracker.committed()
            return _dump({
                "status": "success",
                "event_id": event_id,
                "before": _event_summary(current),
                "after": _event_summary(updated),
                "changed_fields": sorted(changes),
            })
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def delete_calendar_event(event_id: int, confirm: bool = False) -> str:
        """Delete a race or goal event from the Garmin calendar.

        This cannot be undone. Call once with confirm=false (the default) to
        preview the event, then again with confirm=true to delete it.

        Args:
            event_id: Calendar event ID
            confirm: Must be true to actually delete. Default false returns a preview.
        """
        tracker = WriteTracker("delete_calendar_event", "Error deleting calendar event")
        try:
            event = garmin_client.get_calendar_event(event_id)
            if not isinstance(event, dict) or not event:
                return _dump({"status": "not_found", "event_id": event_id})
            if not confirm:
                return _dump({
                    "status": "needs_confirmation",
                    "event": _event_summary(event),
                    "message": (
                        "This permanently deletes the event from the Garmin calendar "
                        "and cannot be undone. Call again with confirm=true to proceed."
                    ),
                })
            tracker.sending()
            garmin_client.delete_calendar_event(event_id)
            tracker.committed()
            return _dump({
                "status": "success",
                "event_id": event_id,
                "event": _event_summary(event),
                "message": f"Calendar event {event_id} deleted.",
            })
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def create_calendar_note(date: str, name: str, content: str = "") -> str:
        """Add a note to a day on the Garmin calendar.

        Args:
            date: Date in YYYY-MM-DD format
            name: Note title
            content: Note text
        """
        tracker = WriteTracker("create_calendar_note", "Error creating calendar note")
        try:
            tracker.sending()
            note = garmin_client.create_calendar_note(date, name, content)
            tracker.committed()
            return _dump({"status": "success", "note": note})
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def update_calendar_note(
        note_id: int, date: str, name: str, content: str = ""
    ) -> str:
        """Replace a calendar note's date, title and text.

        All three are written, so pass the current values for anything that
        should stay the same (get_calendar_week shows them).

        Args:
            note_id: Calendar note ID
            date: Date in YYYY-MM-DD format (the note moves here)
            name: Note title
            content: Note text
        """
        tracker = WriteTracker("update_calendar_note", "Error updating calendar note")
        try:
            tracker.sending()
            garmin_client.update_calendar_note(note_id, date, name, content)
            tracker.committed()
            return _dump({
                "status": "success",
                "note_id": note_id,
                "note": {"date": date, "name": name, "content": content},
            })
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def delete_calendar_note(note_id: int, date: str, confirm: bool = False) -> str:
        """Delete a note from the Garmin calendar.

        This cannot be undone. Call once with confirm=false (the default) to
        preview the note, then again with confirm=true to delete it.

        Args:
            note_id: Calendar note ID
            date: The date the note is on, YYYY-MM-DD (used to find it for the preview)
            confirm: Must be true to actually delete. Default false returns a preview.
        """
        tracker = WriteTracker("delete_calendar_note", "Error deleting calendar note")
        try:
            note = _find_item(garmin_client.get_calendar_week(date), "note", note_id)
            if not confirm:
                result = {
                    "status": "needs_confirmation",
                    "note_id": note_id,
                    "message": (
                        "This permanently deletes the note and cannot be undone. "
                        "Call again with confirm=true to proceed."
                    ),
                }
                if note:
                    result["note"] = note
                else:
                    result["warning"] = f"No note {note_id} was found in the week of {date}."
                return _dump(result)
            tracker.sending()
            garmin_client.delete_calendar_note(note_id)
            tracker.committed()
            return _dump({
                "status": "success",
                "note_id": note_id,
                "message": f"Calendar note {note_id} deleted.",
            })
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def move_calendar_item(
        item_type: str, item_id: int, current_date: str, new_date: str
    ) -> str:
        """Move a calendar item (workout, note, event...) to another day.

        Finds the item in the week of current_date, then moves it. Get
        item_type and item_id from get_calendar_week.

        Args:
            item_type: The item's itemType, e.g. workout or note
            item_id: The item's id
            current_date: The date the item is on now, YYYY-MM-DD
            new_date: The date to move it to, YYYY-MM-DD
        """
        tracker = WriteTracker("move_calendar_item", "Error moving calendar item")
        try:
            item = _find_item(garmin_client.get_calendar_week(current_date), item_type, item_id)
            if item is None:
                return _dump({
                    "status": "not_found",
                    "message": (
                        f"No {item_type} with id {item_id} in the week of {current_date}. "
                        "Check get_calendar_week for the right date, type and id."
                    ),
                })
            tracker.sending()
            garmin_client.move_calendar_item(item_type, item_id, new_date, item)
            tracker.committed()
            return _dump({
                "status": "success",
                "item_type": item_type,
                "item_id": item_id,
                "from": item.get("date") or current_date,
                "to": new_date,
                "title": item.get("title"),
            })
        except Exception as e:
            return tracker.error(e)

    # --- Training plans ---------------------------------------------------

    @app.tool()
    async def search_training_plans(start: int = 1, limit: int = 20) -> str:
        """Browse Garmin's catalogue of training plans (running, cycling, strength...).

        Each plan has a trainingPlanId to pass to get_training_plan or
        schedule_training_plan.

        Args:
            start: Result to start from (1 = first)
            limit: Number of plans to return
        """
        try:
            data = garmin_client.search_training_plans(start=start, limit=limit)
            if not data:
                return "No training plans found."
            return _dump(data)
        except Exception as e:
            return f"Error searching training plans: {str(e)}"

    @app.tool()
    async def get_active_training_plans(date: Optional[str] = None) -> str:
        """Get the training plans active on a date.

        Args:
            date: Date in YYYY-MM-DD format (default today)
        """
        try:
            data = garmin_client.get_active_training_plans(date)
            plans = data.get("trainingPlanList") if isinstance(data, dict) else data
            if not plans:
                return "No active training plans."
            return _dump(data)
        except Exception as e:
            return f"Error retrieving active training plans: {str(e)}"

    @app.tool()
    async def get_training_plan(plan_id: int) -> str:
        """Get the details of one training plan, including Garmin Coach plans.

        Args:
            plan_id: Training plan ID
        """
        try:
            data = _training_plan_details(plan_id)
            if not data:
                return f"No training plan found with ID {plan_id}."
            return _dump(data)
        except Exception as e:
            return f"Error retrieving training plan: {str(e)}"

    @app.tool()
    async def get_training_plan_tasks(plan_id: int) -> str:
        """Get the workouts (tasks) that make up a training plan.

        Args:
            plan_id: Training plan ID
        """
        try:
            data = garmin_client.get_training_plan_tasks(plan_id)
            if not data:
                return f"No tasks found for training plan {plan_id}."
            return _dump(data)
        except Exception as e:
            return f"Error retrieving training plan tasks: {str(e)}"

    @app.tool()
    async def schedule_training_plan(plan_id: int, start_date: str) -> str:
        """Add a training plan from the catalogue to the calendar.

        Its workouts are scheduled from start_date onwards. Use
        search_training_plans to find a plan, and delete_training_plan to
        remove it again.

        Args:
            plan_id: Training plan ID from search_training_plans
            start_date: First day of the plan, YYYY-MM-DD
        """
        tracker = WriteTracker("schedule_training_plan", "Error scheduling training plan")
        try:
            tracker.sending()
            result = garmin_client.schedule_training_plan(plan_id, start_date)
            tracker.committed()
            return _dump({
                "status": "success",
                "plan_id": plan_id,
                "start_date": start_date,
                "result": result,
            })
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def delete_training_plan(plan_id: int, confirm: bool = False) -> str:
        """Remove a training plan and its scheduled workouts from the calendar.

        This cannot be undone. Call once with confirm=false (the default) to
        preview the plan, then again with confirm=true to remove it.

        Args:
            plan_id: Training plan ID (from get_active_training_plans)
            confirm: Must be true to actually remove. Default false returns a preview.
        """
        tracker = WriteTracker("delete_training_plan", "Error removing training plan")
        try:
            plan = _training_plan_details(plan_id)
            if not plan:
                return _dump({"status": "not_found", "plan_id": plan_id})
            if not confirm:
                return _dump({
                    "status": "needs_confirmation",
                    "plan": _plan_summary(plan),
                    "message": (
                        "This removes the plan and its scheduled workouts from the "
                        "Garmin calendar and cannot be undone. Call again with "
                        "confirm=true to proceed."
                    ),
                })
            tracker.sending()
            garmin_client.delete_training_plan(plan_id)
            tracker.committed()
            return _dump({
                "status": "success",
                "plan_id": plan_id,
                "plan": _plan_summary(plan),
                "message": f"Training plan {plan_id} removed.",
            })
        except Exception as e:
            return tracker.error(e)

    # --- Workout library --------------------------------------------------

    @app.tool()
    async def update_workout(
        workout_id: int, workout_data: Dict[str, Any], confirm: bool = False
    ) -> str:
        """Edit a saved workout in place, keeping its ID and the days it's scheduled on.

        Garmin replaces the whole workout, so workout_data must be the complete
        workout: fetch it with get_workout_by_id(workout_id, raw=true), change
        what you need (for a strength exercise: weightValue, endConditionValue
        for reps, exerciseName; or add and remove steps), and pass the whole
        thing back. Steps follow the same rules as upload_workout.

        Call once with confirm=false (the default) to see the current and new
        versions side by side, then again with confirm=true to save.

        Args:
            workout_id: ID of the workout to edit (from get_workouts)
            workout_data: The complete edited workout
            confirm: Must be true to save. Default false returns a before/after preview.
        """
        tracker = WriteTracker("update_workout", "Error updating workout")
        try:
            if not isinstance(workout_data, dict) or not workout_data.get("workoutSegments"):
                return (
                    "Error updating workout: workout_data must be the complete workout, "
                    "including workoutSegments. Get it with "
                    "get_workout_by_id(workout_id, raw=true)."
                )
            current = garmin_client.get_workout_by_id(workout_id)
            if not isinstance(current, dict) or not current:
                return _dump({"status": "not_found", "workout_id": workout_id})

            edited = copy.deepcopy(workout_data)
            edited["workoutId"] = workout_id
            _workouts._normalize_workout_steps(edited)
            _workouts._validate_end_condition_steps(edited)
            _workouts._validate_target_type_steps(edited)

            before = _workouts._curate_workout_details(current)
            after = _workouts._curate_workout_details(edited)
            if not confirm:
                return _dump({
                    "status": "needs_confirmation",
                    "workout_id": workout_id,
                    "before": before,
                    "after": after,
                    "message": (
                        "This replaces the saved workout. Scheduled copies on the "
                        "calendar keep pointing at it. Call again with confirm=true to save."
                    ),
                })
            tracker.sending()
            garmin_client.update_workout(workout_id, edited)
            tracker.committed()
            return _dump({
                "status": "success",
                "workout_id": workout_id,
                "workout": after,
                "message": f"Workout {workout_id} updated.",
            })
        except Exception as e:
            return tracker.error(e)

    @app.tool()
    async def copy_workout(workout_id: int, name: str) -> str:
        """Duplicate a saved workout under a new name.

        Handy before editing, or to make a variation (e.g. a heavier week)
        without touching the original.

        Args:
            workout_id: ID of the workout to copy (from get_workouts)
            name: Name for the copy
        """
        tracker = WriteTracker("copy_workout", "Error copying workout")
        try:
            tracker.sending()
            result = garmin_client.copy_workout(workout_id, name)
            tracker.committed()
            copied = result if isinstance(result, dict) else {}
            return _dump({
                "status": "success",
                "source_workout_id": workout_id,
                "workout_id": copied.get("workoutId"),
                "name": copied.get("workoutName") or name,
            })
        except Exception as e:
            return tracker.error(e)

    return app
