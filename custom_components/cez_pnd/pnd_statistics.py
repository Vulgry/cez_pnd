"""Import detailed ČEZ PND data into Home Assistant long-term statistics.

Two kinds of external statistics are written (they can be added to the Energy dashboard):

* 'cez_pnd:consumption_<meter>' - hourly grid consumption, built from the
  15-minute PND profile (assembly -1001).
* 'cez_pnd:consumption_vt_<meter>' / 'cez_pnd:consumption_nt_<meter>' - daily
  consumption in the high (VT) and low (NT) tariff, built from the end-of-day
  meter registers (assembly -1027). Each day is stored in the hour starting at
  local midnight of that day.
* 'cez_pnd:cost_<meter>' - daily cost (only when prices are set in the options):
  VT kWh x VT price + NT kWh x NT price + the fixed monthly fee divided by the
  number of days of that month.
  Home Assistant cannot apply a price to external statistics itself, so the
  Energy dashboard needs this statistic as the grid source's "stat_cost".

PND publishes data with a delay (usually the previous day, the next morning), so
every run only continues from the last imported row.
"""

from __future__ import annotations

import calendar
import datetime as dt
import logging
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

PND_TZ = ZoneInfo("Europe/Prague")
UTC = dt.timezone.utc
QUARTER = dt.timedelta(minutes=15)
HOUR = dt.timedelta(hours=1)

# An hour with missing quarters blocks the import (PND may still fill it in),
# unless it is older than this: then it is imported with what is available.
MISSING_DATA_GRACE = dt.timedelta(days=3)


def consumption_statistic_id(electrometer_id: int | str) -> str:
    return f"{DOMAIN}:consumption_{electrometer_id}"


def tariff_statistic_id(electrometer_id: int | str, tariff: str) -> str:
    return f"{DOMAIN}:consumption_{tariff}_{electrometer_id}"


def cost_statistic_id(electrometer_id: int | str) -> str:
    return f"{DOMAIN}:cost_{electrometer_id}"


def build_metadata(
    statistic_id: str, name: str, unit: str | None = None
) -> StatisticMetaData:
    """Build statistic metadata that works on old and new Home Assistant versions.

    Without 'unit' the statistic is energy in kWh; with it (a currency), a cost.
    """
    is_energy = unit is None
    meta: dict[str, Any] = {
        "has_sum": True,
        "name": name,
        "source": DOMAIN,
        "statistic_id": statistic_id,
        "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR if is_energy else unit,
    }
    try:  # Home Assistant 2025.4+
        from homeassistant.components.recorder.models import StatisticMeanType

        meta["mean_type"] = StatisticMeanType.NONE
    except ImportError:  # older versions
        meta["has_mean"] = False
    if "unit_class" in getattr(StatisticMetaData, "__annotations__", {}):
        meta["unit_class"] = "energy" if is_energy else None
    return meta  # type: ignore[return-value]


async def async_get_last_statistic(
    hass: HomeAssistant, statistic_id: str
) -> tuple[dt.datetime | None, float, float | None]:
    """Return (start of the last row, its sum, its state) or (None, 0.0, None)."""
    last = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, statistic_id, True, {"sum", "state"}
    )
    rows = last.get(statistic_id) or []
    if not rows:
        return None, 0.0, None
    row = rows[0]
    start = row["start"]
    if not isinstance(start, dt.datetime):
        start = dt.datetime.fromtimestamp(float(start), tz=UTC)
    state = row.get("state")
    return start, float(row.get("sum") or 0.0), (
        float(state) if state is not None else None
    )


def localize_sequence(naive_local: list[dt.datetime]) -> list[dt.datetime]:
    """Turn consecutive naive Prague timestamps (15-minute steps) into UTC.

    Around a DST change a local label is ambiguous. When a label is the next
    15-minute step written in either Prague offset (UTC+1 or UTC+2), the step is
    taken as is; otherwise the label is localized, taking the second occurrence
    (fold=1) when the first one would go back in time.
    """
    result: list[dt.datetime] = []
    previous: dt.datetime | None = None
    for naive in naive_local:
        if previous is not None:
            expected = previous + QUARTER
            expected_naive = expected.replace(tzinfo=None)
            if naive in (
                expected_naive + dt.timedelta(hours=1),
                expected_naive + dt.timedelta(hours=2),
            ):
                result.append(expected)
                previous = expected
                continue
        aware = naive.replace(tzinfo=PND_TZ, fold=0).astimezone(UTC)
        if previous is not None and aware <= previous:
            aware = naive.replace(tzinfo=PND_TZ, fold=1).astimezone(UTC)
        result.append(aware)
        previous = aware
    return result


def build_hourly_statistics(
    profile: list[tuple[dt.datetime, float | None]],
    last_start: dt.datetime | None,
    last_sum: float,
    now: dt.datetime,
) -> list[StatisticData]:
    """Aggregate the 15-minute profile (kW) into hourly kWh rows with a running sum.

    Only rows after 'last_start' are produced. The import stops at the first
    incomplete hour unless that hour is older than MISSING_DATA_GRACE.
    """
    if not profile:
        return []

    ends_utc = localize_sequence([ts for ts, _ in profile])
    hours: dict[dt.datetime, list[float | None]] = {}
    for end_utc, (_, power_kw) in zip(ends_utc, profile):
        start_utc = end_utc - QUARTER
        hour = start_utc.replace(minute=0, second=0, microsecond=0)
        hours.setdefault(hour, []).append(power_kw)

    rows: list[StatisticData] = []
    running_sum = last_sum
    for hour in sorted(hours):
        if last_start is not None and hour <= last_start:
            continue
        if hour + HOUR > now:
            break
        values = hours[hour]
        valid = [v for v in values if v is not None]
        complete = len(values) == 4 and len(valid) == 4
        if not complete:
            if now - (hour + HOUR) < MISSING_DATA_GRACE:
                break
            _LOGGER.warning(
                "ČEZ PND: hour %s has %d/4 values, importing it as is",
                hour.isoformat(),
                len(valid),
            )
        kwh = sum(v * 0.25 for v in valid)
        running_sum += kwh
        rows.append(
            StatisticData(start=hour, state=round(kwh, 4), sum=round(running_sum, 4))
        )
    return rows


def build_daily_register_statistics(
    readings: list[tuple[dt.date, dict[str, float]]],
    key: str,
    last_start: dt.datetime | None,
    last_sum: float,
    last_state: float | None,
) -> list[StatisticData]:
    """Turn end-of-day registers into daily rows (one row at local midnight).

    'state' holds the register value, 'sum' the consumption accumulated
    since the first imported day. The first reading ever only sets the baseline.
    """
    rows: list[StatisticData] = []
    running_sum = last_sum
    previous = last_state
    for day, reading in sorted(readings, key=lambda item: item[0]):
        if key not in reading:
            continue
        start = dt.datetime(day.year, day.month, day.day, tzinfo=PND_TZ).astimezone(
            UTC
        )
        value = reading[key]
        if last_start is not None and start <= last_start:
            # Already imported: only used as the baseline for the next day.
            previous = value
            continue
        if previous is not None:
            delta = value - previous
            if delta < 0:
                # Meter replaced or register reset: start again from this reading.
                _LOGGER.warning(
                    "ČEZ PND: register %s went down on %s (%.3f -> %.3f), "
                    "treating it as a new meter",
                    key,
                    day.isoformat(),
                    previous,
                    value,
                )
                delta = 0.0
            running_sum += delta
        previous = value
        rows.append(
            StatisticData(start=start, state=round(value, 3), sum=round(running_sum, 3))
        )
    return rows


def build_daily_cost_statistics(
    readings: list[tuple[dt.date, dict[str, float]]],
    last_start: dt.datetime | None,
    last_sum: float,
    price_vt: float,
    price_nt: float,
    fixed_monthly_fee: float,
) -> list[StatisticData]:
    """Daily cost rows (one row at local midnight) from the VT/NT registers.

    A day needs the reading of the day before; readings already imported are
    only used as that baseline. The fixed monthly fee is split over the days of
    each calendar month, so every full month carries exactly that fee.
    """
    rows: list[StatisticData] = []
    running_sum = last_sum
    previous: dict[str, float] | None = None
    for day, reading in sorted(readings, key=lambda item: item[0]):
        if "vt" not in reading or "nt" not in reading:
            previous = None
            continue
        start = dt.datetime(day.year, day.month, day.day, tzinfo=PND_TZ).astimezone(
            UTC
        )
        if previous is not None and not (last_start is not None and start <= last_start):
            delta_vt = max(reading["vt"] - previous["vt"], 0.0)
            delta_nt = max(reading["nt"] - previous["nt"], 0.0)
            fixed = fixed_monthly_fee / calendar.monthrange(day.year, day.month)[1]
            cost = delta_vt * price_vt + delta_nt * price_nt + fixed
            running_sum += cost
            rows.append(
                StatisticData(start=start, state=round(cost, 2), sum=round(running_sum, 2))
            )
        previous = reading
    return rows


def async_push_statistics(
    hass: HomeAssistant,
    statistic_id: str,
    name: str,
    rows: list[StatisticData],
    unit: str | None = None,
) -> None:
    """Write rows to the recorder (no-op when there is nothing new)."""
    if not rows:
        return
    async_add_external_statistics(
        hass, build_metadata(statistic_id, name, unit), rows
    )
    _LOGGER.debug(
        "ČEZ PND: imported %d rows into %s (up to %s)",
        len(rows),
        statistic_id,
        rows[-1]["start"],
    )
