from datetime import datetime
from importlib import resources
from zoneinfo import ZoneInfo

from requests_mock import ANY

from electricitymap.contrib.parsers.NG import fetch_production


def test_fetch_production_includes_plants_without_technology(requests_mock, session):
    """That plants listed without a technology in their name are added to the mix."""

    requests_mock.register_uri(
        ANY,
        ANY,
        text=resources.files("electricitymap.contrib.parsers.tests.mocks.NG")
        .joinpath("generation_2026_12_28.html")
        .read_text(encoding="utf-8"),
    )

    lagos = ZoneInfo("Africa/Lagos")
    events = fetch_production(
        target_datetime=datetime(2026, 12, 28, 12, tzinfo=lagos), session=session
    )

    assert [event["datetime"] for event in events] == [
        datetime(2026, 12, 28, hour, tzinfo=lagos) for hour in range(24)
    ]
    # gas: AFAM III FAST POWER + AFAM VI (GAS/STEAM) + EGBIN (STEAM)
    # hydro: JEBBA (HYDRO) + ZUNGERU
    assert events[0]["production"] == {
        "gas": 69 + 340 + 289,
        "hydro": 192 + 339,
    }
    assert events[11]["production"] == {
        "gas": 44.6 + 340 + 175,
        "hydro": 190 + 340,
    }
