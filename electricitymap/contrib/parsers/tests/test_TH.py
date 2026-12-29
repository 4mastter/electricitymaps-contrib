from datetime import UTC, datetime
from importlib import resources
from zoneinfo import ZoneInfo

import pytest
from freezegun import freeze_time
from requests_mock import GET

from electricitymap.contrib.parsers.lib.exceptions import ParserException
from electricitymap.contrib.parsers.TH import (
    BASE_RATE_PATTERN,
    FT_RATE_PATTERN,
    PEA_FT_URL,
    PEA_TARIFF_URL,
    TZ,
    _as_localtime,
    _get_tariff_url,
    _parse_rate,
    fetch_price,
)
from electricitymap.contrib.types import ZoneKey

MOCKS = resources.files("electricitymap.contrib.parsers.tests.mocks.TH")
FT_VIEW_URL = f"{PEA_FT_URL}/view/18355b31-4d38-4f19-b214-5a5bfde0d6d5"
FT_PDF_URL = (
    "https://www.pea.co.th/sites/default/files/ft/2026/"
    "Ft%20surcharge%20SEP-DEC%202026_Final.pdf"
)
TARIFF_PDF_URL = (
    "https://www.pea.co.th/sites/default/files/users/user34/attachments/"
    "Electricity_Tariff_SEP_2026_3.pdf"
)


@pytest.fixture
def mock_pea(requests_mock):
    """Mock the PEA pages as of 2026-12-29. Only the documents in force on that
    date are registered, so requesting any other one fails the test."""
    for url, filename in {
        PEA_TARIFF_URL: "pea_tariff.html",
        TARIFF_PDF_URL: "pea_tariff_sep_2026.pdf",
        PEA_FT_URL: "pea_ft.html",
        FT_VIEW_URL: "pea_ft_view.html",
        FT_PDF_URL: "pea_ft_sep_dec_2026.pdf",
    }.items():
        requests_mock.register_uri(
            GET, url, content=MOCKS.joinpath(filename).read_bytes()
        )
    return requests_mock


# --- _as_localtime --------------------------------------------------------


@freeze_time("2024-04-15 12:00:00+07:00")
def test_as_localtime_none_returns_bangkok_now():
    """With no input, `_as_localtime` returns the current Bangkok time."""
    result = _as_localtime(None)

    assert result.tzinfo is TZ
    assert result == datetime(2024, 4, 15, 12, 0, tzinfo=TZ)


def test_as_localtime_tz_aware_converts_to_bangkok():
    """A tz-aware UTC datetime is converted to the equivalent Bangkok time."""
    utc_dt = datetime(2024, 4, 15, 5, 0, tzinfo=UTC)

    result = _as_localtime(utc_dt)

    assert result.tzinfo is TZ
    # 05:00 UTC == 12:00 Bangkok (UTC+7).
    assert result == datetime(2024, 4, 15, 12, 0, tzinfo=TZ)


def test_as_localtime_preserves_instant_across_zones():
    """Same instant expressed in two different tz-aware inputs yields the
    same Bangkok datetime — guards against accidental host-TZ leakage."""
    utc_dt = datetime(2024, 4, 15, 5, 0, tzinfo=UTC)
    cest_dt = datetime(2024, 4, 15, 7, 0, tzinfo=ZoneInfo("Europe/Stockholm"))

    assert _as_localtime(utc_dt) == _as_localtime(cest_dt)


def test_as_localtime_rejects_naive_datetime():
    """Naive inputs would be silently reinterpreted as host-local time by
    `astimezone`, so the helper must fail loudly instead."""
    naive_dt = datetime(2024, 4, 15, 12, 0)

    with pytest.raises(ValueError, match="timezone-aware"):
        _as_localtime(naive_dt)


# --- fetch_price ---------------------------------------------------------


@freeze_time("2026-12-29 12:00:00+07:00")
def test_snapshot_fetch_price(session, snapshot, mock_pea):
    """Snapshot the full fetch_price output: (4.3583 + 0.1623) THB/kWh."""
    assert snapshot == fetch_price(zone_key=ZoneKey("TH"), session=session)


@freeze_time("2026-12-29 05:00:00+00:00")
def test_fetch_price_datetime_is_tz_aware_bangkok(session, mock_pea):
    """The emitted price datetime must be tz-aware and anchored in Bangkok
    local time, independent of the host timezone."""
    [event] = fetch_price(zone_key=ZoneKey("TH"), session=session)

    assert event["datetime"].tzinfo is TZ
    # Frozen moment is 05:00 UTC == 12:00 Bangkok; the parser truncates to
    # the hour, so we expect 12:00 Bangkok.
    assert event["datetime"] == datetime(2026, 12, 29, 12, 0, tzinfo=TZ)


@freeze_time("2027-05-01 00:00:00+07:00")
def test_fetch_price_raises_when_ft_period_is_not_published(session, mock_pea):
    """An older Ft rate must not be reported for a period without one."""
    with pytest.raises(ParserException, match="no Ft rate"):
        fetch_price(zone_key=ZoneKey("TH"), session=session)


@freeze_time("2026-12-29 12:00:00+07:00")
def test_fetch_price_raises_on_http_error(session, mock_pea):
    mock_pea.register_uri(GET, PEA_TARIFF_URL, status_code=503)

    with pytest.raises(ParserException, match="returned 503"):
        fetch_price(zone_key=ZoneKey("TH"), session=session)


@freeze_time("2026-12-29 12:00:00+07:00")
def test_fetch_price_raises_when_document_is_not_a_pdf(session, mock_pea):
    mock_pea.register_uri(GET, TARIFF_PDF_URL, text="<html>Request Rejected</html>")

    with pytest.raises(ParserException, match="is not a PDF"):
        fetch_price(zone_key=ZoneKey("TH"), session=session)


@pytest.mark.parametrize(
    "now, filename",
    [
        (datetime(2023, 4, 30, 23, tzinfo=TZ), "Electricity_Tariff_JAN_2023.pdf"),
        (datetime(2026, 8, 31, 23, tzinfo=TZ), "Electricity_Tariff_MAY_2023.pdf"),
        (datetime(2026, 9, 1, tzinfo=TZ), "Electricity_Tariff_SEP_2026_3.pdf"),
    ],
)
def test_tariff_url_is_the_one_in_force(session, mock_pea, now, filename):
    assert _get_tariff_url(session, now).endswith(f"/{filename}")


@pytest.mark.parametrize(
    "text, expected",
    [
        ("ค่า Ft\nหน่วยละ\n0.0972 บาท\nหรือ 9.72 สตางค์", 0.0972),
        ("ค่า Ft\nหน่วยละ\n-0.1532 บาท\nหรือ -15.32 สตางค์", -0.1532),
        # The household rate comes first when there are two rates
        ("หน่วยละ 0.9343 บาท\nหรือ 93.43 สตางค์\nหน่วยละ 1.5492 บาท", 0.9343),
    ],
)
def test_parse_ft_rate(text, expected):
    assert _parse_rate(FT_RATE_PATTERN, text, "url") == expected


def test_parse_base_rate_does_not_fall_back_to_another_tariff():
    """Type 2.1.2 (small businesses) has a "from the 401st unit" bracket too."""
    text = (
        "1.1.2 ใช้พลังงานไฟฟ้าเกิน 150 หน่วยต่อเดือน 24.62\n"
        "เกิน 500 หน่วยขึ้นไป (หน่วยที่ 501 เป็นต้นไป) 4.3583\n"
        "2.1.1 แรงดัน 22 – 33 กิโลโวลท์ 3.9086 312.24\n"
        "2.1.2 แรงดันต่ำกว่า 22 กิโลโวลท์ 33.29\n"
        "เกิน 400 หน่วยขึ้นไป (หน่วยที่ 401 เป็นต้นไป) 4.4217"
    )
    with pytest.raises(ParserException, match="no rate found"):
        _parse_rate(BASE_RATE_PATTERN, text, "url")
