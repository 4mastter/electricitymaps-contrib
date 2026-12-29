import json
import re
from datetime import datetime, timedelta
from io import BytesIO
from logging import Logger, getLogger
from typing import Any
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import pdfplumber
from bs4 import BeautifulSoup
from requests import Session

from electricitymap.contrib.config import ZoneKey
from electricitymap.contrib.lib.models.event_lists import (
    PriceList,
    ProductionBreakdownList,
    TotalConsumptionList,
)
from electricitymap.contrib.lib.models.events import ProductionMix
from electricitymap.contrib.parsers.lib.config import refetch_frequency, use_proxy
from electricitymap.contrib.parsers.lib.exceptions import ParserException

EGAT_GENERATION_URL = "https://www.sothailand.com/sysgen/ws/sysgen"
EGAT_URL = "www.egat.co.th"
PEA_TARIFF_URL = "https://www.pea.co.th/our-services/tariff"
PEA_FT_URL = "https://www.pea.co.th/our-services/tariff/ft"
PEA_URL = "www.pea.co.th"
TZ = ZoneInfo("Asia/Bangkok")

THAI_MONTHS = [
    "มกราคม",
    "กุมภาพันธ์",
    "มีนาคม",
    "เมษายน",
    "พฤษภาคม",
    "มิถุนายน",
    "กรกฎาคม",
    "สิงหาคม",
    "กันยายน",
    "ตุลาคม",
    "พฤศจิกายน",
    "ธันวาคม",
]
_MONTH = f"({'|'.join(THAI_MONTHS)})"

# "Electricity tariff structure ... (effective from the bill of <month> <year>"
TARIFF_LINK_PATTERN = re.compile(
    rf"โครงสร้างอัตราค่าไฟฟ้าปี.*ตั้งแต่ค่าไฟฟ้าประจำเดือน\s*{_MONTH}\s*(\d{{4}})"
)
# "Ft for the months of <month> - <month> <year>"
FT_LINK_PATTERN = re.compile(
    rf"ค่า Ft ประจำเดือน\s*{_MONTH}\s*[-–]\s*{_MONTH}\s*(\d{{4}})"
)
# Rate of the "from the 401st unit" bracket of type 1.1.2. The text extracted from the
# PDFs can lack some Thai characters, so this only relies on the numbers.
BASE_RATE_PATTERN = re.compile(
    r"1\.1\.2 (?:(?!\d\.\d\.1).)*?\D401\D[^\d\n]*(\d+\.\d+)", re.DOTALL
)
# "<rate> baht". The first one is the household rate when there are several.
FT_RATE_PATTERN = re.compile(r"(-?\d+\.\d+)\s+บาท")


def _as_localtime(dt: datetime | None) -> datetime:
    """Return a tz-aware datetime in Bangkok local time.

    Rejects naive datetimes explicitly — `astimezone` would otherwise silently
    interpret them as host local time, making the result depend on where the
    parser runs.
    """
    if dt is None:
        return datetime.now(tz=TZ)
    if dt.tzinfo is None:
        raise ValueError("target_datetime must be timezone-aware")
    return dt.astimezone(TZ)


def _seconds_to_time(target_datetime: datetime, seconds_in_day: int) -> datetime:
    """Convert a given seconds integer to a datetime value."""
    today = target_datetime.replace(hour=0, minute=0, second=0, microsecond=0)
    dt = today + timedelta(seconds=seconds_in_day)
    return dt


def _fetch_data(
    session: Session, target_datetime: datetime, data_type: str
) -> list[dict]:
    """Fetch actual or planning generation data from the EGAT API endpoint."""
    url = f"{EGAT_GENERATION_URL}/{data_type}"

    if data_type == "actual":
        params = {"name": "SYSTEM_GEN(MW)", "day": target_datetime.strftime("%d-%m-%Y")}
    elif data_type == "plan":
        params = {"day": target_datetime.strftime("%d-%m-%Y")}
    else:
        raise ParserException("TH.py", f"unexpected data_type: {data_type}", "TZ")

    # This API returns a list of 2-elements list
    # Example: [[0, 12345], [60, 12345.6], ...]
    # - The first integer is the seconds number since 00:00 am (i.e. 900 == 00:15 am)
    # - The second integer is the total generation (MW)
    raw_text = session.post(url, data=params).text

    # Fix programming error of the returned value.
    # This API server returns a invalid string if the list is empty.
    # e.g. {"id":"","name":"","day":"","timeStart":0,list:[],"count":0}
    raw_text = raw_text.replace(",list:", ',"list":')

    raw_data = json.loads(raw_text)["list"]

    data = []
    for item in raw_data:
        # The data structure of `item` is inconsistent.
        # If there is temperature data is available, `item` is 3-tuple.
        # Otherwise, it returns 2-tuple. So we cannot simply iterate `raw_data`.
        seconds_in_day = item[0]
        generation = item[1]

        dt = _seconds_to_time(target_datetime, seconds_in_day)
        data.append(
            {
                "datetime": dt,
                "generation": generation,
            }
        )

    return data


@refetch_frequency(timedelta(days=1))
@use_proxy(country_code="TH")
def fetch_production(
    zone_key: ZoneKey = ZoneKey("TH"),
    session: Session | None = None,
    target_datetime: datetime | None = None,
    logger: Logger = getLogger(__name__),
) -> list[dict[str, Any]]:
    """Request the last known production mix (in MW) of a given country."""
    session = session or Session()
    data = _fetch_data(session, _as_localtime(target_datetime), "actual")

    production_breakdowns = ProductionBreakdownList(logger)
    for item in data:
        # All mapped to 'unknown' because there is no available breakdown.
        mix = ProductionMix(unknown=item["generation"])
        production_breakdowns.append(
            zoneKey=zone_key,
            datetime=item["datetime"],
            production=mix,
            source=EGAT_URL,
        )
    return production_breakdowns.to_list()


@refetch_frequency(timedelta(days=1))
def fetch_consumption(
    zone_key: ZoneKey = ZoneKey("TH"),
    session: Session | None = None,
    target_datetime: datetime | None = None,
    logger: Logger = getLogger(__name__),
) -> list[dict[str, Any]]:
    """
    Gets consumption for a specified zone.

    We use the same value as the production for now.
    But it would be better to include exchanged electricity data if available.
    """
    session = session or Session()
    production_data = _fetch_data(session, _as_localtime(target_datetime), "actual")
    consumptions = TotalConsumptionList(logger)

    for item in production_data:
        consumptions.append(
            zoneKey=zone_key,
            datetime=item["datetime"],
            consumption=item["generation"],
            source=EGAT_URL,
        )
    return consumptions.to_list()


@refetch_frequency(timedelta(days=1))
def fetch_generation_forecast(
    zone_key: ZoneKey = ZoneKey("TH"),
    session: Session | None = None,
    target_datetime: datetime | None = None,
    logger: Logger = getLogger(__name__),
) -> list[dict[str, Any]]:
    """Gets generation forecast for specified zone."""
    session = session or Session()
    data = _fetch_data(session, _as_localtime(target_datetime), "plan")

    production_breakdowns = ProductionBreakdownList(logger)
    for item in data:
        # All mapped to 'unknown' because there is no available breakdown.
        mix = ProductionMix(unknown=item["generation"])
        production_breakdowns.append(
            zoneKey=zone_key,
            datetime=item["datetime"],
            production=mix,
            source=EGAT_URL,
        )
    return production_breakdowns.to_list()


def _get(session: Session, url: str) -> bytes:
    response = session.get(url)
    if response.status_code != 200:
        raise ParserException("TH.py", f"{url} returned {response.status_code}", "TH")
    return response.content


def _year_month(thai_month: str, buddhist_year: str) -> tuple[int, int]:
    return int(buddhist_year) - 543, THAI_MONTHS.index(thai_month) + 1


def _get_tariff_url(session: Session, now: datetime) -> str:
    """Find the PDF with the base tariffs in force in the month of `now`."""
    soup = BeautifulSoup(_get(session, PEA_TARIFF_URL), "lxml")
    urls = {}
    for link in soup.find_all("a", href=True):
        if match := TARIFF_LINK_PATTERN.search(link.text):
            urls[_year_month(*match.groups())] = urljoin(PEA_TARIFF_URL, link["href"])

    in_force = [start for start in urls if start <= (now.year, now.month)]
    if not in_force:
        raise ParserException("TH.py", f"no base tariff for {now:%Y-%m}", "TH")
    return urls[max(in_force)]


def _get_ft_url(session: Session, now: datetime) -> str:
    """Find the PDF with the Ft rate for the month of `now`."""
    soup = BeautifulSoup(_get(session, PEA_FT_URL), "lxml")
    for link in soup.find_all("a", href=True):
        if match := FT_LINK_PATTERN.search(link.text):
            first_month, last_month, year = match.groups()
            start = _year_month(first_month, year)
            end = _year_month(last_month, year)
            if start <= (now.year, now.month) <= end:
                break
    else:
        raise ParserException("TH.py", f"no Ft rate for {now:%Y-%m}", "TH")

    view_url = urljoin(PEA_FT_URL, link["href"])
    soup = BeautifulSoup(_get(session, view_url), "lxml")
    pdf_link = soup.find("a", href=re.compile(r"/ft/.*\.pdf"))
    if pdf_link is None:
        raise ParserException("TH.py", f"no Ft document in {view_url}", "TH")
    return urljoin(view_url, pdf_link["href"])


def _parse_rate(pattern: re.Pattern, text: str, url: str) -> float:
    match = pattern.search(text)
    if match is None:
        raise ParserException("TH.py", f"no rate found in {url}", "TH")
    return float(match.group(1))


def _fetch_rate(session: Session, url: str, pattern: re.Pattern) -> float:
    """Fetch a rate (THB/kWh) from a PEA PDF document."""
    content = _get(session, url)
    if not content.startswith(b"%PDF"):
        raise ParserException("TH.py", f"{url} is not a PDF", "TH")
    with pdfplumber.open(BytesIO(content)) as pdf:
        # The rates are in the first pages, the rest are other tariffs and notes
        text = "\n".join(page.extract_text() for page in pdf.pages[:4])
    return _parse_rate(pattern, text, url)


def fetch_price(
    zone_key: ZoneKey = ZoneKey("TH"),
    session: Session | None = None,
    target_datetime: datetime | None = None,
    logger: Logger = getLogger(__name__),
) -> list[dict[str, Any]]:
    """
    Fetch the base tariff from the PEA and add the Float Time (Ft) rate for the
    current month, both in THB/kWh.

    The Thai MEA/PEA Electicity Fee calculation are as follows:
    AmountDue = (BasePrice** + FtRate) * UnitAmountInKWh
    ActualDue = (AmountDue * 7%VAT) + FixedServiceFee

    * Time-of-Use (TOU) rate is uncommon and thus left unimplemented.
    **While actual BasePrice is done in a progressive manner, For Electricity Maps -
      we use "AmountDue" at 1MWh calculated at the highest pricing bracket for simplification.
    """
    session = session or Session()
    if target_datetime is not None:
        raise NotImplementedError("This parser is not yet able to parse past dates")

    now_local = datetime.now(tz=TZ)
    # `price_base` is 'Over 400 kWh (up from 401st)' from type 1.1.2
    price_base = _fetch_rate(
        session, _get_tariff_url(session, now_local), BASE_RATE_PATTERN
    )
    price_ft = _fetch_rate(session, _get_ft_url(session, now_local), FT_RATE_PATTERN)

    prices = PriceList(logger)
    prices.append(
        zoneKey=zone_key,
        currency="THB",
        datetime=now_local.replace(minute=0, second=0, microsecond=0),
        price=round((price_base + price_ft) * 1000, 2),
        source=PEA_URL,
    )
    return prices.to_list()


if __name__ == "__main__":
    """Main method, never used by the Electricity Map backend, but handy for testing."""
    print("fetch_production() ->")
    print(fetch_production())

    print("fetch_consumption() ->")
    print(fetch_consumption())

    print("fetch_generation_forecast() ->")
    print(fetch_generation_forecast())

    print("fetch_price() ->")
    print(fetch_price())
