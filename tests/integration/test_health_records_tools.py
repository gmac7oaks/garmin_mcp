"""
Integration tests for the health_records module MCP tools (naps, Health
Snapshots, ECG and lifetime totals), with a mocked Garmin client.
"""
import json

import pytest
from mcp.server.fastmcp import FastMCP

from garmin_mcp import health_records


@pytest.fixture
def app_with_health_records(mock_garmin_client):
    health_records.configure(mock_garmin_client)
    app = FastMCP("Test Health Records")
    return health_records.register_tools(app)


def _text(result):
    return result[0][0].text


CASES = [
    ("get_naps", {"date": "2026-11-28"}, "get_naps", ("2026-11-28",)),
    ("get_health_snapshots", {"date": "2026-11-28"}, "get_health_snapshots", ("2026-11-28",)),
    (
        "get_health_snapshots_range",
        {"start_date": "2026-11-01", "end_date": "2026-11-28"},
        "get_health_snapshots_range",
        ("2026-11-01", "2026-11-28"),
    ),
    (
        "get_health_snapshot",
        {"date": "2026-11-28", "snapshot_uuid": "abc-123"},
        "get_health_snapshot",
        ("2026-11-28", "abc-123"),
    ),
    (
        "get_ecg_recordings",
        {"start_date": "2026-01-01"},
        "get_ecg_list",
        ("2026-01-01", None, 20, None),
    ),
    (
        "get_ecg_recordings",
        {"start_date": "2026-01-01", "end_date": "2026-11-28", "page_size": 5, "page": "tok"},
        "get_ecg_list",
        ("2026-01-01", "2026-11-28", 5, "tok"),
    ),
    (
        "get_ecg_daily",
        {"start_date": "2026-11-01", "end_date": "2026-11-28"},
        "get_ecg_daily",
        ("2026-11-01", "2026-11-28"),
    ),
    ("get_ecg", {"ecg_id": "e1"}, "get_ecg", ("e1",)),
    ("get_lifetime_totals", {}, "get_lifetime_totals", ()),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, args, method, expected", CASES)
async def test_tool_passes_arguments_and_returns_data(
    app_with_health_records, mock_garmin_client, tool, args, method, expected
):
    getattr(mock_garmin_client, method).return_value = {"totalDistance": 1234}

    result = await app_with_health_records.call_tool(tool, args)

    getattr(mock_garmin_client, method).assert_called_once_with(*expected)
    assert json.loads(_text(result)) == {"totalDistance": 1234}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, args, method, expected", CASES)
async def test_tool_reports_empty_data(
    app_with_health_records, mock_garmin_client, tool, args, method, expected
):
    getattr(mock_garmin_client, method).return_value = {}

    text = _text(await app_with_health_records.call_tool(tool, args))

    assert text.startswith("No ")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, args, method, expected", CASES)
async def test_tool_reports_errors(
    app_with_health_records, mock_garmin_client, tool, args, method, expected
):
    getattr(mock_garmin_client, method).side_effect = Exception("API Error")

    text = _text(await app_with_health_records.call_tool(tool, args))

    assert text.startswith("Error")
    assert "API Error" in text


def _recording():
    return {
        "id": "e1",
        "rhythmClassification": "SINUS_RHYTHM",
        "averageHeartRate": 58,
        "samples": {"leadI": list(range(1500))},
        "notes": ["felt fine"],
    }


@pytest.mark.asyncio
async def test_get_ecg_summarises_the_waveform_by_default(
    app_with_health_records, mock_garmin_client
):
    mock_garmin_client.get_ecg.return_value = _recording()

    data = json.loads(_text(await app_with_health_records.call_tool("get_ecg", {"ecg_id": "e1"})))

    assert data["rhythmClassification"] == "SINUS_RHYTHM"
    assert data["samples"]["leadI"] == {"omitted_samples": 1500, "first": [0, 1, 2, 3, 4]}
    assert data["notes"] == ["felt fine"]


@pytest.mark.asyncio
async def test_get_ecg_returns_every_sample_when_asked(
    app_with_health_records, mock_garmin_client
):
    mock_garmin_client.get_ecg.return_value = _recording()

    data = json.loads(_text(await app_with_health_records.call_tool(
        "get_ecg", {"ecg_id": "e1", "include_waveform": True}
    )))

    assert len(data["samples"]["leadI"]) == 1500


def test_summarise_keeps_short_and_nested_lists():
    value = {"a": [1, 2, 3], "b": [{"x": i} for i in range(300)]}

    assert health_records._summarise_long_lists(value) == value
