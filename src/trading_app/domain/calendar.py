"""NYSE (XNYS) session calendar helpers built on ``exchange_calendars``."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd

from trading_app.errors import DataIntegrityError

NEW_YORK = ZoneInfo("America/New_York")
REGULAR_CLOSE_ET = time(16, 0)


def _ts(day: date) -> pd.Timestamp:
    return pd.Timestamp(day)


def _months_back(year: int, month: int, k: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) - k
    return total // 12, total % 12 + 1


class NyseCalendar:
    """Thin, date-based facade over the XNYS calendar."""

    def __init__(self, start: str = "1995-01-01") -> None:
        self._cal = xcals.get_calendar("XNYS", start=start)

    @property
    def first_session(self) -> date:
        return self._cal.first_session.date()  # type: ignore[no-any-return]

    @property
    def last_session(self) -> date:
        return self._cal.last_session.date()  # type: ignore[no-any-return]

    def _check_bounds(self, day: date) -> None:
        if not (self.first_session <= day <= self.last_session):
            raise DataIntegrityError(
                f"{day} outside calendar bounds {self.first_session}..{self.last_session}",
                reason_code="CALENDAR_OUT_OF_RANGE",
            )

    def is_session(self, day: date) -> bool:
        if not (self.first_session <= day <= self.last_session):
            return False
        return bool(self._cal.is_session(_ts(day)))

    def sessions_in_month(self, year: int, month: int) -> list[date]:
        start = date(year, month, 1)
        end = (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        self._check_bounds(start)
        self._check_bounds(end)
        return [s.date() for s in self._cal.sessions_in_range(_ts(start), _ts(end))]

    def sessions_in_range(self, start: date, end: date) -> list[date]:
        lo = max(start, self.first_session)
        hi = min(end, self.last_session)
        if lo > hi:
            return []
        return [s.date() for s in self._cal.sessions_in_range(_ts(lo), _ts(hi))]

    def last_session_of_month(self, year: int, month: int) -> date:
        sessions = self.sessions_in_month(year, month)
        if not sessions:
            raise DataIntegrityError(f"no NYSE sessions in {year}-{month:02d}")
        return sessions[-1]

    def first_session_of_month(self, year: int, month: int) -> date:
        sessions = self.sessions_in_month(year, month)
        if not sessions:
            raise DataIntegrityError(f"no NYSE sessions in {year}-{month:02d}")
        return sessions[0]

    def is_last_session_of_month(self, day: date) -> bool:
        return self.is_session(day) and self.last_session_of_month(day.year, day.month) == day

    def lookback_anchor(self, as_of: date, months_back: int) -> date:
        """Last session of the month ``months_back`` months before ``as_of``'s month."""
        year, month = _months_back(as_of.year, as_of.month, months_back)
        return self.last_session_of_month(year, month)

    def next_session(self, day: date) -> date:
        self._check_bounds(day)
        if self.is_session(day):
            return self._cal.next_session(_ts(day)).date()  # type: ignore[no-any-return]
        return self._cal.date_to_session(_ts(day), direction="next").date()  # type: ignore[no-any-return]

    def previous_session(self, day: date) -> date:
        self._check_bounds(day)
        if self.is_session(day):
            return self._cal.previous_session(_ts(day)).date()  # type: ignore[no-any-return]
        return self._cal.date_to_session(_ts(day), direction="previous").date()  # type: ignore[no-any-return]

    def session_close(self, day: date) -> datetime:
        """Session close as an aware UTC datetime."""
        if not self.is_session(day):
            raise DataIntegrityError(f"{day} is not an NYSE session")
        close = self._cal.session_close(_ts(day))
        return close.to_pydatetime().astimezone(UTC)  # type: ignore[no-any-return]

    def session_open(self, day: date) -> datetime:
        if not self.is_session(day):
            raise DataIntegrityError(f"{day} is not an NYSE session")
        opened = self._cal.session_open(_ts(day))
        return opened.to_pydatetime().astimezone(UTC)  # type: ignore[no-any-return]

    def is_early_close(self, day: date) -> bool:
        if not self.is_session(day):
            return False
        return self.session_close(day).astimezone(NEW_YORK).time() < REGULAR_CLOSE_ET

    def month_end_sessions(self, start: date, end: date) -> list[date]:
        """Every month's last session whose date lies in ``[start, end]``."""
        result: list[date] = []
        year, month = start.year, start.month
        while date(year, month, 1) <= end:
            try:
                last = self.last_session_of_month(year, month)
            except DataIntegrityError:
                last = None
            if last is not None and start <= last <= end:
                result.append(last)
            year, month = _months_back(year, month, -1)
        return result


@lru_cache(maxsize=1)
def get_calendar() -> NyseCalendar:
    """Process-wide cached calendar (construction costs ~1s)."""
    return NyseCalendar()


def et_date(moment: datetime) -> date:
    if moment.tzinfo is None:
        raise ValueError("naive datetimes are not allowed; use timezone-aware UTC")
    return moment.astimezone(NEW_YORK).date()
