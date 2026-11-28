"""
Integration tests for the performance module MCP tools (garminconnect 0.3.20
strength, running and recovery endpoints), with a mocked Garmin client.
"""
import json

import pytest
from mcp.server.fastmcp import FastMCP

from garmin_mcp import performance


@pytest.fixture
def app_with_performance(mock_garmin_client):
    performance.configure(mock_garmin_client)
    app = FastMCP("Test Performance")
    return performance.register_tools(app)


def _text(result):
    return result[0][0].text


# (tool, arguments, client method, expected positional args)
CASES = [
    ("get_one_rep_max", {}, "get_one_rep_max", (None, None)),
    (
        "get_one_rep_max",
        {"date": "2026-11-20", "exercise_type": "BENCH_PRESS"},
        "get_one_rep_max",
        ("2026-11-20", "BENCH_PRESS"),
    ),
    (
        "get_one_rep_max_history",
        {"exercise_type": "BENCH_PRESS", "start_date": "2026-09-01", "end_date": "2026-11-28"},
        "get_one_rep_max_history",
        ("BENCH_PRESS", "2026-09-01", "2026-11-28", "daily"),
    ),
    (
        "get_one_rep_max_history",
        {
            "exercise_type": "SQUAT",
            "start_date": "2026-01-01",
            "end_date": "2026-11-28",
            "aggregation": "monthly",
        },
        "get_one_rep_max_history",
        ("SQUAT", "2026-01-01", "2026-11-28", "monthly"),
    ),
    ("get_strength_benchmarks", {}, "get_strength_benchmarks", ()),
    ("get_running_economy", {"date": "2026-11-28"}, "get_running_economy", ("2026-11-28",)),
    (
        "get_running_economy_range",
        {"start_date": "2026-10-01", "end_date": "2026-11-28", "aggregation": "weekly"},
        "get_running_economy_range",
        ("2026-10-01", "2026-11-28", "weekly"),
    ),
    ("get_stamina_curve", {}, "get_stamina_curve", (None, "running")),
    (
        "get_stamina_curve",
        {"date": "2026-11-28", "sport_type": "cycling"},
        "get_stamina_curve",
        ("2026-11-28", "cycling"),
    ),
    (
        "get_fastest_splits",
        {"start_date": "2026-01-01", "end_date": "2026-11-28"},
        "get_fastest_splits",
        ("2026-01-01", "2026-11-28", "running", 10),
    ),
    ("get_pace_bands", {}, "get_pace_bands", ()),
    (
        "get_training_readiness_range",
        {"start_date": "2026-11-21", "end_date": "2026-11-28"},
        "get_training_readiness_range",
        ("2026-11-21", "2026-11-28"),
    ),
    (
        "get_acclimation_range",
        {"start_date": "2026-06-01", "end_date": "2026-08-31", "aggregation": "weekly"},
        "get_heat_altitude_acclimation_range",
        ("2026-06-01", "2026-08-31", "weekly"),
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, args, method, expected", CASES)
async def test_tool_passes_arguments_and_returns_data(
    app_with_performance, mock_garmin_client, tool, args, method, expected
):
    getattr(mock_garmin_client, method).return_value = [{"value": 42, "calendarDate": "2026-11-28"}]

    result = await app_with_performance.call_tool(tool, args)

    getattr(mock_garmin_client, method).assert_called_once_with(*expected)
    assert json.loads(_text(result)) == [{"value": 42, "calendarDate": "2026-11-28"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, args, method, expected", CASES)
async def test_tool_reports_empty_data(
    app_with_performance, mock_garmin_client, tool, args, method, expected
):
    getattr(mock_garmin_client, method).return_value = []

    text = _text(await app_with_performance.call_tool(tool, args))

    assert text.startswith("No ")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, args, method, expected", CASES)
async def test_tool_reports_errors(
    app_with_performance, mock_garmin_client, tool, args, method, expected
):
    getattr(mock_garmin_client, method).side_effect = Exception("API Error")

    text = _text(await app_with_performance.call_tool(tool, args))

    assert text.startswith("Error")
    assert "API Error" in text


@pytest.mark.asyncio
async def test_acclimation_range_explains_missing_data(app_with_performance, mock_garmin_client):
    mock_garmin_client.get_heat_altitude_acclimation_range.return_value = []

    text = _text(await app_with_performance.call_tool(
        "get_acclimation_range", {"start_date": "2026-01-01", "end_date": "2026-01-31"}
    ))

    assert "heat or at altitude" in text
