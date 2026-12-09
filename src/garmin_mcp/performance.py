"""
Strength, running and recovery metrics for Garmin Connect MCP Server.

These tools wrap endpoints that garminconnect added between 0.3.2 and 0.3.20:
one-rep-max estimates, running economy, the stamina curve, fastest splits,
PacePro pace bands, and date-range versions of training readiness and
heat/altitude acclimation. Responses are passed through as JSON.
"""
import json
from typing import Any, Literal, Optional

garmin_client = None


def configure(client):
    """Configure the module with the Garmin client instance"""
    global garmin_client
    garmin_client = client


def _dump(data: Any) -> str:
    return json.dumps(data, indent=2, default=str)


def register_tools(app):
    """Register the performance metric tools with the MCP server app"""

    @app.tool()
    async def get_one_rep_max(
        date: Optional[str] = None, exercise_type: Optional[str] = None
    ) -> str:
        """Get current estimated one-rep-max (1RM) values from strength training.

        Garmin estimates a 1RM per exercise from logged strength sets. Leave
        exercise_type empty to list every exercise with an estimate; each entry
        carries the exercise key to pass to get_one_rep_max_history.

        Args:
            date: Date in YYYY-MM-DD format (default today)
            exercise_type: Garmin exercise key, e.g. BENCH_PRESS (default all)
        """
        try:
            data = garmin_client.get_one_rep_max(date, exercise_type)
            if not data:
                return "No one-rep-max estimates found."
            return _dump(data)
        except Exception as e:
            return f"Error retrieving one-rep-max estimates: {str(e)}"

    @app.tool()
    async def get_one_rep_max_history(
        exercise_type: str,
        start_date: str,
        end_date: str,
        aggregation: Literal["daily", "monthly"] = "daily",
    ) -> str:
        """Get the history of Garmin's one-rep-max estimate for one exercise.

        Use get_one_rep_max first to find the exercise key.

        Args:
            exercise_type: Garmin exercise key, e.g. BENCH_PRESS
            start_date: Start date in YYYY-MM-DD format
            end_date: End date in YYYY-MM-DD format
            aggregation: daily or monthly
        """
        try:
            data = garmin_client.get_one_rep_max_history(
                exercise_type, start_date, end_date, aggregation
            )
            if not data:
                return (
                    f"No one-rep-max history for {exercise_type} "
                    f"between {start_date} and {end_date}."
                )
            return _dump(data)
        except Exception as e:
            return f"Error retrieving one-rep-max history: {str(e)}"

    @app.tool()
    async def get_strength_benchmarks() -> str:
        """Get Garmin's strength benchmark exercises.

        These are the exercises Garmin uses for one-rep-max based targets in
        strength workouts.
        """
        try:
            data = garmin_client.get_strength_benchmarks()
            if not data:
                return "No strength benchmarks found."
            return _dump(data)
        except Exception as e:
            return f"Error retrieving strength benchmarks: {str(e)}"

    @app.tool()
    async def get_running_economy(date: Optional[str] = None) -> str:
        """Get the latest Running Economy score.

        Running Economy needs a compatible watch and heart-rate strap; accounts
        without one get no data.

        Args:
            date: Date in YYYY-MM-DD format (default today)
        """
        try:
            data = garmin_client.get_running_economy(date)
            if not data:
                return "No running economy data found."
            return _dump(data)
        except Exception as e:
            return f"Error retrieving running economy: {str(e)}"

    @app.tool()
    async def get_running_economy_range(
        start_date: str,
        end_date: str,
        aggregation: Literal["daily", "weekly"] = "daily",
    ) -> str:
        """Get Running Economy history between two dates.

        Args:
            start_date: Start date in YYYY-MM-DD format
            end_date: End date in YYYY-MM-DD format
            aggregation: daily or weekly
        """
        try:
            data = garmin_client.get_running_economy_range(
                start_date, end_date, aggregation
            )
            if not data:
                return (
                    f"No running economy data between {start_date} and {end_date}."
                )
            return _dump(data)
        except Exception as e:
            return f"Error retrieving running economy history: {str(e)}"

    @app.tool()
    async def get_stamina_curve(
        date: Optional[str] = None,
        sport_type: Literal["running", "cycling"] = "running",
    ) -> str:
        """Get the latest stamina curve: how long each effort level can be held.

        Args:
            date: Date in YYYY-MM-DD format (default today)
            sport_type: running or cycling
        """
        try:
            data = garmin_client.get_stamina_curve(date, sport_type)
            if not data:
                return f"No {sport_type} stamina curve found."
            return _dump(data)
        except Exception as e:
            return f"Error retrieving stamina curve: {str(e)}"

    @app.tool()
    async def get_fastest_splits(
        start_date: str,
        end_date: str,
        activity_type: str = "running",
        number_of_bests: int = 10,
    ) -> str:
        """Get the fastest times per standard distance between two dates.

        Garmin's best-efforts list (e.g. fastest 1 km, 5 km, 10 km), with the
        activity each one came from.

        Args:
            start_date: Start date in YYYY-MM-DD format
            end_date: End date in YYYY-MM-DD format
            activity_type: Garmin activity type key, e.g. running or cycling
            number_of_bests: How many of the best efforts to return per distance
        """
        try:
            data = garmin_client.get_fastest_splits(
                start_date, end_date, activity_type, number_of_bests
            )
            if not data:
                return (
                    f"No fastest splits for {activity_type} "
                    f"between {start_date} and {end_date}."
                )
            return _dump(data)
        except Exception as e:
            return f"Error retrieving fastest splits: {str(e)}"

    @app.tool()
    async def get_pace_bands() -> str:
        """Get the PacePro pace bands saved in Garmin Connect."""
        try:
            data = garmin_client.get_pace_bands()
            if not data:
                return "No pace bands found."
            return _dump(data)
        except Exception as e:
            return f"Error retrieving pace bands: {str(e)}"

    @app.tool()
    async def get_training_readiness_range(start_date: str, end_date: str) -> str:
        """Get training readiness for every day between two dates in one call.

        A day can have several entries because Garmin recalculates readiness
        during the day; inputContext says which recalculation each one is.

        Args:
            start_date: Start date in YYYY-MM-DD format
            end_date: End date in YYYY-MM-DD format
        """
        try:
            data = garmin_client.get_training_readiness_range(start_date, end_date)
            if not data:
                return (
                    f"No training readiness data between {start_date} and {end_date}."
                )
            return _dump(data)
        except Exception as e:
            return f"Error retrieving training readiness range: {str(e)}"

    @app.tool()
    async def get_acclimation_range(
        start_date: str,
        end_date: str,
        aggregation: Literal["daily", "weekly", "monthly"] = "daily",
    ) -> str:
        """Get heat and altitude acclimation history between two dates.

        For a single day's acclimation status use get_acclimation.

        Args:
            start_date: Start date in YYYY-MM-DD format
            end_date: End date in YYYY-MM-DD format
            aggregation: daily, weekly or monthly
        """
        try:
            data = garmin_client.get_heat_altitude_acclimation_range(
                start_date, end_date, aggregation
            )
            if not data:
                return (
                    f"No acclimation data between {start_date} and {end_date}. Garmin "
                    "populates this only after outdoor activities in heat or at altitude."
                )
            return _dump(data)
        except Exception as e:
            return f"Error retrieving acclimation history: {str(e)}"

    @app.tool()
    async def get_exercise_stats(
        start_date: str,
        end_date: str,
        aggregation: str = "daily",
        activity_type: str = "strength_training",
    ) -> str:
        """Get strength training totals per exercise between two dates

        For each day (or month) with data: every exercise's category and
        sub-category (e.g. BENCH_PRESS / BARBELL_BENCH_PRESS), total sets,
        total reps, total volume (weight x reps), max weight and time. Useful
        for tracking progressive overload.

        Args:
            start_date: Start date in YYYY-MM-DD format
            end_date: End date in YYYY-MM-DD format
            aggregation: daily or monthly
            activity_type: Activity type key, e.g. strength_training or hiit
        """
        if aggregation not in ("daily", "monthly"):
            return "aggregation must be daily or monthly."
        try:
            data = garmin_client.get_exercise_stats(
                start_date, end_date, aggregation=aggregation, activity_type=activity_type
            )
            if not data:
                return f"No {activity_type} exercise data between {start_date} and {end_date}."
            return _dump(data)
        except Exception as e:
            return f"Error retrieving exercise stats: {str(e)}"

    return app
