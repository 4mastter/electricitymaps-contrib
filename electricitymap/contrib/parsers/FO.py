from collections import defaultdict
from datetime import UTC, datetime, time, timedelta
from logging import Logger, getLogger
from zoneinfo import ZoneInfo

from requests import Session

from electricitymap.contrib.lib.models.event_lists import ProductionBreakdownList
from electricitymap.contrib.lib.models.events import ProductionMix
from electricitymap.contrib.parsers.lib.config import refetch_frequency
from electricitymap.contrib.parsers.lib.exceptions import ParserException
from electricitymap.contrib.types import ZoneKey

PARSER = "FO.py"
TIMEZONE = ZoneInfo("Atlantic/Faroe")

MAP_PRODUCTION_MODE = {
    "Water": "hydro",
    "Oil": "oil",
    "Wind": "wind",
    "Solar": "solar",
    "Biogas": "biomass",
}

MAP_PRODUCTION_MODE_REALTIME_API = {
    "Vand": "hydro",
    "Olie": "oil",
    "Diesel": "oil",
    "Vind": "wind",
    "Sol": "solar",
    "Biogas": "biomass",
    "Tidal": "unknown",
}

MAP_ZONE_KEY_TO_REALTIME_API_DATA_KEY = {
    "FO": "Sev_E",
    "FO-MI": "H_E",
    "FO-SI": "S_E",
}

# Suðuroy has its own grid. The historical API gives some of its power plants the
# wrong area or fuel (Botnur is in "Main", the wind farm is "Oil"), so both are set here.
SOUTH_POWER_PLANTS = {
    "Botnur": "hydro",
    "Sumba": "solar",
    "Suðuroy": "wind",
    "Vágur": "oil",
}

# The live API sends values like 27000 MW for signals it has no data for.
# The installed capacity of the whole country is below 200 MW.
MAX_LIVE_POWER_MW = 1000

VALID_ZONE_KEYS = [ZoneKey("FO"), ZoneKey("FO-MI"), ZoneKey("FO-SI")]


def _fetch_historical_entries(
    zone_key: ZoneKey,
    session: Session,
    group: str,
    start: datetime,
    end: datetime,
) -> list[dict]:
    """Fetches hourly production from start (included) to end (excluded), both in UTC."""
    response = session.get(
        "https://www.sev.fo/api/elproduction/search",
        params={
            "type": "item",
            "group": group,
            "from": start.strftime("%Y%m%d%H%M%S"),
            "to": end.strftime("%Y%m%d%H%M%S"),
        },
    )
    if not response.ok:
        raise ParserException(
            PARSER,
            f"Exception when fetching production error code: {response.status_code}: {response.text}",
            zone_key,
        )
    return response.json()


def _fetch_historical_total(
    zone_key: ZoneKey, session: Session, start: datetime, end: datetime
) -> dict[datetime, dict[str, float]]:
    """Production of the whole country by hour and mode."""
    production = defaultdict(lambda: defaultdict(float))
    incomplete = set()
    for entry in _fetch_historical_entries(
        zone_key, session, "motivepower", start, end
    ):
        # dates are in UTC when grouping by motive power
        dt = datetime.fromisoformat(entry["date"]).replace(tzinfo=UTC)
        mode = MAP_PRODUCTION_MODE[entry["motivepower"]]
        if entry["mwh"] is None:
            incomplete.add(dt)
        else:
            production[dt][mode] += entry["mwh"]
    return {dt: modes for dt, modes in production.items() if dt not in incomplete}


def _fetch_historical_south(
    zone_key: ZoneKey,
    session: Session,
    start: datetime,
    end: datetime,
    logger: Logger,
) -> tuple[dict[datetime, dict[str, float]], dict[datetime, float]]:
    """Production of Suðuroy by hour and mode, and discharge of its battery by hour."""

    def utc_offset(dt: datetime) -> timedelta:
        return dt.astimezone(TIMEZONE).utcoffset()

    # Dates are in local time when grouping by power plant, so the two 01:00 hours of the
    # autumn clock change look the same. Ask for the hours before and after a change separately.
    periods = [(start, end)]
    dt = start
    while dt < end:
        if utc_offset(dt) != utc_offset(start):
            periods = [(start, dt), (dt, end)]
            break
        dt += timedelta(hours=1)

    entries = defaultdict(lambda: defaultdict(list))
    for period_start, period_end in periods:
        for entry in _fetch_historical_entries(
            zone_key, session, "powerplant", period_start, period_end
        ):
            if entry["powerplant"] in SOUTH_POWER_PLANTS:
                dt = datetime.fromisoformat(entry["date"]).replace(tzinfo=UTC)
                dt -= utc_offset(period_start)
                entries[dt][entry["powerplant"]].append(entry["mwh"])

    production = {}
    battery_discharge = {}
    for dt, power_plants in entries.items():
        # without one of the power plants, its production would end up in the main grid
        missing = SOUTH_POWER_PLANTS.keys() - power_plants.keys()
        if missing or any(None in values for values in power_plants.values()):
            logger.warning(f"Skipping {dt}: incomplete data for Suðuroy {missing}")
            continue
        # The wind farm has a single entry until at least September 2022 and two from
        # November 2022. The last one is the wind turbines. The other one acts like its
        # battery discharging, as it rises when the wind drops, so it is not counted as wind.
        *battery, wind = power_plants["Suðuroy"]
        battery_discharge[dt] = sum(battery)
        production[dt] = {
            mode: wind if power_plant == "Suðuroy" else sum(power_plants[power_plant])
            for power_plant, mode in SOUTH_POWER_PLANTS.items()
        }
    return production, battery_discharge


def _fetch_production_historical(
    zone_key: ZoneKey,
    session: Session,
    target_datetime_utc: datetime,
    logger: Logger,
) -> ProductionBreakdownList:
    """Fetches production breakdown data from the historical API for the target zone and date of interest.

    Data has hourly granularity and spans 48 h (the target day and the previous one).

    Note that when requesting data for the current day not all data will be available: data for the hour seems to
    be getting published at hour + 2:25 h, so data for the last 2 or 3 hours will not be available.

    Also note that earliest retrievable target date is 2022/01/01, which might not enough historical data to enable
    TSA estimations. It is therefore recommended to supplement this API with a realtime API for the time being.

    References:
        https://www.sev.fo/framleidsla/hagtoel
    """
    target_date_utc = datetime.combine(target_datetime_utc, time(), tzinfo=UTC)
    start = target_date_utc - timedelta(days=1)
    end = target_date_utc + timedelta(days=1)

    south, battery_discharge = _fetch_historical_south(
        zone_key, session, start, end, logger
    )
    if zone_key == ZoneKey("FO-SI"):
        production = south
    else:
        total = _fetch_historical_total(zone_key, session, start, end)
        production = {dt: total[dt] for dt in total if dt in south}
        for dt, modes in production.items():
            # the national total counts what the battery in Suðuroy discharges as wind
            if "wind" in modes:
                modes["wind"] = max(modes["wind"] - battery_discharge[dt], 0)
            if zone_key == ZoneKey("FO-MI"):
                # the only solar plant is in Suðuroy
                modes.pop("solar", None)
                for mode in modes:
                    # totals are rounded, so the difference can be slightly below zero
                    modes[mode] = max(modes[mode] - south[dt].get(mode, 0), 0)

    if not production:
        raise ParserException(
            PARSER,
            f"No complete production data between {start} and {end}",
            zone_key,
        )

    production_breakdown_list = ProductionBreakdownList(logger)
    for dt in sorted(production):
        production_mix = ProductionMix()
        for mode, value in production[dt].items():
            production_mix.add_value(mode, value)
        production_breakdown_list.append(
            zoneKey=zone_key,
            datetime=dt,
            source="sev.fo",
            production=production_mix,
        )

    return production_breakdown_list


def _fetch_production_live(
    zone_key: ZoneKey,
    session: Session,
    logger: Logger,
) -> ProductionBreakdownList:
    """Fetches 'instantaneous' production breakdown data from the live API for the target zone and date of interest.

    Data seems to be getting updated roughly every 2 mn.

    References:
        https://www.sev.fo/framleidsla/el-orka-i-foroyum
    """
    url = "https://www.sev.fo/api/realtimemap/now"
    response = session.get(url)
    if not response.ok:
        raise ParserException(
            PARSER,
            f"Exception when fetching production error code: {response.status_code}: {response.text}",
            zone_key,
        )

    obj = response.json()
    if zone_key == ZoneKey("FO-SI"):
        # "VindS_E" also includes what the battery of the wind farm discharges
        obj["VindS_E"] = obj["SuVind_E"]

    production_breakdown_list = ProductionBreakdownList(logger)
    production_mix = ProductionMix()
    for key, value in obj.items():
        if "Sum" in key or "Test" in key or "VnVand" in key:
            # "VnVand" is the sum of hydro (Mýrarnar + Fossá + Heygar)
            continue

        data_key = MAP_ZONE_KEY_TO_REALTIME_API_DATA_KEY[zone_key]
        if key.endswith(data_key):
            # E stands for Energy
            raw_generation_type: str = key.replace(data_key, "")
            generation_type = MAP_PRODUCTION_MODE_REALTIME_API.get(raw_generation_type)
            if generation_type is None:
                raise ParserException(
                    PARSER,
                    f"Unknown generation type: {raw_generation_type}",
                    zone_key,
                )
            # Power (MW)
            value = float(value.replace(",", "."))
            if value > MAX_LIVE_POWER_MW:
                logger.info(f"Ignoring {key}: {value} MW is not a real value")
                continue
            production_mix.add_value(generation_type, value)
        else:
            continue

    dt = (
        datetime.fromisoformat(obj["tiden"])
        # floor to hourly granularity to match historical API entries
        .replace(minute=0, second=0, microsecond=0, tzinfo=TIMEZONE)
        # cast to UTC just to keep consistent with historical API entries
        .astimezone(UTC)
    )

    production_breakdown_list.append(
        zoneKey=zone_key,
        datetime=dt,
        source="sev.fo",
        production=production_mix,
    )

    return production_breakdown_list


@refetch_frequency(timedelta(days=2))
def fetch_production(
    zone_key: ZoneKey = ZoneKey("FO"),
    session: Session | None = None,
    target_datetime: datetime | None = None,
    logger: Logger = getLogger(__name__),
) -> list[dict]:
    if zone_key not in VALID_ZONE_KEYS:
        raise ParserException(
            PARSER,
            f"This parser cannot retrieve data for zone {zone_key!r}",
        )

    now = datetime.now(UTC)
    target_datetime = (
        now if target_datetime is None else target_datetime.astimezone(UTC)
    )

    session = session or Session()

    historical_production_breakdown_list = _fetch_production_historical(
        zone_key=zone_key,
        session=session,
        target_datetime_utc=target_datetime,
        logger=logger,
    )

    # historical API has a ~2:25h delay, so supplement with realtime API data if applicable
    # note that this will still leave a small gap, but at least it will provide a realtime signal
    if target_datetime > historical_production_breakdown_list.events[-1].datetime:
        live_production_breakdown_list = _fetch_production_live(
            zone_key=zone_key,
            session=session,
            logger=logger,
        )
    else:
        live_production_breakdown_list = ProductionBreakdownList(logger)

    # favour historical data on merge as realtime data is not representative of hourly production and / or might be stale
    return ProductionBreakdownList.update_production_breakdowns(
        live_production_breakdown_list,
        historical_production_breakdown_list,
        logger=logger,
    ).to_list()


if __name__ == "__main__":
    for zone_key in VALID_ZONE_KEYS:
        print(fetch_production(zone_key))
        print(fetch_production(zone_key, target_datetime=datetime(2023, 7, 16, 12)))
