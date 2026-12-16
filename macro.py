"""Extract confirmed rate and inflation figures from official release feeds."""

import calendar
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlsplit

import requests

from models import Candidate


LOG = logging.getLogger(__name__)
_MONTHS = {name.lower(): number for number, name in enumerate(calendar.month_name) if name}
_MONTH_PATTERN = "|".join(_MONTHS)
_CPI_PERIOD = re.compile(rf"\b(?:in|for)\s+({_MONTH_PATTERN})\b", re.I)
_CPI_RELEASE_PERIOD = re.compile(rf"\bconsumer price index\s*[-–—]\s*({_MONTH_PATTERN})\s+(\d{{4}})\b", re.I)
_PCE_RELEASE = re.compile(rf"personal income and outlays,\s+({_MONTH_PATTERN})\s+(\d{{4}})", re.I)

# Fed statements use both decimal ranges and mixed fractions such as 3-3/4.
_RATE_NUMBER = r"(?:\d+\s*(?:[-–]\s*|\s+)\d+/[1-9]\d*|\d+/[1-9]\d*|\d+(?:\.\d+)?)"
_PERCENT_UNIT = r"(?:percent|%)"
_FED_DECISION = re.compile(
    rf"\bcommittee\s+(?:has\s+)?(?:decided|voted(?:\s+unanimously)?)\s+to\s+"
    rf"(?P<action>maintain|hold|keep|raise|increase|lower|reduce|cut)\s+(?:its|the)\s+"
    rf"target range for the federal funds rate\s+"
    rf"(?:by\s+(?P<delta>{_RATE_NUMBER})\s+(?P<unit>percentage points?|basis points?)\s+)?"
    rf"(?:at|to)\s+(?P<lower>{_RATE_NUMBER})\s*(?:{_PERCENT_UNIT}\s*)?"
    rf"(?:to|[-–—])\s*(?P<upper>{_RATE_NUMBER})\s*{_PERCENT_UNIT}",
    re.I,
)
_RATE_FRACTIONS = str.maketrans({"¼": " 1/4", "½": " 1/2", "¾": " 3/4", "⁄": "/"})

_CHANGE = (
    r"(?:(?P<move>increased|rose|advanced|up|decreased|fell|declined|down)\s+"
    rf"(?P<value>[+-]?\d+(?:\.\d+)?)\s*{_PERCENT_UNIT}|"
    r"(?P<flat>(?:was|were|remained)\s+unchanged))"
)
_CPI_HEAD = r"(?:consumer price index for all urban consumers(?:\s*\(cpi-u\))?|cpi for all items)"
_CPI_CORE = r"(?:the index for all items less food and energy|the all items less food and energy index)"
_CPI_ANNUAL = r"\s+(?:over|for|from)\s+(?:the\s+)?(?:(?:last|past)\s+)?(?:12\s+months|(?:one\s+)?year)\b"
_CPI_HEAD_MOM = re.compile(rf"\b{_CPI_HEAD}\s+{_CHANGE}(?!{_CPI_ANNUAL})", re.I)
_CPI_CORE_MOM = re.compile(rf"\b{_CPI_CORE}\s+{_CHANGE}(?!{_CPI_ANNUAL})", re.I)
_CPI_HEAD_YOY = re.compile(
    rf"\bover the (?:last|past) 12 months,\s+the all items index\s+{_CHANGE}", re.I,
)
_CPI_HEAD_YOY_REVERSED = re.compile(rf"\bthe all items index\s+{_CHANGE}{_CPI_ANNUAL}", re.I)
_CPI_ANNUAL_TAIL = re.compile(rf"\b{_CHANGE}{_CPI_ANNUAL}", re.I)
_CPI_CORE_YOY = re.compile(rf"\b{_CPI_CORE}\s+{_CHANGE}{_CPI_ANNUAL}", re.I)
_CPI_YOY_NOT_PUBLISHED = re.compile(r"\bcannot publish 12-month percent changes\b", re.I)
_PCE_MOM = re.compile(
    rf"\bfrom the (?:preceding|previous) month,\s+the pce price index(?:\s+for (?:{_MONTH_PATTERN}))?\s+{_CHANGE}",
    re.I,
)
_PCE_YOY = re.compile(
    rf"\bfrom (?:the same month )?one year ago,\s+the pce price index(?:\s+for (?:{_MONTH_PATTERN}))?\s+{_CHANGE}",
    re.I,
)
_PCE_CORE = re.compile(rf"^\s*\.?\s*excluding food and energy,\s+the pce price index\s+(?:also\s+)?{_CHANGE}", re.I)


@dataclass(frozen=True)
class _RateDecision:
    lower: Decimal
    upper: Decimal
    action: str
    delta_bp: Decimal | None


@dataclass(frozen=True)
class _InflationPrint:
    mom: Decimal | None = None
    yoy: Decimal | None = None
    core_mom: Decimal | None = None
    core_yoy: Decimal | None = None
    unavailable_yoy: bool = False


def _rate_number(value: str) -> Decimal:
    if "/" not in value:
        return Decimal(value)
    parts = re.split(r"[-–\s]+", value.strip())
    numerator, denominator = parts[-1].split("/")
    mixed_integer = Decimal(parts[0]) if len(parts) > 1 else Decimal(0)
    return mixed_integer + Decimal(numerator) / Decimal(denominator)


def _fed_decision(text: str) -> _RateDecision | None:
    match = _FED_DECISION.search(text.translate(_RATE_FRACTIONS))
    if match is None:
        return None
    lower, upper = _rate_number(match["lower"]), _rate_number(match["upper"])
    if not 0 <= lower <= upper:
        return None
    action = match["action"].lower()
    if action in {"maintain", "hold", "keep"}:
        return _RateDecision(lower, upper, "holds", Decimal(0))
    verb = "raises" if action in {"raise", "increase"} else "cuts"
    amount = _rate_number(match["delta"]) if match["delta"] else None
    if amount is not None and match["unit"].lower().startswith("percentage"):
        amount *= 100
    return _RateDecision(lower, upper, verb, amount)


def _change(match: re.Match | None) -> Decimal | None:
    if match is None:
        return None
    if match["flat"]:
        return Decimal(0)
    value = Decimal(match["value"])
    return -abs(value) if match["move"].lower() in {"declined", "decreased", "down", "fell"} else value


def _cpi_print(text: str) -> _InflationPrint:
    report = _CPI_RELEASE_PERIOD.search(text)
    if report:
        text = text[report.end():]
    text = re.split(r"\bTable A\.", text, maxsplit=1, flags=re.I)[0][:6000]
    core = _CPI_CORE_MOM.search(text)
    lead = text[:core.start()] if core else text
    # The feed often puts the annual figure in the same sentence as the monthly figure.
    yoy = (
        _change(_CPI_HEAD_YOY.search(text) or _CPI_HEAD_YOY_REVERSED.search(text))
        if report else _change(_CPI_ANNUAL_TAIL.search(lead))
    )
    core_yoy = _change(_CPI_CORE_YOY.search(text))
    if core_yoy is None and core and not report:
        core_sentence = re.split(r"(?<=[^0-9])\.\s+", text[core.start():], maxsplit=1)[0]
        core_yoy = _change(_CPI_ANNUAL_TAIL.search(core_sentence))
    return _InflationPrint(
        mom=_change(_CPI_HEAD_MOM.search(text)),
        yoy=yoy,
        core_mom=_change(core),
        core_yoy=core_yoy,
        unavailable_yoy=bool(_CPI_YOY_NOT_PUBLISHED.search(text)),
    )


def _pce_print(text: str) -> _InflationPrint:
    mom = _PCE_MOM.search(text)
    yoy = _PCE_YOY.search(text)
    return _InflationPrint(
        mom=_change(mom),
        yoy=_change(yoy),
        core_mom=_change(_PCE_CORE.match(text[mom.end():])) if mom else None,
        core_yoy=_change(_PCE_CORE.match(text[yoy.end():])) if yoy else None,
    )


def _source_series(entry: Candidate) -> str:
    if not entry.verified or entry.published_at is None or entry.published_at.utcoffset() is None:
        return ""
    parsed = urlsplit(entry.url)
    if parsed.scheme != "https" or parsed.username:
        return ""
    host = parsed.hostname
    if entry.entity == "Fed Rate" and host in {"federalreserve.gov", "www.federalreserve.gov"}:
        if re.fullmatch(r"(?:Federal Reserve issues )?FOMC statement", entry.title, re.I):
            if re.fullmatch(r"/newsevents/pressreleases/monetary\d{8}[a-z]\.htm", parsed.path):
                return "fomc"
    if entry.entity == "US Inflation":
        if host in {"bls.gov", "www.bls.gov"} and re.fullmatch(
            r"/news\.release/(?:archives/cpi_\d{8}|cpi(?:\.nr0)?)\.htm", parsed.path,
        ):
            return "cpi"
        if host in {"bea.gov", "www.bea.gov"} and _PCE_RELEASE.fullmatch(entry.title):
            if re.fullmatch(r"/news/\d{4}/personal-income-and-outlays-[a-z]+-\d{4}", parsed.path):
                return "pce"
    return ""


def _period(entry: Candidate, series: str, document: str = "") -> date | None:
    if series == "pce":
        match = _PCE_RELEASE.fullmatch(entry.title)
        return date(int(match[2]), _MONTHS[match[1].lower()], 1) if match else None
    if match := _CPI_RELEASE_PERIOD.search(document):
        return date(int(match[2]), _MONTHS[match[1].lower()], 1)
    if match := _CPI_PERIOD.search(entry.title):
        month = _MONTHS[match[1].lower()]
        published = entry.published_at
        return date(published.year - (month > published.month), month, 1)
    return None


def _load_document(entry: Candidate, load_text: Callable[[str], str]) -> str:
    try:
        return load_text(entry.url)
    except (requests.RequestException, ValueError):
        # Other feeds can report the event if the official website is temporarily unavailable.
        return ""


def _prior_release(entries: list[Candidate], current: date, series: str) -> Candidate | None:
    prior_date = (current - timedelta(days=1)).replace(day=1)
    return next((entry for entry in entries if _period(entry, series) == prior_date), None)


def _format_fed(entry: Candidate, older: list[Candidate], load_text: Callable[[str], str]) -> str:
    decision = _fed_decision(_load_document(entry, load_text))
    if decision is None:
        return ""
    target = f"{decision.lower:.2f}%–{decision.upper:.2f}%"
    if decision.action == "holds":
        return f"Fed holds at {target} (0 bp change)"
    delta = decision.delta_bp
    if delta is None and older:
        prior = _fed_decision(_load_document(older[0], load_text))
        if prior:
            change = decision.upper - prior.upper
            same_change = change == decision.lower - prior.lower
            expected_direction = change > 0 if decision.action == "raises" else change < 0
            if same_change and expected_direction:
                delta = abs(change) * 100
    if delta is None:
        return f"Fed {decision.action} target range to {target}"
    return f"Fed {decision.action} {delta.normalize():f} bp to {target}"


def _format_percent(current: Decimal, prior: Decimal | None, unit: str, *, signed: bool = False) -> str:
    spec = "+.1f" if signed else ".1f"
    value = f"{current:{spec}}% {unit}"
    return f"{value} (was {prior:{spec}}%)" if prior is not None else value


def _inflation_alert(
    entry: Candidate, entries: list[Candidate], series: str, load_text: Callable[[str], str],
) -> tuple[str, date] | None:
    document = _load_document(entry, load_text)
    period = _period(entry, series, document)
    if period is None:
        return None
    parse = _cpi_print if series == "cpi" else _pce_print
    current = parse(document or entry.summary)
    if current.mom is None and current.yoy is None:
        return None
    previous = _InflationPrint()
    if prior := _prior_release(entries, period, series):
        previous = parse(prior.summary)
        needs_annual = current.yoy is not None and previous.yoy is None
        if needs_annual:
            previous_doc = _load_document(prior, load_text)
            if previous_doc:
                previous = parse(previous_doc)
    label = f"{calendar.month_abbr[period.month]} {series.upper()}"
    parts = []
    if current.yoy is not None:
        parts.append(_format_percent(current.yoy, previous.yoy, "YoY"))
        if current.core_yoy is not None:
            parts.append(f"core {_format_percent(current.core_yoy, previous.core_yoy, 'YoY')}")
    if current.mom is not None:
        prior_mom = previous.mom if current.yoy is None else None
        parts.append(_format_percent(current.mom, prior_mom, "MoM", signed=True))
        if current.yoy is None and current.core_mom is not None:
            parts.append(f"core {_format_percent(current.core_mom, None, 'MoM', signed=True)}")
    if current.yoy is None and current.unavailable_yoy:
        parts.append("YoY unavailable")
    return f"{label} {', '.join(parts)}", period


def fresh_unparsed_release(records: list[Candidate], now: datetime, *, max_age_minutes: int) -> bool:
    """True when a fresh official release is in the feed but produced no alert."""
    cutoff = now - timedelta(minutes=max_age_minutes)
    latest = now + timedelta(minutes=5)
    return any(
        _source_series(record) and cutoff <= record.published_at <= latest
        for record in records
    )


def macro_candidates(
    records: list[Candidate], now: datetime, *, max_age_minutes: int, load_text: Callable[[str], str],
) -> list[Candidate]:
    """Enrich the newest fresh release per official series and retain its original link."""
    cutoff = now - timedelta(minutes=max_age_minutes)
    latest = now + timedelta(minutes=5)
    series_records: dict[str, list[Candidate]] = {}
    for record in records:
        if series := _source_series(record):
            series_records.setdefault(series, []).append(record)

    alerts = []
    for series, entries in series_records.items():
        entries.sort(key=lambda record: record.published_at, reverse=True)
        fresh = [entry for entry in entries if cutoff <= entry.published_at <= latest]
        if not fresh:
            continue
        current = fresh[0]
        older = [entry for entry in entries if entry.published_at < current.published_at]
        if series == "fomc":
            title = _format_fed(current, older, load_text)
            if not title:
                LOG.warning("Official FOMC statement did not yield a target range.")
                continue
            release_id = current.published_at.date().isoformat()
        else:
            inflation = _inflation_alert(current, older, series, load_text)
            if inflation is None:
                LOG.warning("Official %s release did not yield inflation figures.", series.upper())
                continue
            title, period = inflation
            release_id = period.strftime("%Y-%m")
        alerts.append(replace(current, title=title, kind="macro", summary="", external_id=f"{series}:{release_id}"))
    return alerts
