from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from trading_app.domain.calendar import NEW_YORK, et_date, get_calendar
from trading_app.errors import DataIntegrityError

cal = get_calendar()


def test_last_session_of_month_skips_weekend() -> None:
    # 31 Oct 2026 is a Saturday.
    assert cal.last_session_of_month(2026, 10) == date(2026, 10, 30)


def test_last_session_of_month_skips_holiday() -> None:
    # March 2024 ends on Good Friday (29 March 2024), a market holiday.
    assert cal.last_session_of_month(2024, 3) == date(2024, 3, 28)


def test_first_session_of_month_skips_new_year() -> None:
    assert cal.first_session_of_month(2027, 1) == date(2027, 1, 4)  # 1 Jan Fri holiday


def test_leap_year_february() -> None:
    assert cal.last_session_of_month(2024, 2) == date(2024, 2, 29)
    assert cal.last_session_of_month(2026, 2) == date(2026, 2, 27)


def test_holidays_are_not_sessions() -> None:
    assert not cal.is_session(date(2026, 12, 25))
    assert not cal.is_session(date(2026, 11, 26))  # Thanksgiving
    assert not cal.is_session(date(2026, 7, 3))  # Independence Day observed
    assert cal.is_session(date(2026, 12, 24))


@pytest.mark.parametrize(
    "day",
    [date(2026, 11, 27), date(2026, 12, 24), date(2025, 7, 3)],
)
def test_early_closes(day: date) -> None:
    assert cal.is_early_close(day)
    assert cal.session_close(day).astimezone(NEW_YORK).hour == 13


def test_regular_close_is_4pm_et_across_dst() -> None:
    winter = cal.session_close(date(2026, 12, 18))
    summer = cal.session_close(date(2026, 7, 15))
    assert winter.astimezone(NEW_YORK).hour == 16
    assert summer.astimezone(NEW_YORK).hour == 16
    assert winter.hour == 21 and summer.hour == 20  # UTC shifts with DST
    assert not cal.is_early_close(date(2026, 12, 18))


def test_is_last_session_of_month() -> None:
    assert cal.is_last_session_of_month(date(2026, 10, 30))
    assert not cal.is_last_session_of_month(date(2026, 10, 29))
    assert not cal.is_last_session_of_month(date(2026, 10, 31))


def test_lookback_anchors_cross_year_boundary() -> None:
    as_of = date(2026, 1, 30)
    assert cal.lookback_anchor(as_of, 1) == date(2025, 12, 31)
    assert cal.lookback_anchor(as_of, 3) == date(2025, 10, 31)
    assert cal.lookback_anchor(as_of, 6) == date(2025, 7, 31)
    assert cal.lookback_anchor(as_of, 12) == date(2025, 1, 31)


def test_next_and_previous_session() -> None:
    assert cal.next_session(date(2026, 10, 30)) == date(2026, 11, 2)
    assert cal.next_session(date(2026, 12, 24)) == date(2026, 12, 28)
    assert cal.next_session(date(2026, 12, 25)) == date(2026, 12, 28)
    assert cal.previous_session(date(2026, 11, 2)) == date(2026, 10, 30)
    assert cal.previous_session(date(2026, 12, 26)) == date(2026, 12, 24)


def test_month_end_sessions() -> None:
    ends = cal.month_end_sessions(date(2026, 1, 1), date(2026, 4, 30))
    assert ends == [date(2026, 1, 30), date(2026, 2, 27), date(2026, 3, 31), date(2026, 4, 30)]


def test_session_close_rejects_non_session() -> None:
    with pytest.raises(DataIntegrityError):
        cal.session_close(date(2026, 12, 25))


def test_et_date_rejects_naive_and_converts() -> None:
    with pytest.raises(ValueError):
        et_date(datetime(2026, 1, 1, 12))
    assert et_date(datetime(2026, 11, 3, 3, 0, tzinfo=UTC)) == date(2026, 11, 2)
