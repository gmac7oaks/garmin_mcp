"""
Naps, Health Snapshots, ECG recordings and lifetime totals for Garmin Connect
MCP Server (endpoints added to garminconnect after 0.3.2). Responses are
passed through as JSON; ECG waveforms are summarised unless asked for.
"""
import json
from typing import Any, Optional

garmin_client = None

# An ECG recording carries thousands of waveform samples; keep a few so the
# shape is visible without flooding the context.
_LONG_LIST = 200
_SAMPLE = 5


def configure(client):
    """Configure the module with the Garmin client instance"""
    global garmin_client
    garmin_client = client


def _dump(data: Any) -> str:
    return json.dumps(data, indent=2, default=str)


def _summarise_long_lists(value: Any) -> Any:
    """Replace long lists of plain values with a count and the first few."""
    if isinstance(value, dict):
        return {k: _summarise_long_lists(v) for k, v in value.items()}
    if isinstance(value, list):
        if len(value) > _LONG_LIST and all(
            not isinstance(v, (dict, list)) for v in value[:_LONG_LIST]
        ):
            return {"omitted_samples": len(value), "first": value[:_SAMPLE]}
        return [_summarise_long_lists(v) for v in value]
    return value


def register_tools(app):
    """Register the health record tools with the MCP server app"""

    @app.tool()
    async def get_naps(date: str) -> str:
        """Get naps recorded on a day.

        Args:
            date: Date in YYYY-MM-DD format
        """
        try:
            data = garmin_client.get_naps(date)
            if not data:
                return f"No naps recorded on {date}."
            return _dump(data)
        except Exception as e:
            return f"Error retrieving naps: {str(e)}"

    @app.tool()
    async def get_health_snapshots(date: str) -> str:
        """Get Health Snapshot sessions recorded on a day.

        A Health Snapshot is a two-minute reading started on the watch (heart
        rate, HRV, respiration, stress, SpO2). Each entry has the uuid
        get_health_snapshot needs.

        Args:
            date: Date in YYYY-MM-DD format
        """
        try:
            data = garmin_client.get_health_snapshots(date)
            if not data:
                return f"No Health Snapshots recorded on {date}."
            return _dump(data)
        except Exception as e:
            return f"Error retrieving Health Snapshots: {str(e)}"

    @app.tool()
    async def get_health_snapshots_range(start_date: str, end_date: str) -> str:
        """Get Health Snapshot sessions recorded between two dates.

        Args:
            start_date: Start date in YYYY-MM-DD format
            end_date: End date in YYYY-MM-DD format
        """
        try:
            data = garmin_client.get_health_snapshots_range(start_date, end_date)
            if not data:
                return f"No Health Snapshots between {start_date} and {end_date}."
            return _dump(data)
        except Exception as e:
            return f"Error retrieving Health Snapshots: {str(e)}"

    @app.tool()
    async def get_health_snapshot(date: str, snapshot_uuid: str) -> str:
        """Get the summary of one Health Snapshot session.

        Args:
            date: Date of the snapshot, YYYY-MM-DD
            snapshot_uuid: The snapshot's uuid from get_health_snapshots
        """
        try:
            data = garmin_client.get_health_snapshot(date, snapshot_uuid)
            if not data:
                return f"No Health Snapshot {snapshot_uuid} found on {date}."
            return _dump(data)
        except Exception as e:
            return f"Error retrieving Health Snapshot: {str(e)}"

    @app.tool()
    async def get_ecg_recordings(
        start_date: str,
        end_date: Optional[str] = None,
        page_size: int = 20,
        page: Optional[str] = None,
    ) -> str:
        """List ECG recordings taken with the Garmin ECG app.

        Only watches with the ECG feature record these. Results come a page at
        a time; pass the page token from a response to get the next page.

        Args:
            start_date: Earliest date, YYYY-MM-DD
            end_date: Latest date, YYYY-MM-DD (default today)
            page_size: Recordings per page
            page: Page token from a previous call
        """
        try:
            data = garmin_client.get_ecg_list(start_date, end_date, page_size, page)
            if not data:
                return "No ECG recordings found."
            return _dump(data)
        except Exception as e:
            return f"Error retrieving ECG recordings: {str(e)}"

    @app.tool()
    async def get_ecg_daily(start_date: str, end_date: str) -> str:
        """Get ECG recordings grouped by day between two dates.

        Args:
            start_date: Start date in YYYY-MM-DD format
            end_date: End date in YYYY-MM-DD format
        """
        try:
            data = garmin_client.get_ecg_daily(start_date, end_date)
            if not data:
                return f"No ECG recordings between {start_date} and {end_date}."
            return _dump(data)
        except Exception as e:
            return f"Error retrieving daily ECG recordings: {str(e)}"

    @app.tool()
    async def get_ecg(ecg_id: str, include_waveform: bool = False) -> str:
        """Get one ECG recording: rhythm classification, heart rate and notes.

        The raw waveform has thousands of samples, so it is summarised unless
        include_waveform is true.

        Args:
            ecg_id: Recording ID from get_ecg_recordings
            include_waveform: Return every waveform sample
        """
        try:
            data = garmin_client.get_ecg(ecg_id)
            if not data:
                return f"No ECG recording found with ID {ecg_id}."
            return _dump(data if include_waveform else _summarise_long_lists(data))
        except Exception as e:
            return f"Error retrieving ECG recording: {str(e)}"

    @app.tool()
    async def get_lifetime_totals() -> str:
        """Get lifetime totals: distance, steps, calories, active days and more."""
        try:
            data = garmin_client.get_lifetime_totals()
            if not data:
                return "No lifetime totals found."
            return _dump(data)
        except Exception as e:
            return f"Error retrieving lifetime totals: {str(e)}"

    return app
