"""RFC 9110 Retry-After parser for Notification HTTP revalidation."""

import re
from datetime import UTC, datetime, timedelta

import httpx

from notification.delivery.domain import values as v

_MON_NAMES = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
_SD_NAMES = "Mon Tue Wed Thu Fri Sat Sun".split()
_LD_NAMES = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()
_MONTHS: dict[str, int] = {name: idx for idx, name in enumerate(_MON_NAMES, 1)}
_SHORT_DAYS: dict[str, int] = {name: idx for idx, name in enumerate(_SD_NAMES)}
_LONG_DAYS: dict[str, int] = {name: idx for idx, name in enumerate(_LD_NAMES)}
_MON, _SD, _LD = "|".join(_MON_NAMES), "|".join(_SD_NAMES), "|".join(_LD_NAMES)
_TIME = r"([0-9]{2}):([0-9]{2}):([0-9]{2})"
_IMF_RE = re.compile(rf"^({_SD}), ([0-9]{{2}}) ({_MON}) ([0-9]{{4}}) {_TIME} GMT$")
_RFC850_RE = re.compile(rf"^({_LD}), ([0-9]{{2}})-({_MON})-([0-9]{{2}}) {_TIME} GMT$")
_ASCTIME_RE = re.compile(
    rf"^({_SD}) ({_MON}) ([0-9]{{2}}| [0-9]) {_TIME} ([0-9]{{4}})$"
)


def _expand_two_digit_year(
    yy: int, month: int, day: int, h: int, m: int, s: int, now: datetime
) -> int:
    year = (now.year // 100) * 100 + yy
    md_hms = (month, day, h, m, s)
    now_md_hms = (now.month, now.day, now.hour, now.minute, now.second)
    if year - now.year > 50 or (year - now.year == 50 and md_hms > now_md_hms):
        return year - 100
    if now.year - year > 50 or (now.year - year == 50 and md_hms <= now_md_hms):
        return year + 100
    return year


def _build_date(
    weekday: int, year: int, month: str, day: int, h: int, m: int, s: int
) -> datetime | None:
    try:
        dt = datetime(year, _MONTHS[month], day, h, m, s, tzinfo=UTC)
    except ValueError:
        return None
    return dt if dt.weekday() == weekday else None


def _parse_http_date(raw: str, now: datetime) -> datetime | None:
    if m := _IMF_RE.fullmatch(raw):
        wd, dd, mon, yyyy, hh, mm, ss = m.groups()
        return _build_date(
            _SHORT_DAYS[wd], int(yyyy), mon, int(dd), int(hh), int(mm), int(ss)
        )
    if m := _RFC850_RE.fullmatch(raw):
        wd, dd, mon, yy, hh, mm, ss = m.groups()
        day, h, mi, s = int(dd), int(hh), int(mm), int(ss)
        year = _expand_two_digit_year(int(yy), _MONTHS[mon], day, h, mi, s, now)
        return _build_date(_LONG_DAYS[wd], year, mon, day, h, mi, s)
    if m := _ASCTIME_RE.fullmatch(raw):
        wd, mon, dd, hh, mm, ss, yyyy = m.groups()
        return _build_date(
            _SHORT_DAYS[wd], int(yyyy), mon, int(dd.strip()), int(hh), int(mm), int(ss)
        )
    return None


def parse_retry_after(headers: httpx.Headers, now: datetime) -> timedelta | None:
    values = headers.get_list("retry-after")
    if len(values) != 1:
        return None
    raw = values[0].strip()
    if not raw or not raw.isascii():
        return None
    if raw.isdigit():
        normalized = raw.lstrip("0") or "0"
        if len(normalized) > 14:
            return None
        try:
            return timedelta(seconds=int(normalized))
        except OverflowError:
            return None
    now_utc = v.utc(now)
    parsed = _parse_http_date(raw, now_utc)
    if parsed is None:
        return None
    delta = parsed - now_utc
    return timedelta(0) if delta < timedelta(0) else delta
