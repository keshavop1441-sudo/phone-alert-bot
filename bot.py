#!/usr/bin/env python3
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import inspect
import logging
import os
import re
import sqlite3
import sys
import threading
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import urlsplit

import requests

import config as _config
from config import (
    BRAND_SOCIAL_ACCOUNTS,
    ConfigurationError,
    MAJOR_NEWS_MAX_AGE_MINUTES,
    SOCIAL_ACCOUNTS,
    SPEAKER_LABELS,
    Settings,
)
from filters import (
    INLINE_URL,
    ImportanceFilter,
    _clean_url,
    _digest,
    alert_actor_is_wrong,
    _pointless_follow_on,
    classify,
    plain_event_text,
)
from models import Alert, Candidate, EarningsEvent
from notifier import (
    DeliveryDeferred,
    DeliveryError,
    Notifier,
    _extract_unfamiliar_targets,
    _format_gloss_sentence,
    _format_speaker_heading,
    _ntfy_body,
    _ntfy_title,
    _plain_english,
    phone_line_is_cheap,
    _rewrite_first_person_detail,
    _select_best_detail,
    _target_already_explained,
)
import desk as _desk
import editor as _editor
import sources as _sources
from sources import get_sources
from state import AlertState, SIMILAR_MIN_SHARED, keys_are_repeat, tokens_similar


LOG = logging.getLogger("phone-alerts")
# (label hours, window opens before start, window closes before start). Live polls run about
# hourly, so each window is wider than an hour; reminder keys stop a second send in the same window.
REMINDER_WINDOWS = (
    (24, timedelta(hours=24), timedelta(hours=22, minutes=45)),
    (1, timedelta(minutes=90), timedelta(minutes=15)),
)
# The owner reads alerts in India, which has no daylight saving time.
REMINDER_DISPLAY_TZ = timezone(timedelta(hours=5, minutes=30))
SOURCE_RANK = {"macro": -2, "status": -1, "regulator": 0, "filing": 1, "social": 2, "model": 3, "news": 4}
COMMENTATOR_MACRO_ENTITIES = frozenset({
    "Jim Cramer",
    "Michael Burry",
    "Donald Trump",
    "US Inflation",
    "Fed Rate",
})
MAX_ALERTS_PER_COMMENTATOR_RUN = 1
MAX_ALERTS_PER_COMPANY_RUN = 2
# One company can place a few real events, not the whole day. Twelve distinct events still fit.
MAX_ALERTS_PER_COMPANY_DAY = 3
_COMMENTATOR_DAY_CAP = {
    "Jim Cramer": 1,
    "Michael Burry": 1,
    "Donald Trump": 2,
}
# The bot stores no phone timezone. QUIET_HOURS_UTC is only a sleep window, so the
# budget is a rolling 24 hours per destination, the same window news_claims already uses.
# Twelve ordinary alerts, numbered by the hour they go out. Not 24, and not a burst.
DAILY_PHONE_BUDGET = 12
MAX_NEWS_PER_DAY = DAILY_PHONE_BUDGET
# One ordinary alert per clock hour. A missed hour is still one alert on the next
# poll. Tests may raise MAX_NEWS_PER_POLL when they need a larger batch in one call.
HOURLY_ALERTS_PER_SLOT = 1
MAX_NEWS_PER_POLL = HOURLY_ALERTS_PER_SLOT
# Kept so older call sites can still raise it. Ordinary alerts share the one budget of 12.
MAX_GENERAL_NEWS_PER_DAY = DAILY_PHONE_BUDGET
# Commentary must not fill an hour that has no new headline.
_COMMENTARY_CATEGORIES = frozenset({
    "JIM CRAMER", "MICHAEL BURRY", "TRUMP POST", "MARKET CALL",
})
# A concrete event can still be the hour's alert until it is a day old.
_CONCRETE_EVENT_CATEGORIES = frozenset({
    "REGULATORY", "FED RATE", "US INFLATION", "EARNINGS", "AI POLICY",
    "AI OUTAGE", "SUPPLY CHAIN", "SEC ACTION", "SEC 8-K", "SEC FILING",
    "AI ACCESS", "AI PRICING", "AI RELEASE", "PRODUCT / CHIP", "DEAL / M&A",
    "FUNDING", "GOVERNANCE", "MAJOR NEWS", "MEMORY PRICE", "AI LEAK", "TRUMP NEWS",
})
_VERIFIED_BACKLOG_CATEGORIES = _CONCRETE_EVENT_CATEGORIES | frozenset({"CONTROVERSY", "AI RESEARCH"})
# These critical categories are rare official events and may still ring after the
# budget is full. Other critical labels (a routine filing, a post, a commentator)
# take a normal slot so they cannot crowd out the day.
TRUE_URGENT_CATEGORIES = frozenset({
    "REGULATORY", "FED RATE", "US INFLATION", "EARNINGS", "AI POLICY",
    "AI OUTAGE", "SUPPLY CHAIN", "SEC ACTION",
})
MATERIAL_NEWS_CATEGORIES = frozenset({
    "AI ACCESS", "AI PRICING", "DEAL / M&A", "EARNINGS", "FUNDING", "MAJOR NEWS", "SUPPLY CHAIN",
    "MEMORY PRICE",
})

TIER1_PUBLISHERS = frozenset({
    "reuters",
    "bloomberg",
    "bloomberg news",
    "bloomberg law",
    "bloomberg businessweek",
    "wall street journal",
    "wsj",
    "financial times",
    "ft",
    "cnbc",
    "new york times",
    "nyt",
    "nytimes",
    "information",
    "theinformation",
    "techcrunch",
    "verge",
    "theverge",
    "ars technica",
    "arstechnica",
    "nikkei",
    "nikkei asia",
    "asia.nikkei",
    "south china morning post",
    "scmp",
    "associated press",
    "ap",
    "ap news",
    "apnews",
    "washington post",
    "washingtonpost",
    "barron's",
    "barrons",
    "wired",
    "semianalysis",
    "economist",
    "dow jones",
    "dow jones newswires",
    "bbc",
    "bbc news",
    "axios",
    "semafor",
    "politico",
})
TIER1_PUBLISHER_PREFIXES = (
    "reuters ",
    "bloomberg ",
    "cnbc ",
    "financial times ",
    "wall street journal ",
    "new york times ",
    "nikkei ",
    "associated press ",
)
AGGREGATOR_PUBLISHERS = frozenset({
    "yahoo",
    "yahoo finance",
    "yahoo! finance",
    "yahoo news",
    "yahoo tech",
    "yahoo entertainment",
    "finance.yahoo",
    "news.yahoo",
    "msn",
    "msn money",
    "aol",
    "aol finance",
    "marketwatch",
    "google news",
    "newsbreak",
    "flipboard",
    "smartnews",
    "apple news",
    "biztoc",
    "headtopics",
    "pressbee",
    "stocktwits",
    "benzinga",
    "investing",
    "tradingview",
    "seeking alpha",
    "motley fool",
    "tipranks",
    "zacks",
    "simply wall st",
    "marketbeat",
    "24/7 wall st.",
    "24/7 wall st",
    "investorplace",
    "gurufocus",
    "barchart",
    "insider monkey",
    "stocknews",
})
AGGREGATOR_PUBLISHER_PREFIXES = (
    "yahoo ",
    "yahoo!",
    "msn ",
    "aol ",
    "google news",
    "marketwatch ",
)

_STORY_TOKEN_RE = re.compile(r"\d+\.\d+|[a-z0-9]{2,}")
_STORY_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "over", "under",
    "after", "before", "about", "amid", "says", "said", "will", "would", "could",
    "should", "has", "have", "had", "was", "were", "are", "been", "being", "its",
    "their", "his", "her", "our", "your", "they", "them", "who", "what", "when",
    "where", "why", "how", "more", "most", "new", "now", "out", "off", "all",
    "but", "not", "can", "may", "than", "then", "also", "just", "only", "still",
    "here", "there", "some", "any", "each", "both", "few", "via", "per", "inc",
    "corp", "ltd", "llc", "co", "plc",
    "to", "of", "in", "on", "at", "by", "as", "an", "be", "is", "it", "or",
    "up", "if", "no", "so", "do", "we", "he", "my", "us", "vs",
})
_TOKEN_CANONICAL = {
    "acquires": "acquire",
    "acquired": "acquire",
    "acquiring": "acquire",
    "acquisition": "acquire",
    "acquisitions": "acquire",
    "buyout": "acquire",
    "takeover": "acquire",
    "buys": "buy",
    "buying": "buy",
    "bought": "buy",
    "purchases": "purchase",
    "purchased": "purchase",
    "purchasing": "purchase",
    "merges": "merge",
    "merged": "merge",
    "merging": "merge",
    "merger": "merge",
    "launches": "launch",
    "launched": "launch",
    "launching": "launch",
    "announces": "announce",
    "announced": "announce",
    "announcing": "announce",
    "announcement": "announce",
    "unveils": "unveil",
    "unveiled": "unveil",
    "unveiling": "unveil",
    "introduces": "introduce",
    "introduced": "introduce",
    "introducing": "introduce",
    "releases": "release",
    "released": "release",
    "releasing": "release",
    "invests": "invest",
    "invested": "invest",
    "investing": "invest",
    "investment": "invest",
    "investments": "invest",
    "partners": "partner",
    "partnered": "partner",
    "partnering": "partner",
    "partnership": "partner",
    "partnerships": "partner",
    "raises": "raise",
    "raised": "raise",
    "raising": "raise",
    "closes": "close",
    "closed": "close",
    "closing": "close",
    "completes": "complete",
    "completed": "complete",
    "completing": "complete",
    "files": "file",
    "filed": "file",
    "filing": "file",
    "filings": "file",
    "plans": "plan",
    "planned": "plan",
    "planning": "plan",
    "expands": "expand",
    "expanded": "expand",
    "expanding": "expand",
    "expansion": "expand",
    "settles": "settle",
    "settled": "settle",
    "settling": "settle",
    "settlement": "settle",
    "sues": "sue",
    "sued": "sue",
    "suing": "sue",
    "lawsuits": "lawsuit",
    "tariffs": "tariff",
    "chips": "chip",
    "models": "model",
    "labs": "lab",
    "layoffs": "layoff",
    "cuts": "cut",
    "cutting": "cut",
    "rises": "rise",
    "rising": "rise",
    "falls": "fall",
    "falling": "fall",
    "dips": "dip",
    "dipped": "dip",
    "pays": "pay",
    "paid": "pay",
    "wins": "win",
    "bans": "ban",
    "banned": "ban",
    "gpus": "gpu",
    "cpus": "cpu",
    "ipos": "ipo",
    "bn": "billion",
    "mn": "million",
    "tn": "trillion",
}
_ENTITY_EXTRA_TOKENS: dict[str, frozenset[str]] = {
    "Nvidia": frozenset({"nvda"}),
    "Amazon": frozenset({"amzn", "aws"}),
    "Alphabet / Google": frozenset({"googl", "goog", "deepmind"}),
    "Microsoft": frozenset({"msft"}),
    "OpenAI": frozenset({"chatgpt", "gpt"}),
    "Anthropic": frozenset({"claude"}),
    "Thinking Machines Lab": frozenset({"mira", "murati", "inkling", "tinker"}),
    "AMD": frozenset({"advanced", "micro", "device"}),
    "Intel": frozenset({"intc"}),
    "Micron": frozenset({"mu"}),
    "SK Hynix": frozenset({"hynix"}),
    "SanDisk": frozenset({"sndk"}),
    "Western Digital": frozenset({"wdc"}),
    "TSMC": frozenset({"tsm", "taiwan", "semiconductor"}),
    "Broadcom": frozenset({"avgo"}),
    "Alibaba": frozenset({"baba", "qwen"}),
    "Moonshot AI": frozenset({"kimi"}),
    "Zhipu AI": frozenset({"zhipu", "glm", "zai"}),
    "Michael Burry": frozenset({"scion"}),
    "US Inflation": frozenset({"cpi", "pce", "ppi"}),
    "Fed Rate": frozenset({"federal", "reserve", "fomc"}),
}
MAX_ENRICH_DECODES_PER_RUN = 15
MAX_SOCIAL_DECODES_PER_RUN = 10
MAX_MATCHED_DECODES_PER_RUN = 10
MAX_FINAL_LINK_DECODES_PER_RUN = 4
MAX_ARTICLE_SUMMARY_FETCHES_PER_RUN = 8
MAX_ENTITY_GLOSS_FETCHES_PER_RUN = 3
ARTICLE_SUMMARY_MIN_CHARS = 320
FUSED_SUMMARY_MAX_CHARS = 2400
_SPEAKER_LABEL_ALT = "|".join(
    re.escape(label) for label in sorted(set(SPEAKER_LABELS.values()), key=len, reverse=True)
)
_SPEAKER_PREFIX_RE = re.compile(
    rf"^(?:@[A-Za-z0-9_]{{1,15}}:\s*|"
    rf"(?:{_SPEAKER_LABEL_ALT})(?:\s*\([^)]{{1,30}}\))?:\s*|"
    rf"(?:{_SPEAKER_LABEL_ALT})(?:\s*\([^)]{{1,30}}\))?\s+"
    rf"(?:clarified|said|announced|confirmed|noted|added|warned|stated)(?:\s+that)?\s+)",
    re.I,
)
_SOCIAL_CLARIFY_LEAD_IN_RE = re.compile(
    r"^(?:@[A-Za-z0-9_]{1,15}:\s*)?"
    r"(?:just\s+to\s+make\s+clear\s+what\s+happened(?:\s+here)?|"
    r"just\s+to\s+be\s+clear(?:\s+here)?|"
    r"just\s+to\s+clarify(?:\s+what\s+happened(?:\s+here)?)?|"
    r"to\s+clarify(?:\s+what\s+happened(?:\s+here)?)?)\s*[:,\-–—]\s*",
    re.I,
)
_DETAIL_MD_LINE_QUOTE_RE = re.compile(r"(?m)^\s*(?:>\s*)+(?=[A-Za-z\"'“‘(\[])|^\s*>\s*$")
_DETAIL_MD_INLINE_QUOTE_RE = re.compile(r'(?<=[.!?:"”’)\]])\s+(?:>\s*)+(?=[A-Za-z"\'“‘(\[])')
_DETAIL_HN_PREFIX_RE = re.compile(r"(?i)^hacker\s+news(?:\s*\(\d+\s+points?\))?\.?\s*")
_DETAIL_WP_TAIL_RE = re.compile(r"(?i)\bthe\s+post\b.*?\bappeared\s+first\s+on\b.*$")
_DETAIL_TRAILING_NOISE_RE = re.compile(
    r"(?i)(?:\s*(?:\[\.{3}\]|\[…\]|\b(?:read\s+more|continue\s+reading|more)\s*(?:\.{3}|…)))+\s*$"
)
_SENTENCE_ABBREVIATIONS = frozenset({
    "u.s.", "u.k.", "u.n.", "e.u.", "mr.", "mrs.", "ms.", "dr.", "prof.", "sr.", "jr.",
    "inc.", "corp.", "ltd.", "co.", "vs.", "no.", "st.", "jan.", "feb.", "mar.", "apr.",
    "jun.", "jul.", "aug.", "sep.", "sept.", "oct.", "nov.", "dec.", "etc.", "e.g.", "i.e.",
    "approx.", "fig.", "al.",
})
_X_STATUS_RE = re.compile(r"^/([A-Za-z0-9_]{1,15})/status/(\d+)/?", re.I)
_X_HOSTS = frozenset({"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"})
_TRUTH_HOSTS = frozenset({"truthsocial.com", "www.truthsocial.com"})
_DEFAULT_AI_TRACKER_ACCOUNTS = frozenset({
    "testingcatalog", "legit_api", "btibor91", "scaling01", "kimmonismus",
})
_SOCIAL_SIGNAL_HINT_RE = re.compile(
    r"\b(?:launch(?:es|ed|ing)?|releas(?:e|es|ed|ing)|unveil(?:s|ed|ing)?|introduc(?:e|es|ed|ing)|"
    r"ship(?:s|ped|ping)?|roll(?:s|ing)?\s+out|now\s+(?:available|live)|available\s+now|out\s+now|"
    r"quotas?|resets?|usage|limits?|credits?|billing|pric(?:e|es|ing)|outage|incident|degraded|"
    r"leak(?:s|ed|ing)?|unreleased|codenam(?:e|ed|es)|spotted|preparing\s+to|"
    r"whistleblower|backlash|scandal|sabotag(?:e|ed|ing)|smuggl\w+|"
    r"tariff|short(?:s|ing)?|puts?|13f|buy(?:s|ing)?|sell(?:s|ing)?|bullish|bearish|crash|bubble|"
    r"antigravity|codex|claude|gemini|gpt|opus|sonnet|haiku|fable|mythos|"
    r"qwen|deepseek|kimi|glm|inkling|tinker|blackwell|rubin|hbm4|trainium|ironwood)\b",
    re.I,
)


def _normalize_publisher(source: str) -> str:
    cleaned = " ".join((source or "").replace("’", "'").replace("‘", "'").strip().casefold().split())
    if cleaned.startswith("www."):
        cleaned = cleaned[4:]
    for suffix in (".com", ".co.uk", ".org", ".net"):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)]
            break
    if cleaned.startswith("the "):
        cleaned = cleaned[4:]
    return cleaned.strip()


def _publisher_tier(source: str) -> int:
    name = _normalize_publisher(source)
    if not name:
        return 1
    if (
        name in AGGREGATOR_PUBLISHERS
        or name.startswith(AGGREGATOR_PUBLISHER_PREFIXES)
        or name.endswith(".yahoo")
        or " via yahoo" in name
        or " via msn" in name
    ):
        return 2
    if name in TIER1_PUBLISHERS or name.startswith(TIER1_PUBLISHER_PREFIXES):
        return 0
    return 1


def _normalize_story_token(token: str) -> str:
    canonical = _TOKEN_CANONICAL.get(token)
    if canonical is not None:
        return canonical
    if len(token) > 5 and token.endswith("ies") and token != "series":
        return token[:-3] + "y"
    if len(token) > 4 and token.endswith("s") and not token.endswith(("ss", "us", "is", "ies")):
        return token[:-1]
    return token


def _story_tokens(entity: str, title: str) -> frozenset[str]:
    entity_text = (entity or "").replace("’", "'").replace("‘", "'").casefold()
    excluded = set(_STORY_STOPWORDS)
    for raw in _STORY_TOKEN_RE.findall(entity_text):
        excluded.add(raw)
        excluded.add(_normalize_story_token(raw))
    for extra in _ENTITY_EXTRA_TOKENS.get(entity, ()):
        excluded.add(extra)
        excluded.add(_normalize_story_token(extra))
    title_text = _SPEAKER_PREFIX_RE.sub("", (title or "")).replace("’", "'").replace("‘", "'").casefold()
    tokens = set()
    for raw in _STORY_TOKEN_RE.findall(title_text):
        if raw in excluded:
            continue
        normalized = _normalize_story_token(raw)
        if len(normalized) >= 2 and normalized not in excluded:
            tokens.add(normalized)
    return frozenset(tokens)


def _known_in(seen: set[str]):
    def known(subset: tuple[str, ...]) -> bool:
        return bool(subset) and not seen.isdisjoint(subset)
    return known


def _local_repeat(alert: Alert, seen: set[str]) -> bool:
    known = _known_in(seen)
    if alert.superseded_by and known(alert.superseded_by):
        return True
    if alert.covered_releases and seen.issuperset(alert.covered_releases):
        return True
    return keys_are_repeat(alert.keys, known)


def _unseen_fact(alert: Alert, known) -> bool:
    facts = tuple(key for key in alert.keys if key.startswith("fact:"))
    return bool(facts) and any(not known((fact,)) for fact in facts)


def _stored_repeat(state: AlertState, channel: str, alert: Alert, now: datetime) -> bool:
    def known(subset: tuple[str, ...]) -> bool:
        return bool(subset) and state.seen_report(channel, subset, now)

    if alert.superseded_by and state.seen(channel, alert.superseded_by, now):
        return True
    if state.all_seen(channel, alert.covered_releases, now):
        return True
    return keys_are_repeat(alert.keys, known)


def _phone_alert_is_pointless(alert: Alert, line: str) -> bool:
    """A mis-tagged company, a follow-on, or a cheap line does not get the hour."""
    return (
        alert_actor_is_wrong(alert)
        or _pointless_follow_on(alert.title)
        or phone_line_is_cheap(line)
    )


def _uses_story_dedup(alert: Alert) -> bool:
    if any(key.startswith("story:project:") for key in alert.keys):
        return False
    if alert.category in {"AI ACCESS", "AI RELEASE", "AI POLICY", "FED RATE", "US INFLATION"} and any(
        key.startswith("event:") for key in alert.keys
    ):
        # A specific event identity can distinguish changes with nearly identical wording.
        return False
    return alert.category not in {"EARNINGS REMINDER", "TEST"}


def _story_scope(alert: Alert) -> str:
    return f"leak:{alert.entity}" if alert.category == "AI LEAK" else alert.entity


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class _ThreadSafeFeedCache:
    """Serialize SQLite HTTP conditional-GET cache access across fetch worker threads."""

    def __init__(self, state_path) -> None:
        self._state = AlertState(state_path)
        self._lock = threading.Lock()

    def close(self) -> None:
        with self._lock:
            self._state.db.close()

    def get_feed_cache(self, url: str):
        with self._lock:
            getter = getattr(self._state, "get_feed_cache", None)
            return getter(url) if callable(getter) else None

    def get_feed_cache_entry(self, url: str, now: datetime | None = None):
        with self._lock:
            getter = getattr(self._state, "get_feed_cache_entry", None)
            return getter(url, now) if callable(getter) else None

    def set_feed_cache(
        self, url: str, etag: str | None, last_modified: str | None, now: datetime,
        *, body: str = "", content_type: str = "",
    ) -> None:
        with self._lock:
            setter = getattr(self._state, "set_feed_cache", None)
            if callable(setter):
                setter(url, etag, last_modified, now, body=body, content_type=content_type)


def _accepts_http_cache(fn) -> bool:
    try:
        return "http_cache" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def collect(
    settings: Settings,
    now: datetime,
    *,
    dry_run: bool = False,
) -> tuple[list[Candidate | EarningsEvent], int, int]:
    http_cache = None
    if _accepts_http_cache(get_sources):
        http_cache = (
            _ThreadSafeFeedCache(settings.state_path)
            if (not dry_run and hasattr(AlertState, "get_feed_cache") and hasattr(AlertState, "set_feed_cache"))
            else None
        )
        extra = {}
        if "record_state" in inspect.signature(get_sources).parameters:
            extra["record_state"] = not dry_run
        sources = get_sources(settings, http_cache=http_cache, **extra)
    else:
        sources = get_sources(settings)
    candidates = []
    successes = 0
    try:
        with ThreadPoolExecutor(max_workers=settings.fetch_workers) as executor:
            futures = {executor.submit(fetch, now): name for name, fetch in sources}
            for future in as_completed(futures):
                name = futures[future]
                try:
                    items = future.result()
                    candidates.extend(items)
                    successes += 1
                    LOG.debug("%s yielded %d records.", name, len(items))
                except Exception as error:
                    status = getattr(getattr(error, "response", None), "status_code", None)
                    detail = f"HTTP {status}" if isinstance(status, int) else type(error).__name__
                    LOG.warning("Source %s failed (%s).", name, detail)
    finally:
        if http_cache is not None:
            http_cache.close()
    total = len(sources)
    if total > 0 and successes * 2 < total:
        LOG.warning("Source health degraded: only %d/%d sources succeeded.", successes, total)
    return candidates, successes, total


def reminder_alerts(
    events: list[EarningsEvent], now: datetime, *, allowed_entities: frozenset[str] | set[str] | tuple[str, ...] | None = None
) -> list[Alert]:
    schedule = {}
    for event in events:
        if event.starts_at is None or event.starts_at.utcoffset() is None:
            continue
        if allowed_entities is not None and event.entity not in allowed_entities:
            continue
        ticker = "GOOGL" if event.ticker == "GOOG" else event.ticker
        slot = (ticker, event.date)
        prior = schedule.get(slot)
        if (
            prior is None
            or (prior.timing == "call" and event.timing != "call")
            or (event.timing == prior.timing and event.source == "Issuer schedule")
        ):
            schedule[slot] = event

    alerts = []
    for (ticker, day), event in schedule.items():
        starts = event.starts_at.astimezone(timezone.utc)
        for hours, opens, closes in REMINDER_WINDOWS:
            due = starts - opens
            if due <= now < starts - closes:
                when = starts.astimezone(REMINDER_DISPLAY_TZ).strftime("%a %d %b %H:%M IST")
                event_type = "call" if event.timing == "call" else "release"
                period = f" ({event.period})" if event.period else ""
                minutes_left = int((starts - now).total_seconds() // 60)
                lead = f"about {hours}h" if hours > 1 or minutes_left >= 50 else f"{minutes_left} min"
                alerts.append(Alert(
                    title=f"Earnings {event_type}{period} in {lead} · {when}",
                    url=event.url,
                    entity=event.entity,
                    category="EARNINGS REMINDER",
                    urgency="HIGH",
                    source=event.source,
                    keys=(f"reminder:{ticker}:{day.isoformat()}:{hours}h",),
                    published_at=due,
                ))
    return alerts


def _ai_tracker_accounts() -> frozenset[str]:
    return frozenset(
        handle.lstrip("@").casefold()
        for handle in getattr(_config, "AI_TRACKER_ACCOUNTS", _DEFAULT_AI_TRACKER_ACCOUNTS)
    )


def _is_google_news_article_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return (
        parsed.scheme in {"http", "https"}
        and (parsed.hostname or "").lower() == "news.google.com"
        and parsed.path.startswith(("/rss/articles/", "/articles/"))
    )


def _extract_x_status(url: str) -> tuple[str, str] | None:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or (parsed.hostname or "").lower() not in _X_HOSTS:
        return None
    match = _X_STATUS_RE.match(parsed.path)
    if not match:
        return None
    return match.group(1).lower(), match.group(2)


def _decode_google_news_url(url: str, timeout: float = 10.0) -> str:
    decoder = getattr(_sources, "decode_google_news_url", None)
    if decoder is None:
        return url
    try:
        decoded = decoder(url, timeout=timeout)
    except Exception as error:
        LOG.debug("Google News URL decode failed (%s).", type(error).__name__)
        return url
    return decoded if isinstance(decoded, str) and _valid_link(decoded) else url


def _enrich_x_post(url: str, timeout: float = 10.0) -> dict | None:
    enricher = getattr(_sources, "enrich_x_post", None)
    if enricher is None:
        return None
    try:
        data = enricher(url, timeout=timeout)
    except Exception as error:
        LOG.debug("X post enrichment failed (%s).", type(error).__name__)
        return None
    return data if isinstance(data, dict) else None


def _clean_detail_text(text: str) -> str:
    if not isinstance(text, str) or not text:
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _DETAIL_MD_LINE_QUOTE_RE.sub("", cleaned)
    cleaned = INLINE_URL.sub("", cleaned)
    cleaned = _DETAIL_WP_TAIL_RE.sub("", cleaned)
    cleaned = _DETAIL_HN_PREFIX_RE.sub("", cleaned)
    cleaned = _DETAIL_TRAILING_NOISE_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split())
    cleaned = _DETAIL_MD_INLINE_QUOTE_RE.sub(" ", cleaned)
    return " ".join(cleaned.split()).strip(" -–—|")


def _fetch_article_summary(url: str, timeout: float = 4.0) -> str:
    fetcher = getattr(_sources, "fetch_article_summary", None)
    if fetcher is None:
        return ""
    try:
        summary = fetcher(url, timeout=timeout)
    except Exception as error:
        LOG.debug("Article summary fetch failed (%s).", type(error).__name__)
        return ""
    return _clean_detail_text(summary) if isinstance(summary, str) else ""


def _split_detail_sentences(text: str) -> list[str]:
    if not isinstance(text, str) or not text.strip():
        return []
    sentences: list[str] = []
    for raw_para in re.split(r"\r?\n+", text):
        cleaned = _clean_detail_text(raw_para)
        if not cleaned:
            continue
        start = 0
        for match in re.finditer(r'[.!?]["”’\')]*(?=\s|$)', cleaned):
            end = match.end()
            segment = cleaned[start:end]
            depth = 0
            for ch in segment:
                if ch == "(":
                    depth += 1
                elif ch == ")" and depth > 0:
                    depth -= 1
            if depth > 0:
                continue
            if end < len(cleaned):
                last_token = segment.rsplit(None, 1)[-1].lstrip("\"'([“‘").rstrip("\"'”’)]").casefold()
                if last_token in _SENTENCE_ABBREVIATIONS or re.fullmatch(r"[a-z]\.", last_token):
                    continue
            piece = segment.strip()
            if piece:
                sentences.append(piece)
            start = end
            while start < len(cleaned) and cleaned[start].isspace():
                start += 1
        tail = cleaned[start:].strip()
        if tail:
            sentences.append(tail)
    return sentences


def _trim_snippet(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    prefix = text[: limit - 1]
    if not text[limit - 1].isspace():
        prefix = prefix.rpartition(" ")[0] or prefix
    return prefix.rstrip(" ,;:-–—") + "…"


def _detail_word_overlap(reference: str, candidate: str) -> float:
    ref_words = {
        tok for tok in re.findall(r"[a-z0-9]{3,}", _SPEAKER_PREFIX_RE.sub("", reference).casefold())
        if tok not in _STORY_STOPWORDS
    }
    cand_words = {
        tok for tok in re.findall(r"[a-z0-9]{3,}", candidate.casefold())
        if tok not in _STORY_STOPWORDS
    }
    if not cand_words:
        return 1.0
    if not ref_words:
        return 0.0
    return len(ref_words & cand_words) / len(cand_words)


_POINTER_WORDS = frozenset({
    "more", "see", "read", "new", "full", "check", "here", "heres",
    "below", "thread", "update", "output", "outputs", "detail", "details",
    "pic", "pics", "photo", "photos", "image", "images", "video", "videos",
    "link", "links", "attached", "this", "the", "a", "an", "of", "to", "and",
    "for", "with", "on", "in", "is", "are", "at", "some", "these", "those",
    "my", "our", "just", "posted", "post", "posts",
})
_POINTER_MARKERS = frozenset({
    "output", "outputs", "below", "thread", "link", "links", "detail", "details",
    "here", "pic", "pics", "photo", "photos", "attached",
})
_STORY_URL_RE = re.compile(r"https://[^\s<>\"']+")
_ITEM_ONLY_SUMMARY_RE = re.compile(r"^(?:item\s+\d+\.\d+\s*,?\s*)+$", re.I)
_FLASHBACK_OPENER_RE = re.compile(
    r"^(?:early\s+on|earlier|last\s+(?:week|month|year|night)|previously)\b",
    re.I,
)


def _pointer_only_prose(text: str) -> bool:
    """A post that only points at a link, with no statement of what happened."""
    cleaned = INLINE_URL.sub(" ", text or "")
    cleaned = re.sub(r"[^\w\s']", " ", cleaned)
    words = [word.casefold().strip("'") for word in cleaned.split() if word.strip("'")]
    if not words or len(words) > 12:
        return False
    if any(word not in _POINTER_WORDS for word in words):
        return False
    return any(word in _POINTER_MARKERS for word in words)


def _external_story_url(text: str) -> str:
    for raw in _STORY_URL_RE.findall(text or ""):
        url = raw.rstrip(").,;\"'")
        try:
            host = (urlsplit(url).hostname or "").lower().rstrip(".")
        except ValueError:
            continue
        if not host or host.endswith(("x.com", "twitter.com", "t.co", "news.google.com")):
            continue
        return url
    return ""


def _format_x_speaker_title(alert: Alert, candidate: Candidate, *, lead_in_kind: str = "") -> Alert:
    if candidate.kind != "social":
        return alert
    try:
        host = (urlsplit(alert.url).hostname or "").lower()
    except ValueError:
        host = ""
    if host in _TRUTH_HOSTS or candidate.source.startswith("Truth Social"):
        return alert
    handle = candidate.account.lstrip("@").strip()
    if not handle:
        extracted = _extract_x_status(alert.url)
        if extracted:
            handle = extracted[0]
    clean_title = re.sub(r"^@[A-Za-z0-9_]{1,15}:\s*", "", alert.title).strip()
    if not handle:
        return replace(alert, title=clean_title) if clean_title != alert.title else alert
    handle_key = handle.casefold()
    if handle_key in BRAND_SOCIAL_ACCOUNTS:
        announcer = "Google" if alert.entity == "Alphabet / Google" else alert.entity
        if handle_key == "googledeepmind":
            announcer = "Google DeepMind"
        clean_title = re.sub(
            r"^(?:today,?\s+)?we(?:['’]re| are)\s+(?=releasing|launching|rolling out|introducing|shipping)",
            f"{announcer} is ", clean_title, flags=re.I,
        )
        clean_title = re.sub(
            r"^(?:today,?\s+)?we (?:just )?(?=released|launched|introduced|announced|shipped)",
            f"{announcer} ", clean_title, flags=re.I,
        )
        return replace(alert, title=clean_title) if clean_title != alert.title else alert
    if handle_key in _ai_tracker_accounts():
        return replace(alert, title=clean_title) if clean_title != alert.title else alert
    speaker_label = SPEAKER_LABELS.get(handle_key)
    if speaker_label:
        if clean_title.casefold().startswith(speaker_label.casefold()):
            return replace(alert, title=clean_title) if clean_title != alert.title else alert
        formatted = _format_speaker_heading(speaker_label, clean_title, lead_in_kind=lead_in_kind)
        return replace(alert, title=formatted) if formatted != alert.title else alert
    return replace(alert, title=clean_title) if clean_title != alert.title else alert


def _apply_social_alert_details(alert: Alert, candidate: Candidate, enriched: dict | None) -> Alert:
    raw_full = str((enriched or {}).get("text") or "").strip()
    if not raw_full and candidate.summary:
        raw_full = candidate.summary.strip()
    visible = raw_full or alert.title
    if _pointer_only_prose(visible):
        story_url = _external_story_url(f"{raw_full}\n{candidate.title}\n{candidate.summary}")
        article = _fetch_article_summary(story_url, timeout=4.0) if story_url else ""
        sentences = _split_detail_sentences(article)
        if sentences:
            headline = sentences[0]
            detail = _select_best_detail(
                headline, "\n".join(sentences[1:]), max_chars=500, max_sentences=1,
            ) if len(sentences) > 1 else ""
            if detail and _FLASHBACK_OPENER_RE.match(detail):
                detail = ""
            extra_key = f"url:{_digest(_clean_url(story_url))}" if story_url else ""
            keys = tuple(dict.fromkeys((*alert.keys, extra_key))) if extra_key else alert.keys
            updated = replace(alert, title=headline, summary=detail, url=story_url or alert.url, keys=keys)
            return _format_x_speaker_title(updated, candidate)
        return alert
    sentences = _split_detail_sentences(raw_full)
    raw_quote_text = str((enriched or {}).get("quote_text") or "").strip()
    article_preview = _clean_detail_text(str((enriched or {}).get("article_preview") or ""))

    lead_in_kind = "clarify" if (
        _SOCIAL_CLARIFY_LEAD_IN_RE.match(alert.title)
        or (raw_full and _SOCIAL_CLARIFY_LEAD_IN_RE.match(raw_full))
    ) else ""

    base_title = _SPEAKER_PREFIX_RE.sub("", alert.title).strip()
    headline = base_title
    raw_detail = ""

    if alert.category == "AI ACCESS":
        extra_sentences = [
            _rewrite_first_person_detail(s) for s in sentences
            if len(s) >= 20 and _detail_word_overlap(base_title, s) < 0.70
        ]
        raw_detail = "\n".join(extra_sentences[:6])
    elif len(sentences) >= 2:
        lead_sentence = sentences[0]
        rest_sentences = sentences[1:]
        if len(lead_sentence) < 20 and rest_sentences:
            lead_sentence = f"{lead_sentence} {rest_sentences[0]}"
            rest_sentences = rest_sentences[1:]
        base_core = base_title.rstrip("… .").casefold()
        lead_core = lead_sentence.rstrip("… .").casefold()
        if (
            base_core.startswith(lead_core)
            or lead_core.startswith(base_core)
            or _detail_word_overlap(lead_sentence, base_title) >= 0.70
        ):
            headline = lead_sentence
            raw_detail = "\n".join(_rewrite_first_person_detail(s) for s in rest_sentences[:6])
        else:
            extra_sentences = [
                _rewrite_first_person_detail(s) for s in sentences
                if len(s) >= 20 and _detail_word_overlap(base_title, s) < 0.70
            ]
            raw_detail = "\n".join(extra_sentences[:6])

    headline = _plain_english(headline) or base_title

    if not raw_detail and article_preview and _detail_word_overlap(headline, article_preview) < 0.70:
        raw_detail = article_preview

    # Never dump raw "(Re: ...)" dialogue quotes; use factual quote context only when the post itself lacks detail.
    if raw_quote_text and not _select_best_detail(headline, raw_detail, max_chars=240):
        selected_quote = _select_best_detail(headline, raw_quote_text, max_chars=180, max_sentences=1)
        if selected_quote:
            raw_detail = f"{raw_detail}\n{selected_quote}".strip() if raw_detail else selected_quote

    detail = _select_best_detail(headline, raw_detail, max_chars=500, max_sentences=2) if raw_detail else ""
    updated = replace(alert, title=headline or alert.title, summary=detail)
    return _format_x_speaker_title(updated, candidate, lead_in_kind=lead_in_kind)


def _social_pre_decode_priority(candidate: Candidate) -> int:
    text = f"{candidate.title} {candidate.summary}"
    if _SOCIAL_SIGNAL_HINT_RE.search(text):
        return 0
    return 1


def _decode_and_enrich_social_candidate(
    current: Candidate,
    *,
    cutoff: datetime,
    latest: datetime,
    timeout: float,
    trackers: frozenset[str],
    social_accounts: dict[str, str],
) -> tuple[Candidate | None, dict | None]:
    decoded_url = _decode_google_news_url(current.url, timeout=timeout)
    x_status = _extract_x_status(decoded_url)
    if x_status is None:
        return current, None
    handle, post_id = x_status
    canonical_x_url = f"https://x.com/{handle}/status/{post_id}"
    enriched = _enrich_x_post(decoded_url, timeout=timeout)
    if enriched is not None:
        created_at = enriched.get("created_at")
        if isinstance(created_at, datetime) and created_at.utcoffset() is not None:
            if created_at < cutoff or created_at > latest:
                return None, None
        resolved_handle = str(enriched.get("handle") or handle).lstrip("@").strip().lower()
        canonical_url = enriched.get("url")
        if not isinstance(canonical_url, str) or not _valid_link(canonical_url):
            canonical_url = f"https://x.com/{resolved_handle}/status/{post_id}"
        full_text = str(enriched.get("text") or "").strip()
        if resolved_handle in trackers:
            resolved_entity = ""
        elif resolved_handle in social_accounts:
            resolved_entity = social_accounts[resolved_handle]
        else:
            resolved_entity = current.entity
        updated = replace(
            current,
            url=canonical_url,
            account=resolved_handle,
            entity=resolved_entity,
            title=full_text or current.title,
            summary="" if full_text else current.summary,
            published_at=created_at if isinstance(created_at, datetime) and created_at.utcoffset() is not None else current.published_at,
            external_id=f"x:{post_id}",
        )
        return updated, enriched
    if handle in trackers:
        resolved_entity = ""
    elif handle in social_accounts:
        resolved_entity = social_accounts[handle]
    else:
        resolved_entity = current.entity
    updated = replace(
        current,
        url=canonical_x_url,
        account=handle or current.account,
        entity=resolved_entity,
        external_id=f"x:{post_id}",
    )
    return updated, None


def _resolve_and_enrich_social_and_links(
    ordered: list[Candidate],
    settings: Settings,
    *,
    cutoff: datetime,
    latest: datetime,
    allowed_entities: frozenset[str],
) -> list[Alert]:
    timeout = min(float(settings.http_timeout), 8.0)
    trackers = _ai_tracker_accounts()
    social_accounts = {k.lstrip("@").casefold(): v for k, v in SOCIAL_ACCOUNTS.items()}
    social_indices = [
        idx for idx, item in enumerate(ordered)
        if item.kind == "social"
        and item.published_at is not None
        and item.published_at >= cutoff
        and _is_google_news_article_url(item.url)
    ]
    prioritized_social = sorted(
        social_indices,
        key=lambda idx: (_social_pre_decode_priority(ordered[idx]), idx),
    )
    pre_decode_indices = set(prioritized_social[:MAX_SOCIAL_DECODES_PER_RUN])
    matched_decodes_used = 0
    alerts: list[Alert] = []

    for idx, candidate in enumerate(ordered):
        current = candidate
        enriched_meta: dict | None = None
        if idx in pre_decode_indices:
            enriched_candidate, enriched_meta = _decode_and_enrich_social_candidate(
                current,
                cutoff=cutoff,
                latest=latest,
                timeout=timeout,
                trackers=trackers,
                social_accounts=social_accounts,
            )
            if enriched_candidate is None:
                continue
            current = enriched_candidate

        try:
            alert = classify(current, allowed_entities=allowed_entities)
        except Exception as error:
            LOG.warning("A candidate from %s failed filtering (%s).", current.source, type(error).__name__)
            continue
        if alert is None:
            continue

        # Always decode + enrich matched social alerts that still point to news.google.com
        # so matched X posts never leak Google News URLs or lose speaker attribution.
        if (
            current.kind == "social"
            and _is_google_news_article_url(alert.url)
            and matched_decodes_used < MAX_MATCHED_DECODES_PER_RUN
        ):
            matched_decodes_used += 1
            enriched_candidate, enriched_meta = _decode_and_enrich_social_candidate(
                current,
                cutoff=cutoff,
                latest=latest,
                timeout=timeout,
                trackers=trackers,
                social_accounts=social_accounts,
            )
            if enriched_candidate is None:
                continue
            if enriched_candidate is not current:
                current = enriched_candidate
                try:
                    reclassified = classify(current, allowed_entities=allowed_entities)
                except Exception as error:
                    LOG.warning("Enriched candidate from %s failed filtering (%s).", current.source, type(error).__name__)
                    continue
                if reclassified is None:
                    continue
                alert = reclassified

        if current.published_at < cutoff and not _in_researched_backlog(current, alert):
            continue

        if current.kind == "social":
            alert = _apply_social_alert_details(alert, current, enriched_meta)
            if _pointer_only_prose(alert.title) and not (alert.summary or "").strip():
                continue
        else:
            if _is_google_news_article_url(alert.url) and matched_decodes_used < MAX_MATCHED_DECODES_PER_RUN:
                decoded_url = _decode_google_news_url(alert.url, timeout=timeout)
                matched_decodes_used += 1
                if _valid_link(decoded_url) and not _is_google_news_article_url(decoded_url):
                    cleaned_decoded = _clean_url(decoded_url)
                    extra_keys = (f"url:{_digest(cleaned_decoded)}",) if cleaned_decoded else ()
                    alert = replace(
                        alert,
                        url=decoded_url,
                        keys=tuple(dict.fromkeys((*alert.keys, *extra_keys))),
                    )
            summary = _clean_detail_text(alert.summary or current.summary)
            if current.kind == "status" and summary.casefold() in {"major", "critical"}:
                summary = ""
            if summary != alert.summary:
                alert = replace(alert, summary=summary)

        alerts.append(alert)
    return alerts


def _candidate_alerts(candidates: list[Candidate], settings: Settings, now: datetime) -> list[Alert]:
    cutoff = now - timedelta(minutes=settings.news_max_age_minutes)
    catch_up_cutoff = now - timedelta(minutes=max(settings.news_max_age_minutes, MAJOR_NEWS_MAX_AGE_MINUTES))
    latest = now + timedelta(minutes=5)
    allowed_entities = frozenset(settings.enabled_entities)
    eligible = (
        candidate for candidate in candidates
        if candidate.published_at is not None
        and candidate.published_at.utcoffset() is not None
        and catch_up_cutoff <= candidate.published_at <= latest
        and (
            candidate.published_at >= cutoff
            or candidate.kind in {"macro", "filing", "regulator"}
            or (candidate.kind == "news" and (candidate.verified or _publisher_tier(candidate.source) == 0))
        )
    )
    ordered = sorted(eligible, key=lambda item: (
        not item.verified,
        SOURCE_RANK.get(item.kind, 5),
        _publisher_tier(item.source),
        -item.published_at.timestamp(),
        item.source,
        item.url,
    ))
    return _resolve_and_enrich_social_and_links(
        ordered, settings, cutoff=cutoff, latest=latest, allowed_entities=allowed_entities,
    )


def _valid_link(url: str) -> bool:
    try:
        link = urlsplit(url)
        return bool(link.scheme in {"http", "https"} and link.hostname and not link.username)
    except ValueError:
        return False


def _bypasses_daily_budget(alert: Alert) -> bool:
    if alert.category in {"EARNINGS REMINDER", "TEST"}:
        return True
    return alert.urgency.upper() == "CRITICAL" and alert.category in TRUE_URGENT_CATEGORIES


def _alert_priority_key(alert: Alert) -> tuple[int, int, int, bool, bool]:
    urgent = _bypasses_daily_budget(alert)
    urgency_rank = 0 if urgent else 1
    if urgent and alert.category in {"AI POLICY", "FED RATE", "US INFLATION"}:
        entity_rank = 0
    else:
        entity_rank = 2 if alert.entity in COMMENTATOR_MACRO_ENTITIES else 1
    if urgent or alert.category in {"EARNINGS REMINDER", "AI ACCESS", "AI OUTAGE"}:
        category_rank = 0
    elif _is_material_news(alert):
        category_rank = 1
    elif alert.category in {"AI RELEASE", "PRODUCT / CHIP", "MEMORY PRICE", "SEC ACTION"}:
        category_rank = 2
    elif alert.urgency.upper() == "CRITICAL":
        # A real filing or disclosure still beats commentary, but not a concrete launch or deal.
        category_rank = 2
    elif alert.category in {
        "AI LEAK", "AI RESEARCH", "JIM CRAMER", "MICHAEL BURRY", "TRUMP NEWS", "TRUMP POST", "MARKET CALL",
    }:
        category_rank = 4
    else:
        category_rank = 3
    return (
        urgency_rank, entity_rank, category_rank,
        _is_google_news_article_url(alert.url), not alert.covered_releases,
    )


def _entity_run_cap(entity: str) -> int:
    if entity in COMMENTATOR_MACRO_ENTITIES:
        return MAX_ALERTS_PER_COMMENTATOR_RUN
    return MAX_ALERTS_PER_COMPANY_RUN


def _entity_day_cap(entity: str) -> int:
    return _COMMENTATOR_DAY_CAP.get(entity, MAX_ALERTS_PER_COMPANY_DAY)


def _is_material_news(alert: Alert) -> bool:
    return bool(alert.covered_releases) or alert.category in MATERIAL_NEWS_CATEGORIES or (
        alert.category in {"AI RELEASE", "PRODUCT / CHIP"} and any(key.startswith("story:") for key in alert.keys)
    )


def _daily_news_limit(alert: Alert) -> int | None:
    if _bypasses_daily_budget(alert):
        return None
    return MAX_NEWS_PER_DAY


def _same_clock_hour(left: datetime, right: datetime) -> bool:
    earlier = left.astimezone(timezone.utc)
    later = right.astimezone(timezone.utc)
    return (earlier.year, earlier.month, earlier.day, earlier.hour) == (
        later.year, later.month, later.day, later.hour,
    )


def hourly_slot_allowance(already_sent: int, last_sent_at: datetime | None, now: datetime) -> int:
    """How many ordinary alerts this poll may send.

    The live rule is one per clock hour until 12 have gone out in the rolling day.
    A missed hour still allows one on the next poll, not one for every missed hour.
    A second poll in the same hour allows none. Raising MAX_NEWS_PER_POLL is a test batch.
    """
    remaining = MAX_NEWS_PER_DAY - already_sent
    if remaining <= 0:
        return 0
    if MAX_NEWS_PER_POLL > HOURLY_ALERTS_PER_SLOT:
        return min(remaining, MAX_NEWS_PER_POLL)
    if last_sent_at is not None and _same_clock_hour(last_sent_at, now):
        return 0
    return 1


def _in_researched_backlog(candidate: Candidate, alert: Alert) -> bool:
    """Keep a concrete unsent event for a quiet hour, up to 24 hours old.

    The feed window already stops at a day. Commentary, a dividend, and a blog
    post do not stay in that backlog. A tier-1 or official report of a real
    event does, so an hour with no new headline still has something to send.
    """
    if alert.category in _COMMENTARY_CATEGORIES:
        return False
    if candidate.kind in {"macro", "filing", "regulator"}:
        return True
    if alert.category in {"AI POLICY", "SUPPLY CHAIN"}:
        return True
    concrete = alert.category in _CONCRETE_EVENT_CATEGORIES
    if candidate.verified and (concrete or alert.category in _VERIFIED_BACKLOG_CATEGORIES):
        return True
    return concrete and _publisher_tier(candidate.source) == 0


def _hourly_delivery_key(alert: Alert, now: datetime) -> tuple:
    """A headline from this hour comes before an older researched event."""
    published = alert.published_at
    fresh = 1
    if published is not None and published.utcoffset() is not None:
        age = now - published.astimezone(timezone.utc)
        # A feed clock a few minutes ahead still counts as this hour's headline,
        # the same five-minute skew _candidate_alerts accepts.
        if timedelta(minutes=-5) <= age <= timedelta(hours=1):
            fresh = 0
    elif published is None:
        fresh = 0
    return (fresh, *_alert_priority_key(alert))


def _fuse_sibling_summaries(alerts: list[Alert]) -> list[Alert]:
    """Give earlier reports the other coverage's context and exact deduplication keys."""
    if len(alerts) < 2:
        return list(alerts)
    fused = list(alerts)
    orig_summaries = [_clean_detail_text(getattr(alert, "summary", "") or "") for alert in fused]
    key_sets = [frozenset(alert.keys) for alert in fused]
    token_sets = [
        _story_tokens(alert.entity, alert.title) if _uses_story_dedup(alert) else frozenset()
        for alert in fused
    ]
    for idx, winner in enumerate(fused):
        winner_summary = orig_summaries[idx]
        winner_keys = key_sets[idx]
        winner_tokens = token_sets[idx]
        winner_has_detail = bool(winner_summary and _select_best_detail(winner.title, winner_summary))
        aliases = list(winner.keys)
        canonical_url = winner.url

        factual_siblings: list[str] = []
        extra_siblings: list[str] = []
        seen_chunks: list[str] = [winner_summary] if winner_summary else []

        for sib_idx in range(idx + 1, len(fused)):
            sibling = fused[sib_idx]
            if (winner.category == "AI LEAK") != (sibling.category == "AI LEAK"):
                continue
            same_event = not winner_keys.isdisjoint(key_sets[sib_idx])
            same_story = sibling.entity == winner.entity and tokens_similar(winner_tokens, token_sets[sib_idx])
            if not (same_event or same_story):
                continue
            if same_event:
                aliases.extend(sibling.keys)
                if _is_google_news_article_url(canonical_url) and not _is_google_news_article_url(sibling.url):
                    canonical_url = sibling.url
            sib_summary = orig_summaries[sib_idx]
            if len(sib_summary) >= 35:
                sib_has_detail = bool(_select_best_detail(winner.title, sib_summary))
                if (
                    (sib_has_detail or _detail_word_overlap(winner.title, sib_summary) < 0.70)
                    and not any(
                        sib_summary.casefold() in prior.casefold()
                        or prior.casefold() in sib_summary.casefold()
                        or _detail_word_overlap(prior, sib_summary) >= 0.80
                        for prior in seen_chunks
                    )
                ):
                    seen_chunks.append(sib_summary)
                    if sib_has_detail:
                        factual_siblings.append(sib_summary)
                    else:
                        extra_siblings.append(sib_summary)

            # Also fuse non-redundant, concrete sibling headlines (e.g. CNBC explaining an AWS News PR headline).
            sib_title = _clean_detail_text(sibling.title)
            if (
                len(sib_title) >= 35
                and _select_best_detail(winner.title, sib_title)
                and not any(
                    sib_title.casefold() in prior.casefold()
                    or prior.casefold() in sib_title.casefold()
                    or _detail_word_overlap(prior, sib_title) >= 0.80
                    for prior in seen_chunks
                )
            ):
                seen_chunks.append(sib_title)
                factual_siblings.append(sib_title)

        merged_keys = tuple(dict.fromkeys(aliases))
        if not factual_siblings and not extra_siblings:
            if merged_keys != winner.keys or canonical_url != winner.url:
                fused[idx] = replace(winner, keys=merged_keys, url=canonical_url)
            continue

        # Order concrete factual sibling summaries ahead of PR-fluff winner summaries while keeping full context.
        ordered_parts: list[str] = []
        if winner_summary and winner_has_detail:
            ordered_parts.append(winner_summary)
            ordered_parts.extend(factual_siblings)
            ordered_parts.extend(extra_siblings)
        else:
            ordered_parts.extend(factual_siblings)
            if winner_summary:
                ordered_parts.append(winner_summary)
            ordered_parts.extend(extra_siblings)

        combined_parts: list[str] = []
        total_len = 0
        for part in ordered_parts:
            addition = len(part) + (1 if combined_parts else 0)
            if combined_parts and total_len + addition > FUSED_SUMMARY_MAX_CHARS:
                break
            combined_parts.append(part)
            total_len += addition
        merged = "\n".join(combined_parts)
        fused[idx] = replace(winner, summary=merged, keys=merged_keys, url=canonical_url)
    return fused


@dataclass
class DeliveryCounts:
    duplicate: int = 0
    channel_filtered: int = 0
    capped: int = 0
    daily_capped: int = 0
    entity_capped: int = 0
    unresolved_link: int = 0
    unavailable: int = 0
    deferred: int = 0
    importance_filtered: int = 0


def _with_editorial(alert: Alert, *, title: str, summary: str = "", editorial: bool = True) -> Alert:
    """Safely update an Alert with editorial=True whether or not models.Alert defines the field yet."""
    if "editorial" in getattr(alert, "__dataclass_fields__", ()):
        return replace(alert, title=title, summary=summary, editorial=editorial)
    updated = replace(alert, title=title, summary=summary)
    try:
        object.__setattr__(updated, "editorial", editorial)
    except Exception:
        pass
    return updated


def _apply_importance_brief(alert: Alert, brief: str) -> Alert:
    raw = (brief or "").strip()
    if not raw:
        return alert
    parts = [
        _clean_detail_text(line)
        for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    ]
    parts = [part for part in parts if part]
    if not parts:
        return alert
    if len(parts) == 1:
        heading = parts[0]
    else:
        lead = parts[0].rstrip()
        tail = " ".join(parts[1:]).strip()
        last_word = lead.rsplit(None, 1)[-1].casefold() if lead else ""
        if lead.endswith(".") and last_word not in _SENTENCE_ABBREVIATIONS:
            lead = lead[:-1].rstrip()
        heading = f"{lead} — {tail}" if tail else lead
    return _with_editorial(alert, title=heading, summary="", editorial=True)


def _apply_importance_filter(importance, alert: Alert) -> tuple[bool, Alert]:
    if importance is None or alert.category in {"EARNINGS REMINDER", "FED RATE", "US INFLATION", "AI POLICY"}:
        return True, alert
    if hasattr(importance, "evaluate"):
        try:
            keep, brief = importance.evaluate(alert)
        except Exception as error:
            LOG.warning("Importance filter evaluation failed (%s); failing open.", type(error).__name__)
            return True, alert
        if not keep:
            return False, alert
        if isinstance(brief, str) and brief.strip():
            alert = _apply_importance_brief(alert, brief)
        return True, alert
    try:
        keep = bool(importance.allows(alert))
    except Exception as error:
        LOG.warning("Importance filter check failed (%s); failing open.", type(error).__name__)
        return True, alert
    return keep, alert


def _is_social_url(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host in _X_HOSTS or host in _TRUTH_HOSTS


def _fetch_entity_gloss(name: str, *, domain_hint: str = "", timeout: float = 3.0) -> str:
    fetcher = getattr(_sources, "fetch_entity_gloss", None)
    if not callable(fetcher):
        return ""
    try:
        gloss = fetcher(name, domain_hint=domain_hint, timeout=timeout)
    except Exception as error:
        LOG.debug("Entity gloss lookup failed for %s (%s).", name, type(error).__name__)
        return ""
    return _clean_detail_text(gloss) if isinstance(gloss, str) else ""


def _filing_summary_needs_narrative(title: str, summary: str) -> bool:
    text = " ".join((summary or "").split())
    if "major corporate event" in (title or "").casefold():
        return True
    if not text or _ITEM_ONLY_SUMMARY_RE.match(text):
        return True
    if re.search(r"\b(?:acc(?:ession)?\s*no\.?|accno)\b|\bitem\s+\d+\.\d+\s*:", text, re.I):
        return True
    return len(text) < 80


def _enrich_winner_alert(
    alert: Alert,
    *,
    timeout: float,
    fetch_budget: list[int],
    gloss_budget: list[int],
    skip_host_check,
    user_agent: str = "",
) -> Alert:
    """Post-dedup & post-cap deep article fetch (max 8/run) + entity gloss lookup (max 3/run) for surviving winners."""
    if getattr(alert, "editorial", False):
        return alert
    if alert.category in {"EARNINGS REMINDER", "TEST", "FED RATE", "US INFLATION", "AI OUTAGE"}:
        return alert

    current = alert
    summary = getattr(current, "summary", "") or ""
    cleaned_summary = "\n".join(
        part for part in (_clean_detail_text(line) for line in summary.splitlines()) if part
    )

    filing_fetcher = getattr(_sources, "fetch_sec_filing_brief", None)
    if (
        user_agent
        and callable(filing_fetcher)
        and current.category in {"SEC 8-K", "EARNINGS", "GOVERNANCE"}
        and "sec.gov" in (current.url or "")
        and _filing_summary_needs_narrative(current.title, cleaned_summary)
    ):
        try:
            brief = filing_fetcher(current.url, timeout=min(timeout, 8.0), user_agent=user_agent)
        except Exception as error:
            LOG.debug("SEC filing brief failed (%s).", type(error).__name__)
            brief = ""
        if isinstance(brief, str) and brief.strip():
            sentences = _split_detail_sentences(brief)
            plain = plain_event_text(current.entity, brief)
            joined = " ".join(sentences).strip()
            if plain and "major corporate event" in current.title.casefold() and len(plain) <= 320:
                current = replace(current, title=plain, summary="")
            elif (
                joined
                and "major corporate event" in current.title.casefold()
                and len(joined) <= 320
                and "aggregate principal" not in joined.casefold()
            ):
                current = replace(current, title=joined, summary="")
            elif sentences and "major corporate event" in current.title.casefold():
                current = replace(current, title=sentences[0], summary=" ".join(sentences[1:3]))
            else:
                current = replace(current, summary=brief.strip())
            cleaned_summary = current.summary or ""

    # 1. Deep article paragraph fetch on open-web winners whenever summary < 320 chars OR lacks additive facts.
    if (
        fetch_budget[0] < MAX_ARTICLE_SUMMARY_FETCHES_PER_RUN
        and not _is_social_url(current.url)
        and not _is_google_news_article_url(current.url)
        and not (callable(skip_host_check) and skip_host_check(current.url))
    ):
        needs_fetch = (
            len(cleaned_summary) < ARTICLE_SUMMARY_MIN_CHARS
            or not _select_best_detail(current.title, cleaned_summary)
        )
        if needs_fetch:
            fetch_budget[0] += 1
            fetched = _fetch_article_summary(current.url, timeout=min(timeout, 4.0))
            if fetched:
                if not cleaned_summary or cleaned_summary.casefold() in fetched.casefold():
                    merged = fetched
                elif fetched.casefold() in cleaned_summary.casefold():
                    merged = cleaned_summary
                else:
                    merged = f"{cleaned_summary}\n{fetched}"
                if len(merged) > FUSED_SUMMARY_MAX_CHARS:
                    merged = merged[:FUSED_SUMMARY_MAX_CHARS]
                if merged != summary:
                    current = replace(current, summary=merged)
                    cleaned_summary = merged

    # 2. Inline startup / unfamiliar org gloss lookup via Wikipedia REST API when not already explained.
    if gloss_budget[0] < MAX_ENTITY_GLOSS_FETCHES_PER_RUN and callable(getattr(_sources, "fetch_entity_gloss", None)):
        targets = _extract_unfamiliar_targets(current.title, current.entity)
        for target in targets:
            if _target_already_explained(current.title, cleaned_summary, target):
                continue
            gloss_budget[0] += 1
            gloss = _fetch_entity_gloss(target, domain_hint=current.entity, timeout=min(timeout, 3.0))
            if gloss:
                gloss_sentence = _format_gloss_sentence(target, gloss)
                if gloss_sentence:
                    merged = f"{gloss_sentence}\n{cleaned_summary}".strip() if cleaned_summary else gloss_sentence
                    current = replace(current, summary=merged)
                    cleaned_summary = merged
            break

    return current


def _resolve_delivery_link(alert: Alert, timeout: float, budget: list[int]) -> Alert | None:
    if not _is_google_news_article_url(alert.url):
        return alert
    if budget[0] >= MAX_FINAL_LINK_DECODES_PER_RUN:
        return None
    budget[0] += 1
    url = _decode_google_news_url(alert.url, timeout=min(timeout, 3.0))
    if _is_google_news_article_url(url):
        return None
    key = f"url:{_digest(_clean_url(url))}"
    return replace(alert, url=url, keys=tuple(dict.fromkeys((*alert.keys, key))))


def deliver(
    alerts: list[Alert], settings: Settings, notifier: Notifier, now: datetime, dry_run: bool,
    *, counts: DeliveryCounts | None = None, with_llm: bool = False,
) -> tuple[int, int]:
    if counts is None:
        counts = DeliveryCounts()
    prioritized = sorted(alerts, key=lambda alert: _hourly_delivery_key(alert, now))
    timeout = min(float(settings.http_timeout), 8.0)
    skip_host_check = getattr(_sources, "_is_article_summary_skipped_host", None)
    fetch_budget = [0]
    gloss_budget = [0]
    link_budget = [0]

    if dry_run:
        importance = (
            ImportanceFilter(replace(settings, llm_filter_enabled=True))
            if with_llm
            else None
        )
        local_keys = set()
        local_stories: dict[str, list[frozenset[str]]] = {}
        entity_counts: dict[str, int] = {}
        day_counts: dict[str, int] = {}
        news_count = 0
        # A dry run has no production history, so it previews the one alert this hour would send.
        poll_allowance = hourly_slot_allowance(0, None, now)
        for alert in prioritized:
            if not notifier.channels(alert):
                counts.channel_filtered += 1
                continue
            if _local_repeat(alert, local_keys):
                counts.duplicate += 1
                continue
            if entity_counts.get(alert.entity, 0) >= _entity_run_cap(alert.entity):
                counts.capped += 1
                continue
            tokens = _story_tokens(alert.entity, alert.title) if _uses_story_dedup(alert) else frozenset()
            scope = _story_scope(alert)
            if (
                tokens
                and not _unseen_fact(alert, _known_in(local_keys))
                and any(tokens_similar(tokens, prior) for prior in local_stories.get(scope, ()))
            ):
                counts.duplicate += 1
                continue
            limited = _daily_news_limit(alert) is not None
            if limited and alert.category in _COMMENTARY_CATEGORIES:
                counts.importance_filtered += 1
                continue
            if limited and news_count >= poll_allowance:
                counts.capped += 1
                continue
            if limited and day_counts.get(alert.entity, 0) >= _entity_day_cap(alert.entity):
                counts.entity_capped += 1
                continue
            alert = _resolve_delivery_link(alert, timeout, link_budget)
            if alert is None:
                counts.unresolved_link += 1
                continue
            if _local_repeat(alert, local_keys):
                counts.duplicate += 1
                continue
            alert = _enrich_winner_alert(
                alert,
                timeout=timeout,
                fetch_budget=fetch_budget,
                gloss_budget=gloss_budget,
                skip_host_check=skip_host_check,
                user_agent=settings.sec_user_agent,
            )
            keep, alert = _apply_importance_filter(importance, alert)
            if not keep:
                counts.importance_filtered += 1
                continue
            dry_body = _ntfy_body(alert).replace("\n", " — ").strip()
            if _phone_alert_is_pointless(alert, dry_body):
                counts.importance_filtered += 1
                continue
            print(f"{_ntfy_title(alert)} | {dry_body}")
            local_keys.update(alert.keys)
            local_keys.update(alert.covered_releases)
            if len(tokens) >= SIMILAR_MIN_SHARED:
                local_stories.setdefault(scope, []).append(tokens)
            entity_counts[alert.entity] = entity_counts.get(alert.entity, 0) + 1
            if limited:
                day_counts[alert.entity] = day_counts.get(alert.entity, 0) + 1
            news_count += int(limited)
        return 0, 0

    importance = (
        ImportanceFilter(replace(settings, llm_filter_enabled=True) if with_llm else settings)
        if (settings.llm_filter_enabled or with_llm)
        else None
    )
    delivered = errors = 0
    # Keep one provider rejection from triggering more posts to that destination
    # during the same run. The next run may retry clearly rejected attempts.
    unavailable = set()
    entity_counts: dict[str, int] = {}
    news_counts: dict[str, int] = {}
    sent_stories: dict[tuple[str, str], list[frozenset[str]]] = {}
    with AlertState(settings.state_path) as state:
        poll_allowance: dict[str, int] = {}

        def allowance_for(channel: str) -> int:
            if channel not in poll_allowance:
                sent, _quiet_hours = state.news_usage(channel, now)
                last_sent = state.news_last_claimed_at(channel, now)
                poll_allowance[channel] = hourly_slot_allowance(sent, last_sent, now)
            return poll_allowance[channel]

        for alert in prioritized:
            selected = notifier.channels(alert)
            if not selected:
                counts.channel_filtered += 1
                continue
            available = tuple(channel for channel in selected if channel not in unavailable)
            if not available:
                counts.unavailable += 1
                continue
            tokens = _story_tokens(alert.entity, alert.title) if _uses_story_dedup(alert) else frozenset()
            scope = _story_scope(alert)
            channels = tuple(
                channel for channel in available
                if not _stored_repeat(state, channel, alert, now)
                and not (
                    tokens
                    and not _unseen_fact(
                        alert, lambda subset, channel=channel: bool(subset) and state.seen_report(channel, subset, now),
                    )
                    and (
                        any(tokens_similar(tokens, prior) for prior in sent_stories.get((channel, scope), ()))
                        or state.seen_similar(channel, scope, tokens, now)
                    )
                )
            )
            if not channels:
                counts.duplicate += 1
                continue
            if entity_counts.get(alert.entity, 0) >= _entity_run_cap(alert.entity):
                counts.capped += 1
                continue
            if _daily_news_limit(alert) is not None and alert.category in _COMMENTARY_CATEGORIES:
                counts.importance_filtered += 1
                continue
            daily_limit = _daily_news_limit(alert)
            if daily_limit is not None:
                channels = tuple(channel for channel in channels if not state.news_limit_reached(channel, now, daily_limit))
                if not channels:
                    counts.daily_capped += 1
                    continue
                channels = tuple(
                    channel for channel in channels
                    if news_counts.get(channel, 0) < allowance_for(channel)
                )
                if not channels:
                    counts.capped += 1
                    continue
                day_cap = _entity_day_cap(alert.entity)
                channels = tuple(
                    channel for channel in channels
                    if state.news_entity_count(channel, alert.entity, now) < day_cap
                )
                if not channels:
                    counts.entity_capped += 1
                    continue
            linked_alert = _resolve_delivery_link(alert, timeout, link_budget)
            if linked_alert is None:
                counts.unresolved_link += 1
                continue
            if linked_alert is not alert:
                channels = tuple(
                    channel for channel in channels if not _stored_repeat(state, channel, linked_alert, now)
                )
                if not channels:
                    counts.duplicate += 1
                    continue
            alert = _enrich_winner_alert(
                linked_alert,
                timeout=timeout,
                fetch_budget=fetch_budget,
                gloss_budget=gloss_budget,
                skip_host_check=skip_host_check,
                user_agent=settings.sec_user_agent,
            )
            keep, alert = _apply_importance_filter(importance, alert)
            if not keep:
                counts.importance_filtered += 1
                continue
            if _phone_alert_is_pointless(alert, _ntfy_body(alert)):
                counts.importance_filtered += 1
                continue
            alert_accepted = False
            for channel in channels:
                claim = state.claim(
                    channel, alert.keys, now, daily_news_limit=daily_limit,
                    superseded_by=alert.superseded_by, covered_releases=alert.covered_releases,
                    entity=alert.entity,
                    entity_day_limit=None if daily_limit is None else _entity_day_cap(alert.entity),
                )
                if not claim:
                    continue
                if daily_limit is not None:
                    news_counts[channel] = news_counts.get(channel, 0) + 1
                try:
                    notifier.send(channel, alert)
                except DeliveryError as error:
                    if error.uncertain and channel != "telegram":
                        state.complete(claim, uncertain=True)
                    else:
                        state.release(claim)
                        if daily_limit is not None:
                            news_counts[channel] -= 1
                    if not error.per_alert:
                        unavailable.add(channel)
                    if isinstance(error, DeliveryDeferred):
                        counts.deferred += 1
                        LOG.info("%s delivery deferred: %s", channel, error)
                    else:
                        errors += 1
                        LOG.error("%s delivery failed: %s", channel, error)
                else:
                    state.complete(claim)
                    if len(tokens) >= SIMILAR_MIN_SHARED:
                        state.record_story(channel, scope, tokens, now)
                        sent_stories.setdefault((channel, scope), []).append(tokens)
                    delivered += 1
                    alert_accepted = True
                    LOG.info("%s accepted %s for %s.", channel, alert.category, alert.entity)
            if alert_accepted:
                entity_counts[alert.entity] = entity_counts.get(alert.entity, 0) + 1
    return delivered, errors


def _write_poll_summary(
    successes: int, total: int, matched: int, delivered: int, errors: int, counts: DeliveryCounts, *, dry_run: bool,
) -> None:
    destination = os.environ.get("GITHUB_STEP_SUMMARY")
    if not destination:
        return
    summary = (
        "\n### Alert delivery\n\n"
        f"- Mode: {'dry run' if dry_run else 'live'}\n"
        f"- Sources read: {successes}/{total}\n"
        f"- Matched alerts: {matched}\n"
        f"- Duplicate alerts: {counts.duplicate}\n"
        f"- Below destination threshold or channel disabled: {counts.channel_filtered}\n"
        f"- Deferred by per-run caps: {counts.capped}\n"
        f"- Deferred by the {DAILY_PHONE_BUDGET}-alert daily budget: {counts.daily_capped}\n"
        f"- Deferred by the per-name daily cap: {counts.entity_capped}\n"
        f"- Skipped because no direct source link resolved: {counts.unresolved_link}\n"
        f"- Deferred by destination limits: {counts.deferred}\n"
        f"- Skipped after destination failure: {counts.unavailable}\n"
        f"- Filtered by optional relevance judge: {counts.importance_filtered}\n"
        f"- Provider accepted: {delivered}\n"
        f"- Delivery errors: {errors}\n"
    )
    try:
        with open(destination, "a", encoding="utf-8") as output:
            output.write(summary)
    except OSError:
        LOG.warning("Could not write poll summary.")


def _send_editor_alert(alert: Alert, notifier: Notifier) -> str:
    """Send one alert to every enabled destination. Returns sent, uncertain, deferred or failed."""
    outcomes = []
    for channel in notifier.channels(alert):
        try:
            notifier.send(channel, alert)
            outcomes.append("sent")
            # The headline is public news text; logging it lets repeats be audited from run logs.
            LOG.info("%s accepted %s for %s: %s", channel, alert.category, alert.entity, " ".join(alert.title.split())[:200])
        except DeliveryDeferred as error:
            LOG.warning("%s deferred an alert (%s).", channel, error)
            outcomes.append("deferred")
        except DeliveryError as error:
            LOG.warning("%s delivery failed (%s).", channel, error)
            outcomes.append("uncertain" if error.uncertain else "failed")
    if "sent" in outcomes:
        return "sent"
    if "uncertain" in outcomes:
        return "uncertain"
    # A local send limit is not a delivery failure: retry next poll without failing the job.
    return "deferred" if outcomes and all(outcome == "deferred" for outcome in outcomes) else "failed"


def _editor_link(url: str) -> str:
    if _is_google_news_article_url(url):
        decoded = _decode_google_news_url(url, timeout=3.0)
        if _valid_link(decoded):
            return decoded
    return url


ARTICLE_LEADS_PER_RUN = 14
# These publishers refuse automated readers, so a try would only take another story's place.
ARTICLE_CLOSED_SOURCES = frozenset({"reuters", "the globe and mail", "bloomberg", "wsj", "wall street journal", "financial times", "barron's"})
ARTICLE_LEAD_SECONDS = 14.0


def _article_lead(url: str, timeout: float) -> str:
    """The opening of the article behind a link, following a Google News wrapper to the publisher first."""
    link = _editor_link(url)
    if _is_google_news_article_url(link):
        return ""  # the wrapper would not open
    return _sources.fetch_article_context(link, timeout)


# The hosted poll is stopped at five minutes, so everything before sending has to fit well inside that.
RUN_SECONDS = 255.0


def _desk_article(url: str) -> str:
    """More of the article than the first pass reads: enough to explain the story and to find dates in it."""
    link = _editor_link(url)
    return "" if _is_google_news_article_url(link) else _sources.fetch_article_context(link, 6.0, 2600)


def _with_article_detail(pick, timeout: float):
    """A chosen story that is still a bare headline gets the article's own opening, so the alert says more."""
    candidate = pick.candidate
    if pick.why or candidate.kind != "news" or len((candidate.summary or "").strip()) >= 60:
        return pick
    try:
        lead = _article_lead(candidate.url, timeout)
    except Exception as error:
        LOG.debug("Article detail failed (%s).", type(error).__name__)
        return pick
    return replace(pick, candidate=replace(candidate, summary=lead[:1200])) if lead else pick


def _write_editor_summary(lines: list[str]) -> None:
    destination = os.environ.get("GITHUB_STEP_SUMMARY")
    if not destination:
        return
    try:
        with open(destination, "a", encoding="utf-8") as output:
            output.write("\n### News editor\n\n" + "\n".join(f"- {line}" for line in lines) + "\n")
    except OSError:
        LOG.warning("Could not write editor summary.")


def run_editor(
    settings: Settings, records: list, successes: int, total: int, now: datetime, *, dry_run: bool,
    started: float | None = None,
) -> int:
    """Pick the few important tech and finance stories, send them, and remember them."""
    started = monotonic() if started is None else started
    config = _editor.EditorConfig.from_env()
    news = [r for r in records if isinstance(r, Candidate) and _valid_link(r.url)]
    events = [r for r in records if isinstance(r, EarningsEvent)]
    notifier = Notifier(settings)
    errors = 0

    reminders = reminder_alerts(events, now, allowed_entities=frozenset(settings.enabled_entities))
    if reminders:
        _sent, reminder_errors = deliver(reminders, settings, notifier, now, dry_run, counts=DeliveryCounts())
        errors += reminder_errors

    state_path = settings.state_path
    scratch = None
    if dry_run:
        import shutil
        import tempfile
        scratch = tempfile.TemporaryDirectory()
        state_path = Path(scratch.name) / "state.sqlite3"
        if settings.state_path.is_file():
            shutil.copyfile(settings.state_path, state_path)

    channels = settings.notification_channels
    with AlertState(state_path) as old_state, _editor.NewsMemory(state_path) as memory:
        memory.prune(now)
        if "ntfy" in channels and settings.ntfy_url:
            if memory.is_empty():
                seeded = _editor.seed_from_ntfy(memory, settings.ntfy_url, settings.ntfy_token, now)
                if seeded:
                    LOG.info("Editor memory was empty; loaded %d recent alerts from ntfy.", seeded)
            elif not dry_run:
                # Reconcile against live ntfy history (12h) so a stale cache never re-sends a recent alert.
                synced = _editor.seed_from_ntfy(
                    memory, settings.ntfy_url, settings.ntfy_token, now, timeout=6, since="12h",
                )
                if synced:
                    LOG.info("Synced %d recent alerts from ntfy into editor memory.", synced)

        def old_bot_sent(candidate: Candidate) -> bool:
            key = f"url:{_digest(_clean_url(candidate.url))}"
            return any(old_state.seen(channel, (key,), now) for channel in channels)

        if settings.sec_user_agent and hasattr(_sources, "fetch_sec_filing_brief"):
            sec_since = now - timedelta(hours=config.max_window_hours)
            sec_deadline = monotonic() + 12.0
            enriched_news: list[Candidate] = []
            sec_enriched = 0
            for item in news:
                if (
                    sec_enriched < 6
                    and monotonic() < sec_deadline
                    and item.kind == "filing"
                    and item.published_at is not None
                    and item.published_at.utcoffset() is not None
                    and sec_since <= item.published_at <= now + timedelta(minutes=10)
                    and len((item.summary or "").strip()) < 100
                    and not memory.knows(*_editor.candidate_keys(item))
                ):
                    sec_enriched += 1
                    try:
                        brief = _sources.fetch_sec_filing_brief(
                            item.url,
                            timeout=min(float(settings.http_timeout), 6.0),
                            user_agent=settings.sec_user_agent,
                        )
                    except Exception:
                        brief = ""
                    if brief:
                        combined = f"{item.summary} — {brief}" if item.summary else brief
                        item = replace(item, summary=combined[:3000])
                enriched_news.append(item)
            news = enriched_news

        # Enrich the highest-signal thin-summary articles in parallel so the editor has
        # real lead context (how it happened, who is who, mechanism) instead of a bare RSS title.
        if config.token and hasattr(_sources, "fetch_article_context"):
            ctx_since = now - timedelta(hours=config.max_window_hours)
            skip_hosts = getattr(_sources, "_ARTICLE_SKIP_HOSTS", frozenset())
            thin_indices: list[tuple[int, int]] = []
            for idx, item in enumerate(news):
                host = (urlsplit(item.url).hostname or "").lower().rstrip(".")
                if (
                    item.kind == "news"
                    and host
                    and (item.source or "").strip().casefold() not in ARTICLE_CLOSED_SOURCES
                    and (host not in skip_hosts or _is_google_news_article_url(item.url))
                    and not host.endswith((".localhost", ".local", ".internal", ".invalid", ".test"))
                    and item.published_at is not None
                    and item.published_at.utcoffset() is not None
                    and ctx_since <= item.published_at <= now + timedelta(minutes=10)
                    and len((item.summary or "").strip()) < 180
                    and not memory.knows(*_editor.candidate_keys(item))
                    and not _editor.editor_junk_reason(item)
                ):
                    sig = _editor._prompt_signal(item)
                    if sig >= 6:
                        thin_indices.append((sig, idx))
            if thin_indices:
                thin_indices.sort(key=lambda pair: (pair[0], news[pair[1]].published_at), reverse=True)
                target_indices: list[int] = []
                chosen_tokens: list[frozenset[str]] = []
                for _, idx in thin_indices:
                    tokens = _editor.title_tokens(news[idx].title)
                    if any(_editor.similar(tokens, seen) for seen in chosen_tokens):
                        continue  # another outlet's version of a story already being read
                    chosen_tokens.append(tokens)
                    target_indices.append(idx)
                    if len(target_indices) >= ARTICLE_LEADS_PER_RUN:
                        break
                raw_timeout = settings.http_timeout if isinstance(settings.http_timeout, (int, float)) else 4.0
                ctx_timeout = min(float(raw_timeout), 4.0)
                enriched_map: dict[int, str] = {}
                pool = ThreadPoolExecutor(max_workers=min(7, len(target_indices)))
                try:
                    futures = {
                        pool.submit(_article_lead, news[idx].url, ctx_timeout): idx
                        for idx in target_indices
                    }
                    try:
                        for future in as_completed(futures, timeout=ARTICLE_LEAD_SECONDS):
                            idx = futures[future]
                            try:
                                text = future.result()
                            except Exception:
                                text = ""
                            if text:
                                enriched_map[idx] = text
                    except TimeoutError:
                        pass
                finally:
                    pool.shutdown(wait=False, cancel_futures=True)
                if enriched_map:
                    news = [
                        replace(
                            item,
                            summary=(f"{item.summary} — {enriched_map[i]}" if item.summary else enriched_map[i])[:1200],
                        )
                        if i in enriched_map else item
                        for i, item in enumerate(news)
                    ]

        result, items = _editor.review(news, memory, config, now, already_sent=old_bot_sent)
        picks = result.picks
        dropped: list = []
        if config.token and picks:
            picks, dropped, desk_model = _desk.check(
                picks, result.reserves, memory.recent(now, _editor.PROMPT_SENT_HOURS), config, now,
                search=_sources.search_news, read=_desk_article,
                seconds_left=RUN_SECONDS - (monotonic() - started),
                skip=frozenset(_editor._known_failed(memory)),
                fits=result.reserve_fits,
            )
            for story, reason in dropped:
                LOG.info("Desk check dropped %s: %s (%s).", story.entity, story.headline, reason)
            LOG.info("Desk check by %s: %d kept, %d dropped.", desk_model or "built-in rules", len(picks), len(dropped))
            settled = {id(item) for item in result.judged}
            result.judged.extend(
                p.candidate for p in [*(story for story, _reason in dropped), *picks] if id(p.candidate) not in settled)
        if hasattr(_sources, "fetch_article_context"):
            picks = [_with_article_detail(pick, 4.0) for pick in picks]
        if result.fallback:
            LOG.warning("News editor model unavailable (%s); using the strict built-in scorer.", result.note)
        alerts = []
        for pick in picks:
            alert = _editor.to_alert(pick, _editor_link(pick.candidate.url))
            alerts.append((alert, pick.candidate, alert.title))

        if dry_run and result.raw:
            print("Model scores (7+ only):")
            for entry in result.raw:
                if isinstance(entry, dict):
                    item_id = str(entry.get("id", ""))
                    index = int(item_id[1:]) - 1 if item_id[1:].isdigit() else -1
                    original = items[index].title if 0 <= index < len(items) else "?"
                    print(f"  {entry.get('score')} {item_id} {entry.get('headline')}  <=  {original[:100]}")
        delivered = 0
        failed_keys: set[str] = set()
        for alert, candidate, headline in alerts:
            if not notifier.channels(alert):
                continue
            if dry_run:
                print(f"SEND {alert.entity} · {alert.category} | {alert.title}\n    {alert.url}")
                continue
            row = memory.begin_send(headline, candidate, alert.entity, alert.url, now)
            status = _send_editor_alert(alert, notifier)
            memory.finish_send(row, "failed" if status == "deferred" else status)
            if status in {"failed", "deferred"}:
                errors += int(status == "failed")
                failed_keys.update(_editor.candidate_keys(candidate))
            else:
                delivered += 1

        if not dry_run and not result.fallback and not result.waiting:
            memory.mark_screened(
                (key for item in result.judged for key in _editor.candidate_keys(item) if key not in failed_keys),
                now,
            )
            memory.set_meta("last_review_at", now.isoformat())

    if scratch is not None:
        scratch.cleanup()

    scores = ", ".join(f"{p.score}:{p.entity}" for p in picks) or "none"
    LOG.info(
        "Sources %d/%d | headlines %d | new to the editor %d | judged by %s | picked %s | sent %d%s.",
        successes, total, len(news), result.considered, result.judge,
        scores, delivered, " | dry run" if dry_run else "",
    )
    _write_editor_summary([
        f"Mode: {'dry run' if dry_run else 'live'}",
        f"Sources read: {successes}/{total}",
        f"New headlines judged: {result.considered}",
        f"Judged by: {result.judge}",
        *[f"Picked {p.score}/10 — {p.entity}: {p.headline}" for p in picks],
        *[f"Dropped at the desk check — {p.entity}: {p.headline} ({reason})" for p, reason in dropped],
        f"Sent: {delivered}",
        f"Delivery errors: {errors}",
    ])
    return int(bool(errors))


def run_once(
    settings: Settings, *, dry_run: bool = False, now: datetime | None = None, with_llm: bool = False,
) -> int:
    clock = now or utc_now()
    try:
        return _run_once(settings, clock, now, dry_run=dry_run, with_llm=with_llm)
    finally:
        # Remove alerts older than NTFY_DELETE_AFTER_HOURS from the phone after delivery, so deletes never
        # delay or use up the budget of real alerts (never sends in a dry run, never raises).
        Notifier(settings).cleanup_ntfy(dry_run=dry_run, now=clock.timestamp())


def _run_once(
    settings: Settings, clock: datetime, now: datetime | None, *, dry_run: bool, with_llm: bool,
) -> int:
    started = monotonic()
    records, successes, total = collect(settings, clock, dry_run=dry_run)
    counts = DeliveryCounts()
    if not successes:
        LOG.error("No configured source could be read.")
        _write_poll_summary(0, total, 0, 0, 0, counts, dry_run=dry_run)
        return 1
    check_time = now or utc_now()
    if _editor.EditorConfig.from_env().enabled:
        return run_editor(settings, records, successes, total, check_time, dry_run=dry_run, started=started)
    news = [record for record in records if isinstance(record, Candidate) and _valid_link(record.url)]
    events = [record for record in records if isinstance(record, EarningsEvent)]
    allowed_entities = frozenset(settings.enabled_entities)
    alerts = [*reminder_alerts(events, check_time, allowed_entities=allowed_entities),
              *_candidate_alerts(news, settings, check_time)]
    alerts = [alert for alert in alerts if _valid_link(alert.url)]
    if not dry_run and settings.notification_channels == ("telegram",):
        with AlertState(settings.state_path) as state:
            baseline = state.telegram_baseline()
            if baseline is None:
                seed_alerts = list(alerts)
                for candidate in news:
                    if candidate.published_at is None or candidate.published_at.utcoffset() is None:
                        continue
                    try:
                        alert = classify(candidate, allowed_entities=allowed_entities)
                    except Exception as error:
                        LOG.warning("A candidate from %s failed filtering (%s).", candidate.source, type(error).__name__)
                        continue
                    if alert is not None:
                        seed_alerts.append(alert)
                if state.seed_telegram(seed_alerts, clock):
                    LOG.info("First run seeded %d visible matches without sending.", len(seed_alerts))
                    return 0
                baseline = state.telegram_baseline()
            if baseline is None:
                LOG.error("Telegram baseline could not be established.")
                return 1
            alerts = [alert for alert in alerts if alert.published_at and alert.published_at > baseline]
    alerts = _fuse_sibling_summaries(sorted(alerts, key=_alert_priority_key))
    delivered, errors = deliver(
        alerts, settings, Notifier(settings), check_time, dry_run, counts=counts, with_llm=with_llm,
    )
    _write_poll_summary(successes, total, len(alerts), delivered, errors, counts, dry_run=dry_run)
    date_only = sum(event.starts_at is None for event in events)
    LOG.info(
        "Sources %d/%d | news and filings %d | calendar records %d (%d without exact time) | "
        "matched %d | accepted %d | held for a later poll %d | daily budget full %d%s.",
        successes, total, len(news), len(events), date_only, len(alerts), delivered,
        counts.capped, counts.daily_capped,
        " | dry run" if dry_run else "",
    )
    return int(bool(errors))


def test_notifications(settings: Settings) -> int:
    alert = Alert(
        title="Phone Alert Bot is connected. This is a test notification.",
        url="https://www.sec.gov/newsroom",
        entity="Phone Alert Bot",
        category="TEST",
        urgency="CRITICAL",
        source="Local test",
        keys=("test",),
        published_at=utc_now(),
    )
    notifier = Notifier(settings)
    failed = False
    for channel in notifier.channels(alert, test=True):
        try:
            notifier.send(channel, alert)
        except DeliveryError as error:
            LOG.error("%s test failed: %s", channel, error)
            failed = True
        else:
            LOG.info("%s accepted the test. Check the phone for the push and sound.", channel)
    return int(failed)


def _telegram_cleanup(settings: Settings) -> None:
    """Remove Telegram alerts marked Done or older than TELEGRAM_DELETE_AFTER_HOURS. Never raises."""
    try:
        Notifier(settings).cleanup_telegram()
    except Exception as error:
        LOG.warning("Telegram cleanup failed (%s).", type(error).__name__)


def find_chat_ids(settings: Settings) -> int:
    endpoint = f"https://api.telegram.org/bot{settings.telegram_bot_token}/getUpdates"
    try:
        # The Done-button cleanup narrows allowed_updates to taps; ask for messages again here.
        response = requests.get(
            endpoint, params={"limit": 100, "allowed_updates": '["message", "callback_query"]'},
            timeout=settings.http_timeout, allow_redirects=False,
        )
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as error:
        status = getattr(getattr(error, "response", None), "status_code", None)
        if status == 409:
            LOG.error("Telegram getUpdates is unavailable while a webhook or another listener is active.")
        else:
            LOG.error("Telegram getUpdates failed%s.", f" (HTTP {status})" if status else "")
        return 1
    if not isinstance(data, dict) or data.get("ok") is not True:
        LOG.error("Telegram rejected getUpdates.")
        return 1
    updates = data.get("result")
    if not isinstance(updates, list):
        LOG.error("Telegram returned an unexpected getUpdates result.")
        return 1
    private = []
    for update in updates:
        message = update.get("message") if isinstance(update, dict) else None
        chat = message.get("chat") if isinstance(message, dict) else None
        if isinstance(chat, dict) and chat.get("type") == "private" and isinstance(chat.get("id"), int):
            update_id = update.get("update_id")
            if isinstance(update_id, int):
                first_name = str(chat.get("first_name") or "").replace("\n", " ").replace("\r", " ")[:80]
                private.append((update_id, chat["id"], first_name))
    if not private:
        LOG.error("No private chat found. Send your bot a new message now, then run this command again "
                  "(alert cleanup hides chat messages sent before this check).")
        return 1
    _, chat_id, first_name = max(private, key=lambda row: row[0])
    print(f"TELEGRAM_CHAT_ID={chat_id}")
    print(f"FIRST_NAME={first_name}")
    return 0


def check_telegram(settings: Settings) -> int:
    try:
        settings.validate_telegram()
    except ConfigurationError as error:
        LOG.error("%s", error)
        return 2
    endpoint = f"https://api.telegram.org/bot{settings.telegram_bot_token}/getMe"
    try:
        response = requests.get(endpoint, timeout=settings.http_timeout, allow_redirects=False)
        if response.status_code != 200:
            LOG.error("Telegram rejected the token (HTTP %d).", response.status_code)
            return 1
        result = response.json()
        if not isinstance(result, dict) or result.get("ok") is not True or not isinstance(result.get("result"), dict):
            LOG.error("Telegram did not confirm the bot.")
            return 1
    except (requests.RequestException, ValueError):
        LOG.error("Telegram bot validation failed.")
        return 1
    LOG.info("Telegram confirmed the bot and recipient lock. No message sent.")
    return 0


def watch_windows_launcher() -> None:
    launcher = os.environ.get("PHONE_ALERT_LAUNCHER_PID")
    if sys.platform != "win32" or not launcher:
        return

    from ctypes import WinDLL, WinError
    from ctypes.wintypes import BOOL, DWORD, HANDLE
    from threading import Thread

    pid = int(launcher)
    if not 0 < pid <= 0xFFFFFFFF:
        raise ValueError("Invalid Windows launcher process ID.")
    synchronize = 0x00100000
    infinite = 0xFFFFFFFF
    kernel = WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (DWORD, BOOL, DWORD)
    kernel.OpenProcess.restype = HANDLE
    kernel.WaitForSingleObject.argtypes = (HANDLE, DWORD)
    kernel.WaitForSingleObject.restype = DWORD
    kernel.CloseHandle.argtypes = (HANDLE,)
    kernel.CloseHandle.restype = BOOL
    handle = kernel.OpenProcess(synchronize, False, pid)
    if not handle:
        raise WinError()

    def stop_with_launcher() -> None:
        result = kernel.WaitForSingleObject(handle, infinite)
        kernel.CloseHandle(handle)
        os._exit(0 if result == 0 else 1)

    Thread(target=stop_with_launcher, name="windows-launcher-monitor", daemon=True).start()


def main() -> int:
    parser = argparse.ArgumentParser(description="Headless high-signal tech news alerts.")
    modes = parser.add_mutually_exclusive_group(required=True)
    for mode, description in (
        ("once", "Poll every enabled source once and send eligible alerts."),
        ("loop", "Poll continuously at POLL_INTERVAL_SECONDS."),
        ("test", "Send one test notification per configured destination."),
        ("telegram-chat-id", "Print private chat IDs from Telegram bot updates."),
        ("telegram-get-chat-id", "Print the latest private chat ID and first name."),
        ("telegram-check", "Validate the Telegram bot and recipient without sending."),
        ("whatsapp-check", "Verify the Meta sandbox sender without sending a notification."),
    ):
        modes.add_argument(f"--{mode}", action="store_true", help=description)
    parser.add_argument("--dry-run", action="store_true", help="Print rule matches without sending or saving state.")
    parser.add_argument(
        "--with-llm",
        action="store_true",
        help="Run LLM editorial rewriting (combinable with --dry-run to preview LLM headings without sending).",
    )
    parser.add_argument("--verbose", action="store_true", help="Show record counts for each successful source.")
    args = parser.parse_args()
    if args.dry_run and not (args.once or args.loop):
        parser.error("--dry-run requires --once or --loop.")
    if args.with_llm and not (args.once or args.loop):
        parser.error("--with-llm requires --once or --loop.")

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.verbose:
        LOG.setLevel(logging.DEBUG)

    mode = "chat-id" if args.telegram_chat_id or args.telegram_get_chat_id else "test" if args.test else "loop" if args.loop else "once"
    if args.telegram_check:
        mode = "telegram-check"
    if args.whatsapp_check:
        mode = "whatsapp-check"
    try:
        settings = Settings.from_env(mode=mode, dry_run=args.dry_run)
    except ConfigurationError as error:
        LOG.error("%s", error)
        return 2
    if args.telegram_chat_id or args.telegram_get_chat_id:
        return find_chat_ids(settings)
    if args.telegram_check:
        return check_telegram(settings)
    if args.whatsapp_check:
        try:
            Notifier(settings).check_whatsapp_sender()
        except DeliveryError as error:
            LOG.error("%s", error)
            return 1
        LOG.info("Meta confirmed the WhatsApp sandbox sender. No message was sent.")
        return 0
    if args.test:
        return test_notifications(settings)
    if args.loop:
        try:
            watch_windows_launcher()
        except (OSError, ValueError):
            LOG.error("Could not attach polling to the Windows launcher.")
            return 1
    if not settings.sec_user_agent:
        LOG.warning("SEC feeds are disabled. Set SEC_USER_AGENT to enable them.")
    if not settings.bridges and not settings.x_bearer_token:
        LOG.info("Direct X API / RSS bridges are not configured; using built-in public social feeds.")
    try:
        while True:
            started = monotonic()
            if not args.dry_run and "telegram" in settings.notification_channels:
                _telegram_cleanup(settings)
            try:
                result = run_once(settings, dry_run=args.dry_run, with_llm=args.with_llm)
            except (OSError, sqlite3.Error) as error:
                LOG.error("Run failed (%s).", type(error).__name__)
                result = 1
            if not args.loop:
                return result
            wait = settings.poll_seconds - (monotonic() - started)
            if wait <= 0:
                LOG.info("The last poll exceeded the target interval.")
            sleep(max(1, wait))
    except KeyboardInterrupt:
        LOG.info("Stopped.")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
