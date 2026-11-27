#!/usr/bin/env python3
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import os
import re
import sqlite3
import sys
from time import monotonic, sleep
from urllib.parse import urlsplit

import requests

from config import ConfigurationError, MAJOR_NEWS_MAX_AGE_MINUTES, Settings
from filters import ImportanceFilter, classify
from models import Alert, Candidate, EarningsEvent
from notifier import DeliveryDeferred, DeliveryError, Notifier, _ntfy_body, _ntfy_title
from sources import get_sources
from state import AlertState, SIMILAR_MIN_SHARED, tokens_similar


LOG = logging.getLogger("phone-alerts")
REMINDER_WINDOWS = ((24, timedelta(minutes=45)), (1, timedelta(minutes=30)))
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
    "AMD": frozenset({"advanced", "micro", "device"}),
    "Intel": frozenset({"intc"}),
    "Micron": frozenset({"mu"}),
    "SK Hynix": frozenset({"hynix"}),
    "SanDisk": frozenset({"sndk"}),
    "Western Digital": frozenset({"wdc"}),
    "TSMC": frozenset({"tsm", "taiwan", "semiconductor"}),
    "Broadcom": frozenset({"avgo"}),
    "Alibaba": frozenset({"baba"}),
    "Michael Burry": frozenset({"scion"}),
    "Fed Rate": frozenset({"federal", "reserve", "fomc"}),
}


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
    title_text = (title or "").replace("’", "'").replace("‘", "'").casefold()
    tokens = set()
    for raw in _STORY_TOKEN_RE.findall(title_text):
        if raw in excluded:
            continue
        normalized = _normalize_story_token(raw)
        if len(normalized) >= 2 and normalized not in excluded:
            tokens.add(normalized)
    return frozenset(tokens)


def _uses_story_dedup(alert: Alert) -> bool:
    if alert.category in {"AI ACCESS", "AI POLICY", "FED RATE", "US INFLATION"} and any(
        key.startswith("event:") for key in alert.keys
    ):
        # A specific event identity can distinguish changes with nearly identical wording.
        return False
    return alert.category not in {"EARNINGS REMINDER", "TEST"}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def collect(settings: Settings, now: datetime) -> tuple[list[Candidate | EarningsEvent], int, int]:
    sources = get_sources(settings)
    candidates = []
    successes = 0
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
    return candidates, successes, len(sources)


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
        for hours, grace in REMINDER_WINDOWS:
            due = starts - timedelta(hours=hours)
            if due <= now < due + grace:
                when = event.starts_at.isoformat(sep=" ", timespec="minutes")
                event_type = "call" if event.timing == "call" else "release"
                period = f" ({event.period})" if event.period else ""
                alerts.append(Alert(
                    title=f"Earnings {event_type}{period} in about {hours}h · {when}",
                    url=event.url,
                    entity=event.entity,
                    category="EARNINGS REMINDER",
                    urgency="HIGH",
                    source=event.source,
                    keys=(f"reminder:{ticker}:{day.isoformat()}:{hours}h",),
                    published_at=due,
                ))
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
    alerts = []
    for candidate in ordered:
        try:
            alert = classify(candidate, allowed_entities=allowed_entities)
        except Exception as error:
            LOG.warning("A candidate from %s failed filtering (%s).", candidate.source, type(error).__name__)
            continue
        if alert is None:
            continue
        if candidate.published_at < cutoff:
            official_event = (
                candidate.verified and alert.category in {
                    "FED RATE", "US INFLATION", "SEC ACTION", "SEC 8-K", "REGULATORY", "EARNINGS",
                    "AI ACCESS", "AI PRICING", "AI RELEASE", "PRODUCT / CHIP", "DEAL / M&A",
                    "FUNDING", "GOVERNANCE", "MAJOR NEWS",
                }
            )
            if not (official_event or alert.category in {"AI POLICY", "SUPPLY CHAIN"}):
                continue
        alerts.append(alert)
    return alerts


def _valid_link(url: str) -> bool:
    try:
        link = urlsplit(url)
        return bool(link.scheme in {"http", "https"} and link.hostname and not link.username)
    except ValueError:
        return False


def _alert_priority_key(alert: Alert) -> tuple[int, int, int]:
    urgency_rank = 0 if alert.urgency.upper() == "CRITICAL" else 1
    if alert.category in {"AI POLICY", "FED RATE", "US INFLATION"} and urgency_rank == 0:
        entity_rank = 0
    else:
        entity_rank = 2 if alert.entity in COMMENTATOR_MACRO_ENTITIES else 1
    category_rank = 0 if alert.category in {"EARNINGS REMINDER", "AI ACCESS", "AI OUTAGE"} else 1
    return (urgency_rank, entity_rank, category_rank)


def _entity_run_cap(entity: str) -> int:
    if entity in COMMENTATOR_MACRO_ENTITIES:
        return MAX_ALERTS_PER_COMMENTATOR_RUN
    return MAX_ALERTS_PER_COMPANY_RUN


@dataclass
class DeliveryCounts:
    duplicate: int = 0
    channel_filtered: int = 0
    capped: int = 0
    unavailable: int = 0
    deferred: int = 0
    importance_filtered: int = 0


def deliver(
    alerts: list[Alert], settings: Settings, notifier: Notifier, now: datetime, dry_run: bool,
    *, counts: DeliveryCounts | None = None,
) -> tuple[int, int]:
    if counts is None:
        counts = DeliveryCounts()
    prioritized = sorted(alerts, key=_alert_priority_key)
    if dry_run:
        local_keys = set()
        local_stories: dict[str, list[frozenset[str]]] = {}
        entity_counts: dict[str, int] = {}
        for alert in prioritized:
            if not notifier.channels(alert):
                counts.channel_filtered += 1
                continue
            if not local_keys.isdisjoint(alert.keys):
                counts.duplicate += 1
                continue
            if entity_counts.get(alert.entity, 0) >= _entity_run_cap(alert.entity):
                counts.capped += 1
                continue
            tokens = _story_tokens(alert.entity, alert.title) if _uses_story_dedup(alert) else frozenset()
            if tokens and any(tokens_similar(tokens, prior) for prior in local_stories.get(alert.entity, ())):
                counts.duplicate += 1
                continue
            print(f"{_ntfy_title(alert)} | {_ntfy_body(alert)}")
            local_keys.update(alert.keys)
            if len(tokens) >= SIMILAR_MIN_SHARED:
                local_stories.setdefault(alert.entity, []).append(tokens)
            entity_counts[alert.entity] = entity_counts.get(alert.entity, 0) + 1
        return 0, 0

    importance = ImportanceFilter(settings) if settings.llm_filter_enabled else None
    delivered = errors = 0
    # Keep one provider rejection from triggering more posts to that destination
    # during the same run. The next run may retry clearly rejected attempts.
    unavailable = set()
    entity_counts: dict[str, int] = {}
    sent_stories: dict[tuple[str, str], list[frozenset[str]]] = {}
    with AlertState(settings.state_path) as state:
        for alert in prioritized:
            if entity_counts.get(alert.entity, 0) >= _entity_run_cap(alert.entity):
                counts.capped += 1
                continue
            selected = notifier.channels(alert)
            if not selected:
                counts.channel_filtered += 1
                continue
            available = tuple(channel for channel in selected if channel not in unavailable)
            if not available:
                counts.unavailable += 1
                continue
            tokens = _story_tokens(alert.entity, alert.title) if _uses_story_dedup(alert) else frozenset()
            channels = tuple(
                channel for channel in available
                if not state.seen(channel, alert.keys, now)
                and not (
                    tokens and (
                        any(tokens_similar(tokens, prior) for prior in sent_stories.get((channel, alert.entity), ()))
                        or state.seen_similar(channel, alert.entity, tokens, now)
                    )
                )
            )
            if not channels:
                counts.duplicate += 1
                continue
            if (
                importance is not None
                and alert.category not in {"EARNINGS REMINDER", "FED RATE", "US INFLATION", "AI POLICY"}
                and not importance.allows(alert)
            ):
                counts.importance_filtered += 1
                continue
            alert_accepted = False
            for channel in channels:
                claim = state.claim(channel, alert.keys, now)
                if not claim:
                    continue
                try:
                    notifier.send(channel, alert)
                except DeliveryError as error:
                    if error.uncertain and channel != "telegram":
                        state.complete(claim, uncertain=True)
                    else:
                        state.release(claim)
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
                        state.record_story(channel, alert.entity, tokens, now)
                        sent_stories.setdefault((channel, alert.entity), []).append(tokens)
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


def run_once(settings: Settings, *, dry_run: bool = False, now: datetime | None = None) -> int:
    clock = now or utc_now()
    records, successes, total = collect(settings, clock)
    counts = DeliveryCounts()
    if not successes:
        LOG.error("No configured source could be read.")
        _write_poll_summary(0, total, 0, 0, 0, counts, dry_run=dry_run)
        return 1
    check_time = now or utc_now()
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
    delivered, errors = deliver(alerts, settings, Notifier(settings), check_time, dry_run, counts=counts)
    _write_poll_summary(successes, total, len(alerts), delivered, errors, counts, dry_run=dry_run)
    date_only = sum(event.starts_at is None for event in events)
    LOG.info(
        "Sources %d/%d | news and filings %d | calendar records %d (%d without exact time) | matched %d | accepted %d%s.",
        successes, total, len(news), len(events), date_only, len(alerts), delivered,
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


def find_chat_ids(settings: Settings) -> int:
    endpoint = f"https://api.telegram.org/bot{settings.telegram_bot_token}/getUpdates"
    try:
        response = requests.get(endpoint, params={"limit": 100}, timeout=settings.http_timeout, allow_redirects=False)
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
        LOG.error("No private chat found. Open your bot in Telegram, tap Start and send it a message.")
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
    parser.add_argument("--verbose", action="store_true", help="Show record counts for each successful source.")
    args = parser.parse_args()
    if args.dry_run and not (args.once or args.loop):
        parser.error("--dry-run requires --once or --loop.")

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
            try:
                result = run_once(settings, dry_run=args.dry_run)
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
