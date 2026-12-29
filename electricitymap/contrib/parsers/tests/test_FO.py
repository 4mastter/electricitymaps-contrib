import json
from datetime import UTC, datetime, timedelta
from importlib import resources

import pytest
from freezegun import freeze_time
from requests_mock import GET
from syrupy.extensions.single_file import SingleFileAmberSnapshotExtension

from electricitymap.contrib.parsers.FO import fetch_production
from electricitymap.contrib.parsers.lib.exceptions import ParserException
from electricitymap.contrib.types import ZoneKey

HISTORICAL_URL = "https://www.sev.fo/api/elproduction/search"
LIVE_URL = "https://www.sev.fo/api/realtimemap/now"


def _load(name: str):
    return json.loads(
        resources.files("electricitymap.contrib.parsers.tests.mocks.FO")
        .joinpath(f"{name}.json")
        .read_text(encoding="utf-8")
    )


def _mock_historical(requests_mock, *starts: str):
    """Serves recorded responses for a window of 48 hours.

    The window is split at the given UTC times. The responses by power plant only keep the
    plants in Suðuroy and Sund.
    """
    end = datetime.strptime(starts[0], "%Y%m%d%H%M%S") + timedelta(days=2)
    ends = [*starts[1:], end.strftime("%Y%m%d%H%M%S")]
    requests_mock.register_uri(
        GET,
        f"{HISTORICAL_URL}?group=motivepower&from={starts[0]}&to={ends[-1]}",
        json=_load(f"sev_api_motivepower_{starts[0]}"),
    )
    for start, end in zip(starts, ends, strict=True):
        requests_mock.register_uri(
            GET,
            f"{HISTORICAL_URL}?group=powerplant&from={start}&to={end}",
            json=_load(f"sev_api_powerplant_{start}"),
        )


@freeze_time("2024-05-16 12:04:00")
@pytest.mark.parametrize("zone", ["FO", "FO-MI", "FO-SI"])
def test_fetch_production_live(requests_mock, session, snapshot, zone):
    """That the parser fetches expected production values."""

    _mock_historical(requests_mock, "20240515000000")
    requests_mock.register_uri(GET, LIVE_URL, json=_load("sev_api_live"))

    assert snapshot(
        extension_class=SingleFileAmberSnapshotExtension
    ) == fetch_production(ZoneKey(zone), session=session)


@freeze_time("2024-05-16 12:04:00")
@pytest.mark.parametrize("zone", ["FO", "FO-MI"])
def test_fetch_production_live_ignores_placeholders(requests_mock, session, zone):
    """That values the live API sends for signals without data are not used."""

    _mock_historical(requests_mock, "20240515000000")
    requests_mock.register_uri(
        GET,
        LIVE_URL,
        json=_load("sev_api_live") | {"TidalSev_E": "27000.00", "TidalH_E": "28000.00"},
    )

    events = fetch_production(ZoneKey(zone), session=session)

    assert events[-1]["production"].get("unknown") is None


@pytest.mark.parametrize("zone", ["FO", "FO-MI", "FO-SI"])
@pytest.mark.parametrize("utc_offset", ["SDT", "DST"])
def test_fetch_production_historical(
    requests_mock, session, snapshot, zone, utc_offset
):
    """That the parser fetches expected historical values.

    Given that API responses differ depending on whether SDT or DST apply for the target date, we also make sure
    that we handle both cases correctly.
    """

    month = 2 if utc_offset == "SDT" else 7
    target_datetime = datetime(2023, month, 16, 12, tzinfo=UTC)

    _mock_historical(requests_mock, f"2023{month:02}15000000")

    assert snapshot(
        extension_class=SingleFileAmberSnapshotExtension
    ) == fetch_production(
        ZoneKey(zone), target_datetime=target_datetime, session=session
    )


@pytest.mark.parametrize(
    "zone, expected_oil",
    [
        ("FO", [34.86, 19.74]),
        ("FO-MI", [31.476, 17.958]),
        ("FO-SI", [3.384, 1.782]),
    ],
)
def test_fetch_production_historical_autumn_clock_change(
    requests_mock, session, zone, expected_oil
):
    """That the two hours at 01:00 local time on 2025-10-26 are kept apart."""

    _mock_historical(requests_mock, "20251025000000", "20251026010000")

    events = fetch_production(
        ZoneKey(zone),
        target_datetime=datetime(2025, 10, 26, 12, tzinfo=UTC),
        session=session,
    )

    start = datetime(2025, 10, 25, tzinfo=UTC)
    assert [event["datetime"] for event in events] == [
        start + timedelta(hours=hour) for hour in range(48)
    ]
    oil = {event["datetime"]: event["production"]["oil"] for event in events}
    assert [
        oil[datetime(2025, 10, 26, hour, tzinfo=UTC)] for hour in (0, 1)
    ] == pytest.approx(expected_oil, abs=0.001)


@pytest.mark.parametrize("zone", ["FO", "FO-MI", "FO-SI"])
def test_fetch_production_historical_spring_clock_change(requests_mock, session, zone):
    """That no hour is lost or repeated on 2025-03-30, when 01:00 local time is skipped."""

    _mock_historical(requests_mock, "20250329000000", "20250330010000")

    events = fetch_production(
        ZoneKey(zone),
        target_datetime=datetime(2025, 3, 30, 12, tzinfo=UTC),
        session=session,
    )

    start = datetime(2025, 3, 29, tzinfo=UTC)
    assert [event["datetime"] for event in events] == [
        start + timedelta(hours=hour) for hour in range(48)
    ]


@pytest.mark.parametrize(
    "zone, expected_wind", [("FO", 97), ("FO-MI", 90), ("FO-SI", 7)]
)
def test_fetch_production_historical_excludes_battery(
    requests_mock, session, zone, expected_wind
):
    """That what the battery of the Suðuroy wind farm discharges is not counted as wind."""

    date = "2023-02-15 00:00:00"
    requests_mock.register_uri(
        GET,
        f"{HISTORICAL_URL}?group=motivepower",
        json=[{"motivepower": "Wind", "date": date, "mwh": 100}],
    )
    requests_mock.register_uri(
        GET,
        f"{HISTORICAL_URL}?group=powerplant",
        json=[
            {"powerplant": power_plant, "date": date, "mwh": mwh}
            for power_plant, mwh in [
                ("Botnur", 0),
                ("Sumba", 0),
                ("Suðuroy", 3),
                ("Suðuroy", 7),
                ("Vágur", 0),
            ]
        ],
    )

    events = fetch_production(
        ZoneKey(zone),
        target_datetime=datetime(2023, 2, 15, tzinfo=UTC),
        session=session,
    )

    assert [event["production"]["wind"] for event in events] == [expected_wind]


@freeze_time("2024-05-16 12:04:00")
def test_fetch_production_live_excludes_battery(requests_mock, session):
    """That the live wind value for FO-SI only has the wind turbines."""

    _mock_historical(requests_mock, "20240515000000")
    requests_mock.register_uri(
        GET,
        LIVE_URL,
        json=_load("sev_api_live") | {"VindS_E": "2,53", "SuVind_E": "1,39"},
    )

    events = fetch_production(ZoneKey("FO-SI"), session=session)

    assert events[-1]["production"]["wind"] == 1.39


@pytest.mark.parametrize("zone", ["FO", "FO-MI", "FO-SI"])
@pytest.mark.parametrize("problem", ["missing", "null"])
def test_fetch_production_historical_skips_incomplete_hours(
    requests_mock, session, zone, problem
):
    """That an hour without data for a power plant in Suðuroy is left out."""

    _mock_historical(requests_mock, "20230215000000")
    entries = _load("sev_api_powerplant_20230215000000")
    entry = next(
        entry
        for entry in entries
        if entry["powerplant"] == "Vágur" and entry["date"] == "2023-02-15 05:00:00"
    )
    if problem == "missing":
        entries.remove(entry)
    else:
        entry["mwh"] = None
    requests_mock.register_uri(GET, f"{HISTORICAL_URL}?group=powerplant", json=entries)

    events = fetch_production(
        ZoneKey(zone),
        target_datetime=datetime(2023, 2, 16, tzinfo=UTC),
        session=session,
    )

    datetimes = [event["datetime"] for event in events]
    assert len(datetimes) == 47
    assert datetime(2023, 2, 15, 5, tzinfo=UTC) not in datetimes


@pytest.mark.parametrize("zone", ["FO", "FO-MI"])
def test_fetch_production_historical_skips_null_totals(requests_mock, session, zone):
    """That an hour with an empty national value is left out."""

    _mock_historical(requests_mock, "20230215000000")
    entries = _load("sev_api_motivepower_20230215000000")
    entries[0]["mwh"] = None
    requests_mock.register_uri(GET, f"{HISTORICAL_URL}?group=motivepower", json=entries)

    events = fetch_production(
        ZoneKey(zone),
        target_datetime=datetime(2023, 2, 16, tzinfo=UTC),
        session=session,
    )

    datetimes = [event["datetime"] for event in events]
    assert len(datetimes) == 47
    assert datetime.fromisoformat(f"{entries[0]['date']}+00:00") not in datetimes


@pytest.mark.parametrize("zone", ["FO", "FO-MI", "FO-SI"])
def test_fetch_production_historical_raises_if_power_plant_is_renamed(
    requests_mock, session, zone
):
    _mock_historical(requests_mock, "20230215000000")
    entries = _load("sev_api_powerplant_20230215000000")
    for entry in entries:
        if entry["powerplant"] == "Vágur":
            entry["powerplant"] = "Vágsverkið"
    requests_mock.register_uri(GET, f"{HISTORICAL_URL}?group=powerplant", json=entries)

    with pytest.raises(ParserException):
        fetch_production(
            ZoneKey(zone),
            target_datetime=datetime(2023, 2, 16, tzinfo=UTC),
            session=session,
        )
