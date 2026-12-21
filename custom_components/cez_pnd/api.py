from __future__ import annotations

import datetime as dt
import logging
import re
from contextlib import closing

import requests

_LOGGER = logging.getLogger(__name__)

PND_START_URL = "https://pnd.cezdistribuce.cz/cezpnd2/external/dashboard/view"
DEFINITION_URL = "https://pnd.cezdistribuce.cz/cezpnd2/external/dashboard/window/definition"
EXPORT_BASE_URL = "https://pnd.cezdistribuce.cz/cezpnd2/external/data/export"
DATA_URL = "https://pnd.cezdistribuce.cz/cezpnd2/external/data"

# Built-in PND assemblies ("sestavy") used by the detailed data endpoint.
ASSEMBLY_PROFILE_CONSUMPTION = -1001  # 15-minute consumption profile (+A), kW
ASSEMBLY_DAILY_REGISTERS = -1027  # end-of-day meter registers (+E, -E, +E_NT, +E_VT), kWh

# PND value status meaning "no value" (32 = measured data OK; other codes, such as
# substituted values, still carry a usable number).
STATUS_MISSING = 64


def parse_pnd_number(value: str | None) -> float | None:
    """Parse a PND number such as '6 419,457' or '0,602'."""
    if value is None:
        return None
    raw = (
        str(value)
        .replace("\u00a0", "")
        .replace("\u202f", "")
        .replace(" ", "")
        .replace(",", ".")
    )
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def parse_pnd_timestamp(value: str) -> dt.datetime:
    """Parse a PND timestamp 'dd.mm.yyyy HH:MM' (local time, '24:00' allowed).

    Returns a naive local datetime. '24:00' is turned into 00:00 of the next day.
    """
    date_part, time_part = value.strip().split(" ")
    day = dt.datetime.strptime(date_part, "%d.%m.%Y")
    hours, minutes = (int(x) for x in time_part.split(":"))
    return day + dt.timedelta(hours=hours, minutes=minutes)


class CezPndClient:
    """Klient pro ČEZ PND – CAS login + CSV."""

    def __init__(
        self,
        username: str,
        password: str,
        device_set_id: int,
        assembly_id: int,
        electrometer_id: int,
    ):
        self._username = username
        self._password = password
        self._device_set_id = device_set_id
        self._assembly_id = assembly_id
        self._electrometer_id = electrometer_id

        # debug statistiky
        self._login_count = 0
        self._request_count = 0

    # ----------------------------------------------------------------------
    # SESSION
    # ----------------------------------------------------------------------

    def _new_session(self) -> requests.Session:
        session = requests.Session()
        session.headers.update({"User-Agent": "Mozilla/5.0"})
        return session

    def create_logged_session(self) -> requests.Session:
        """Vrátí novou přihlášenou session."""
        session = self._new_session()
        self._login(session)
        return session

    def reset_stats(self) -> None:
        """Vynuluje debug statistiky."""
        self._login_count = 0
        self._request_count = 0

    # ----------------------------------------------------------------------
    # LOGIN
    # ----------------------------------------------------------------------

    def _login(self, session: requests.Session) -> None:
        self._login_count += 1

        r = session.get(PND_START_URL, allow_redirects=True, timeout=30)
        r.raise_for_status()

        if "cas.cez.cz/cas/login" not in r.url:
            return

        m = re.search(r'name="execution"\s+value="([^"]+)"', r.text)
        if not m:
            raise RuntimeError("CAS login: missing execution token")

        payload = {
            "username": self._username,
            "password": self._password,
            "execution": m.group(1),
            "_eventId": "submit",
            "geolocation": "",
        }

        r2 = session.post(r.url, data=payload, allow_redirects=True, timeout=30)
        r2.raise_for_status()

        if "pnd.cezdistribuce.cz" not in r2.url:
            raise RuntimeError("CAS login failed")

    # ----------------------------------------------------------------------
    # LIST DEVICES (config_flow)
    # ----------------------------------------------------------------------

    def list_devices(self) -> dict:
        with closing(self.create_logged_session()) as session:
            r = session.get(DEFINITION_URL, timeout=30)
            r.raise_for_status()
            data = r.json()

        return {
            "assembly_id": data["assemblies"][0]["value"],
            "device_set_id": data["deviceSets"][0]["value"],
            "electrometers": [
                {"id": e["value"], "label": e["label"]}
                for e in data["electrometers"]
            ],
        }

    # ----------------------------------------------------------------------
    # CSV DOWNLOAD
    # ----------------------------------------------------------------------

    def _download_csv_with_session(
        self,
        session: requests.Session,
        start: dt.datetime,
        end: dt.datetime,
    ) -> str:
        self._request_count += 1

        params = {
            "format": "csv-stats",
            "idAssembly": str(self._assembly_id),
            "idDeviceSet": str(self._device_set_id),
            "intervalFrom": start.strftime("%d.%m.%Y %H:%M"),
            "intervalTo": end.strftime("%d.%m.%Y %H:%M"),
            "compareFrom": "",
            "opmId": "",
            "electrometerId": str(self._electrometer_id),
            "splitStrategy": "",
        }

        r = session.get(EXPORT_BASE_URL, params=params, timeout=60)
        r.raise_for_status()
        return r.text

    def _download_csv(self, start: dt.datetime, end: dt.datetime) -> str:
        """Fallback režim – vytvoří vlastní session, přihlásí se a stáhne CSV."""
        with closing(self.create_logged_session()) as session:
            return self._download_csv_with_session(session, start, end)

    # ----------------------------------------------------------------------
    # PARSE CSV
    # ----------------------------------------------------------------------

    @staticmethod
    def parse_kwh_from_csv(csv: str) -> float:
        lines = csv.splitlines()
        if len(lines) < 2:
            return 0.0

        header = [h.strip('"\ufeff ') for h in lines[0].split(";")]
        row = [d.strip('"\ufeff ') for d in lines[1].split(";")]

        normalized = [h.lower().replace(" ", "") for h in header]

        try:
            idx = next(i for i, h in enumerate(normalized) if "celkemvintervalu" in h)
        except StopIteration:
            try:
                idx = next(i for i, h in enumerate(normalized) if h == "celkem")
            except StopIteration:
                return 0.0

        raw = row[idx].lower().replace("kwh", "").replace(" ", "")

        if "," in raw and "." in raw:
            if raw.rfind(".") > raw.rfind(","):
                raw = raw.replace(",", "")
            else:
                raw = raw.replace(".", "").replace(",", ".")
        elif "," in raw:
            raw = raw.replace(",", ".")

        try:
            return float(raw)
        except Exception:
            return 0.0

    # ----------------------------------------------------------------------
    # PUBLIC API
    # ----------------------------------------------------------------------

    def get_day_consumption(
        self,
        date: dt.date,
        session: requests.Session | None = None,
    ) -> float:
        start = dt.datetime(date.year, date.month, date.day)
        end = start + dt.timedelta(days=1)

        if session is not None:
            return self.parse_kwh_from_csv(
                self._download_csv_with_session(session, start, end)
            )

        return self.parse_kwh_from_csv(self._download_csv(start, end))

    def get_month_consumption(
        self,
        year: int,
        month: int,
        session: requests.Session | None = None,
    ) -> float:
        start = dt.datetime(year, month, 1)
        end = (
            dt.datetime(year + 1, 1, 1)
            if month == 12
            else dt.datetime(year, month + 1, 1)
        )

        if session is not None:
            return self.parse_kwh_from_csv(
                self._download_csv_with_session(session, start, end)
            )

        return self.parse_kwh_from_csv(self._download_csv(start, end))

    # ----------------------------------------------------------------------
    # DETAILED DATA (JSON table endpoint)
    # ----------------------------------------------------------------------

    def _get_table(
        self,
        session: requests.Session,
        assembly_id: int,
        start: dt.datetime,
        end: dt.datetime,
    ) -> dict:
        """Fetch one assembly as a JSON table (same endpoint the PND web UI uses)."""
        self._request_count += 1

        body = {
            "format": "table",
            "idAssembly": assembly_id,
            "idDeviceSet": self._device_set_id,
            "intervalFrom": start.strftime("%d.%m.%Y %H:%M"),
            "intervalTo": end.strftime("%d.%m.%Y %H:%M"),
            "compareFrom": None,
            "opmId": None,
            "electrometerId": str(self._electrometer_id),
        }

        r = session.post(DATA_URL, json=body, timeout=60)
        r.raise_for_status()
        return r.json()

    def get_consumption_profile(
        self,
        session: requests.Session,
        start: dt.datetime,
        end: dt.datetime,
    ) -> list[tuple[dt.datetime, float | None]]:
        """Return the 15-minute consumption profile between start and end.

        Each item is (interval end as naive local time, average power in kW).
        The power is None when PND has no valid value for that interval yet.
        """
        result: list[tuple[dt.datetime, float | None]] = []
        # Ask for one week at a time to keep every request small.
        chunk_start = start
        while chunk_start < end:
            chunk_end = min(chunk_start + dt.timedelta(days=7), end)
            result.extend(self._get_profile_chunk(session, chunk_start, chunk_end))
            chunk_start = chunk_end
        return result

    def _get_profile_chunk(
        self,
        session: requests.Session,
        start: dt.datetime,
        end: dt.datetime,
    ) -> list[tuple[dt.datetime, float | None]]:
        data = self._get_table(session, ASSEMBLY_PROFILE_CONSUMPTION, start, end)
        if not data.get("hasData"):
            return []

        columns = data.get("columns") or []
        value_col = next(
            (c["id"] for c in columns if str(c.get("name", "")).startswith("+A")),
            None,
        )
        if value_col is None:
            raise RuntimeError("PND profile: missing +A column")

        result: list[tuple[dt.datetime, float | None]] = []
        for row in data.get("values") or []:
            ts = parse_pnd_timestamp(row["1000"]["v"])
            cell = row.get(value_col) or {}
            value = parse_pnd_number(cell.get("v"))
            if cell.get("s") == STATUS_MISSING:
                value = None
            result.append((ts, value))
        return result

    def get_daily_registers(
        self,
        session: requests.Session,
        start: dt.datetime,
        end: dt.datetime,
    ) -> list[tuple[dt.date, dict[str, float]]]:
        """Return end-of-day meter registers between start and end.

        Each item is (measured day, {"total": kWh, "vt": kWh, "nt": kWh}).
        Days without a valid reading are left out.
        """
        data = self._get_table(session, ASSEMBLY_DAILY_REGISTERS, start, end)
        if not data.get("hasData"):
            return []

        keys: dict[str, str] = {}
        for column in data.get("columns") or []:
            name = str(column.get("name", "")).split("/")[0].strip()
            if name == "+E":
                keys[column["id"]] = "total"
            elif name == "+E_VT":
                keys[column["id"]] = "vt"
            elif name == "+E_NT":
                keys[column["id"]] = "nt"

        result: list[tuple[dt.date, dict[str, float]]] = []
        for row in data.get("values") or []:
            # A register stamped "dd.mm.yyyy 24:00" is the reading at the end of that day.
            ts = parse_pnd_timestamp(row["1000"]["v"])
            day = (ts - dt.timedelta(minutes=1)).date()
            reading: dict[str, float] = {}
            for col_id, key in keys.items():
                cell = row.get(col_id) or {}
                value = parse_pnd_number(cell.get("v"))
                if value is not None and cell.get("s") != STATUS_MISSING:
                    reading[key] = value
            if "total" in reading:
                result.append((day, reading))
        return result

    def get_year_consumption(
        self,
        year: int,
        session: requests.Session | None = None,
    ) -> float:
        total = 0.0
        for month in range(1, 13):
            total += self.get_month_consumption(year, month, session=session)
        return total
