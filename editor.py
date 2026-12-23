"""News editor for the desktop News Wire.

Each poll hands the editor fresh headlines. The editor

1. drops headlines it has already judged or sent (it remembers real headlines for 14 days),
2. asks a language model (by default the Gemini API free tier, through Google's native endpoint,
   which accepts both older AIza and newer AQ. keys) to score what is left against a concrete
   tech or finance bar, and to say whether a story is the same event as something already sent,
3. sends up to three breaking stories an hour, and if the hour is still empty, one hard story about a
   followed company from a primary source or top wire, and records them. Otherwise the hour stays empty.

Without an API key, or when the model is down, a strict built-in scorer takes over, so an
outage never turns into a flood of weak alerts.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from functools import lru_cache
from hashlib import sha256
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Callable, Iterable
from urllib.parse import urlsplit

import requests

from filters import editor_junk_reason, official_usage_reset
from models import Alert, Candidate
from sources import AUTHOR_BIO_RE


LOG = logging.getLogger("phone-alert-bot.editor")

DEFAULT_API_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
# Stable Gemini aliases; when the provider lists its models, newer Flash models are tried first.
DEFAULT_MODELS = ("gemini-flash-latest", "gemini-flash-lite-latest")
SENT_MEMORY_DAYS = 14
SCREENED_MEMORY_DAYS = 4
PROMPT_SENT_HOURS = 72
MAX_PROMPT_ITEMS = 90
# Of those 90 seats, most stay with the last few hours. The rest are reserved for older
# hard facts so a flood of fresh chatter cannot hide a CPI print or a filing.
PROMPT_RECENT_SLOTS = 60
PROMPT_OLDER_SLOTS = 30
HEADLINE_MAX_CHARS = 140
WHY_MAX_CHARS = 320
# An hour with a score at or above min_score can send several. An hour with none can send
# one story at or above this floor. Dedup and the reject list do not move.
WIRE_FLOOR_SCORE = 7
HOURLY_BREAKING_CAP = 3
# After this many alerts are still available, later hours keep a single slot
# so a busy morning cannot spend the whole day.
QUIET_ROOM_FLOOR = 23
# Past that point an hour gets one ordinary story, and a second only for one that clearly cannot wait: a 9 or 10, or
# an 8 that this many outlets carry.
STRONG_HOURLY_CAP = 2
WIDE_COVERAGE = 4
MAX_PROMPT_SENT = 64
# Total seconds the model calls may take in one run (retries and fallback models included): external-timer
# polls time out at 5 minutes, and fetching sources and delivering alerts need the rest.
MODEL_TIME_BUDGET = 150.0
# Free-tier quota is counted per model, so an older full Flash still answers when the newest is full.
MODEL_LIST_LIMIT = 7
# One slow model must leave time for the others, and the small last-resort model always gets its turn.
MODEL_CALL_TIMEOUT = 35.0
MODEL_LAST_RESORT_SECONDS = 40.0
X_PROMPT_SLOTS = 45
X_PROMPT_PER_ACCOUNT = 5
# The labs he follows most can have several separate stories in a day, so they get a shorter cooldown.
AI_LAB_COOLDOWN_HOURS = 3.0
AI_LABS = frozenset({
    "openai", "anthropic", "google", "xai", "meta", "deepseek", "alibaba", "moonshot ai", "zhipu ai", "mistral ai",
    "thinking machines lab",
})
# A transient timeout or 503 should deprioritize a model for one poll, not half a day.
MODEL_FAILURE_COOLDOWN_HOURS = 1.0
CATEGORIES = (
    "AI", "Chips", "Memory", "Big Tech", "Deal", "Earnings", "Funding",
    "Macro", "Markets", "Regulation", "Security",
    "Model", "Limits", "Benchmark", "Leak", "Outage",
)
STOPWORDS = frozenset("""
a an the and or but of to in on for at by with from as is are was were be been its it this that these those
into over after before about amid ahead says said say new will would could may might than then more most
how why what when who which has have had not no yes up down out off per via vs inc corp co ltd plc llc
report reports reported according sources source update updates live news today week year
""".split())
PUBLISHER_SUFFIX = re.compile(r"\s+[-–—|]\s+[^-–—|]{2,60}$")
WORD = re.compile(r"[a-z0-9$%.]+")


@dataclass(frozen=True)
class Backup:
    """A second model provider. It stays off until its key exists."""

    name: str
    api_url: str
    token: str = field(repr=False)
    models: tuple[str, ...] = ()


# Free models with a context large enough for a full slate (about 20,000 tokens) and a JSON mode.
# Tried on 23 December 2026 with the real prompt: these three answer in 10 to 15 seconds. GLM and Gemma were always busy.
OPENROUTER_BACKUP_MODELS = (
    "nvidia/nemotron-3.5-super-vl:free", "particle-ai/particle-1:free", "nvidia/nemotron-3.5-lightning:free", "z-ai/glm-5.3:free")
CLOUDFLARE_BACKUP_MODELS = ("@cf/openai/gpt-oss-120b",)


def backups_from_env() -> tuple[Backup, ...]:
    def value(name: str) -> str:
        return (os.getenv(name) or "").strip()

    def chosen(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(m.strip() for m in value(name).split(",") if m.strip()) or default

    found = []
    if value("OPENROUTER_API_KEY"):
        # Only ":free" routes are accepted, so a typing mistake can never spend money.
        models = tuple(m for m in chosen("OPENROUTER_MODELS", OPENROUTER_BACKUP_MODELS) if m.endswith(":free"))
        if models:
            found.append(Backup("OpenRouter", "https://openrouter.ai/api/v1/chat/completions", value("OPENROUTER_API_KEY"), models))
    account = value("CLOUDFLARE_ACCOUNT_ID")
    if value("CLOUDFLARE_AI_TOKEN") and re.fullmatch(r"[0-9a-fA-F]{32}", account):
        found.append(Backup(
            "Cloudflare", f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/v1/chat/completions",
            value("CLOUDFLARE_AI_TOKEN"), chosen("CLOUDFLARE_AI_MODELS", CLOUDFLARE_BACKUP_MODELS)))
    return tuple(found)


@dataclass(frozen=True)
class EditorConfig:
    enabled: bool = True
    token: str = field(default="", repr=False)
    api_url: str = DEFAULT_API_URL
    models: tuple[str, ...] = DEFAULT_MODELS
    auto_models: bool = True
    backups: tuple["Backup", ...] = ()  # other free providers, asked when every full Gemini model has failed
    min_score: int = 8
    max_per_run: int = 3
    max_per_day: int = 36
    # When the model is down (or no key is set) the keyword scorer may send at most this many a day,
    # still one per run, and still only stories that clear the built-in bar.
    fallback_max_per_day: int = 3
    window_hours: float = 3.0
    max_window_hours: float = 12.0
    timeout: float = 60.0
    # A second alert about the same company or topic inside this many hours must be a real
    # update of a sent story or score at least entity_repeat_score (cross-outlet rewrites of
    # one event otherwise slip past the wording check).
    entity_cooldown_hours: float = 8.0
    entity_repeat_score: int = 9

    @classmethod
    def from_env(cls) -> "EditorConfig":
        def number(name: str, default, low, high, kind=int):
            raw = os.getenv(name, "").strip()
            try:
                value = kind(raw) if raw else default
            except ValueError:
                return default
            return min(max(value, low), high)

        explicit_models = tuple(m.strip() for m in os.getenv("EDITOR_MODELS", "").split(",") if m.strip())
        legacy_model = os.getenv("LLM_MODEL", "").strip()
        if explicit_models:
            models = explicit_models
            auto_models = False
        elif legacy_model:
            models = tuple(dict.fromkeys((legacy_model, *DEFAULT_MODELS)))
            auto_models = True
        else:
            models = DEFAULT_MODELS
            auto_models = True
        raw_api_url = (os.getenv("LLM_API_URL") or "").strip()
        token = (os.getenv("LLM_API_KEY") or "").strip()
        if not raw_api_url:
            api_url = DEFAULT_API_URL
        else:
            try:
                parsed_url = urlsplit(raw_api_url)
                _ = parsed_url.port
            except ValueError:
                parsed_url = None
            safe_url = bool(
                parsed_url is not None
                and parsed_url.hostname
                and not parsed_url.username
                and not parsed_url.password
                and (
                    parsed_url.scheme == "https"
                    or (parsed_url.scheme == "http" and parsed_url.hostname in {"127.0.0.1", "::1", "localhost"})
                )
            )
            if safe_url:
                api_url = raw_api_url
            else:
                LOG.warning("Ignoring unsafe LLM_API_URL; disabling editor API token.")
                api_url = DEFAULT_API_URL
                token = ""
        return cls(
            enabled=os.getenv("EDITOR_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"},
            token=token,
            api_url=api_url,
            models=models,
            auto_models=auto_models,
            backups=backups_from_env(),
            min_score=number("EDITOR_MIN_SCORE", 8, 5, 10),
            max_per_run=number("EDITOR_MAX_PER_RUN", 3, 1, 10),
            max_per_day=number("EDITOR_MAX_PER_DAY", 36, 1, 50),
            entity_cooldown_hours=number("EDITOR_ENTITY_COOLDOWN_HOURS", 8.0, 0.0, 72.0, float),
            entity_repeat_score=number("EDITOR_ENTITY_REPEAT_SCORE", 9, 8, 10),
            fallback_max_per_day=number("EDITOR_FALLBACK_MAX_PER_DAY", 3, 0, 20),
        )


# ---------------------------------------------------------------------------
# Text helpers


def clean_title(title: str) -> str:
    title = " ".join((title or "").split())
    stripped = PUBLISHER_SUFFIX.sub("", title)
    return stripped if len(stripped) >= 20 else title


_TOKEN_SYNONYMS = {
    "centre": "center", "centres": "center", "centers": "center", "programme": "program",
    "halts": "halt", "halted": "halt", "halting": "halt", "shuts": "halt", "shut": "halt", "shutting": "halt",
    "pauses": "halt", "paused": "halt", "suspends": "halt", "suspended": "halt",
    "experimental": "experiment", "experiments": "experiment",
    "began": "begin", "begins": "begin", "beginning": "begin",
    "acquires": "acquire", "acquired": "acquire", "acquiring": "acquire", "acquisition": "acquire",
    "launches": "launch", "launched": "launch", "unveils": "launch", "unveiled": "launch",
    "releases": "launch", "released": "launch", "debuts": "launch",
    "approves": "approve", "approved": "approve", "approval": "approve",
    "confirms": "confirm", "confirmed": "confirm", "confirmation": "confirm",
    "rejects": "reject", "rejected": "reject", "defeats": "reject", "defeated": "reject",
    "collapses": "collapse", "collapsed": "collapse", "collapsing": "collapse",
    "chips": "chip", "models": "model", "agents": "agent", "goals": "goal",
    "bills": "bill", "acts": "bill", "cuts": "cut", "cutting": "cut",
    "raises": "raise", "raised": "raise", "delays": "delay", "delayed": "delay",
    "sues": "sue", "sued": "sue", "lawsuit": "sue", "bans": "ban", "banned": "ban",
    "fines": "fine", "fined": "fine", "senators": "senate", "billions": "billion",
}


def title_tokens(text: str) -> frozenset[str]:
    words = WORD.findall(clean_title(text).lower().replace("’", "'"))
    tokens = set()
    for raw in words:
        w = raw.strip(".")
        if len(w) < 3 or w in STOPWORDS:
            continue
        tokens.add(_TOKEN_SYNONYMS.get(w, w))
    return frozenset(tokens)


def similar(left: frozenset[str], right: frozenset[str]) -> bool:
    if not left or not right:
        return False
    shared = len(left & right)
    if shared < 3:
        return False
    if shared / len(left | right) >= 0.5:
        return True
    return shared >= 4 and shared / min(len(left), len(right)) >= 0.75


def _non_entity_tokens(tokens: frozenset[str], entity: str) -> frozenset[str]:
    if not entity:
        return tokens
    ent_toks = title_tokens(entity)
    canon = _canonical_entity(entity)
    if canon:
        ent_toks = ent_toks | title_tokens(canon)
    return tokens - ent_toks


_LOOSE_FORMS = {
    "house": "congress", "senate": "congress", "congress": "congress", "votes": "approve", "vote": "approve",
    "passes": "approve", "passed": "approve", "clears": "approve", "restrict": "control", "restricts": "control",
    "restrictions": "control", "controls": "control", "curbs": "control", "stricter": "control", "tighter": "control",
    "exports": "export", "following": "", "u.s": "",
}


def _loose_tokens(tokens: frozenset[str]) -> frozenset[str]:
    return frozenset(filter(None, (_LOOSE_FORMS.get(token, token) for token in tokens)))


@lru_cache(maxsize=4096)
def _followed_name(entity: str) -> str:
    """The RULE_ENTITIES key for this company, or ''."""
    wanted = _canonical_entity(entity)
    return next((name for name in RULE_ENTITIES if _canonical_entity(name) == wanted), "") if wanted else ""


def _different_actors(
    left: frozenset[str], right: frozenset[str], left_entity: str, right_entity: str,
) -> bool:
    """True when each headline names its own followed company and not the other's.

    "OpenAI resets weekly limits" and "Anthropic resets weekly limits" share nearly every word but are two stories.
    """
    l_name, r_name = _followed_name(left_entity), _followed_name(right_entity)
    if not l_name or not r_name or l_name == r_name:
        return False
    l_text, r_text = " ".join(left), " ".join(right)
    l_pattern, r_pattern = RULE_ENTITIES[l_name], RULE_ENTITIES[r_name]
    return bool(
        l_pattern.search(l_text) and r_pattern.search(r_text)
        and not l_pattern.search(r_text) and not r_pattern.search(l_text)
    )


def same_event(
    left: frozenset[str],
    right: frozenset[str],
    left_entity: str = "",
    right_entity: str = "",
) -> bool:
    """True when two headlines describe the same underlying event, even with reworded verbs/phrasing."""
    # The wording is compared first: it settles nearly every pair and costs far less than the company check.
    return _reads_alike(left, right, left_entity, right_entity) and not _different_actors(
        left, right, left_entity, right_entity,
    )


def _reads_alike(left: frozenset[str], right: frozenset[str], left_entity: str, right_entity: str) -> bool:
    if similar(left, right):
        return True
    if not (left and right and left_entity and right_entity):
        return False
    if not _same_entity(left_entity, right_entity):
        # One event filed under two names ("US Senate" and "Nvidia"): ask for more shared wording.
        shared = _loose_tokens(left) & _loose_tokens(right)
        return len(shared) >= 5 and len(shared) / min(len(left), len(right)) >= 0.6
    l_core = _non_entity_tokens(left, left_entity)
    r_core = _non_entity_tokens(right, right_entity)
    if not (l_core and r_core):
        return False
    shared = len(l_core & r_core)
    return shared >= 3 and shared / min(len(l_core), len(r_core)) >= 0.45


NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
YEAR = re.compile(r"(?:19|20)\d\d")
# Words that turn an earlier story into a new event (the deal closed, the regulator ruled, guidance moved).
DECISION = re.compile(
    r"\b(?:(approv)(?:e|es|ed|al)|(clos)(?:es|ed)|(complet)(?:es|ed)|(confirm)(?:s|ed)?|(finali[sz])(?:es|ed)|"
    r"(block)(?:s|ed)|(rul)(?:ed|es\s+(?:against|in\s+favou?r|that))|(rais)(?:es|ed|e)?\s+(?:\S+\s+){0,2}(?:guidance|outlook|forecast)|"
    r"(cut|lower)(?:s|ed)?\s+(?:\S+\s+){0,2}(?:guidance|outlook|forecast))\b",
    re.IGNORECASE,
)


def _numbers(text: str) -> set[str]:
    found = set()
    for raw in NUMBER.findall(text or ""):
        number = raw.replace(",", "")
        if "." in number:
            number = number.rstrip("0").rstrip(".")
        found.add(number.lstrip("0") or "0")
    return found


def _decisions(text: str) -> set[str]:
    return {next(g for g in match.groups() if g).lower()[:5] for match in DECISION.finditer(text or "")}


def new_hard_facts(title: str, story: "SentStory") -> list[str]:
    """Numbers (not years) and decision words in a headline that the sent alert did not have."""
    seen = f"{story.headline} {' '.join(sorted(story.tokens))}"
    title = clean_title(title)
    facts = sorted(n for n in _numbers(title) - _numbers(seen) if not YEAR.fullmatch(n))
    facts += sorted(_decisions(title) - _decisions(seen))
    return facts


def has_hard_facts(title: str) -> bool:
    """True when a headline states a number (not a year) or a decision word."""
    title = clean_title(title)
    return any(not YEAR.fullmatch(n) for n in _numbers(title)) or bool(_decisions(title))


def _hash(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


# Query fields that name the page itself ("item?id=5"); every other one is treated as tracking.
_PAGE_QUERY = re.compile(
    r"(?:^|&)((?:id|p|v|post|story|story_?id|article|article_?id|news_?id|doc_?id|accession_?number)=[^&]+)", re.I,
)
_CHANGELOG_PATH = re.compile(r"release-?notes|changelog|whats-?new", re.I)


def url_key(url: str) -> str:
    raw = (url or "").strip()
    raw, _, fragment = raw.partition("#")
    raw, _, query = raw.partition("?")
    page = re.sub(r"^https?://(www\.)?", "", raw.rstrip("/").lower())
    fields = sorted(_PAGE_QUERY.findall(query))
    if fields:
        page += "?" + "&".join(fields)
    # One changelog page holds every release note, so its anchor is what tells two entries apart.
    if fragment and _CHANGELOG_PATH.search(page):
        page += "#" + fragment.lower()
    return _hash("u:" + page)


def title_key(title: str) -> str:
    tokens = sorted(title_tokens(title))
    if tokens:
        return _hash("t:" + " ".join(tokens))
    cleaned = clean_title(title).casefold()
    return _hash("t:" + cleaned) if cleaned else ""


# ---------------------------------------------------------------------------
# Memory


@dataclass(frozen=True)
class SentStory:
    row_id: int
    sent_at: datetime
    headline: str
    entity: str
    tokens: frozenset[str]


class NewsMemory:
    """Real headlines already sent, and headline keys already judged."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=15)
        self.db.execute("PRAGMA journal_mode=DELETE")
        with self.db:
            self.db.execute(
                """CREATE TABLE IF NOT EXISTS editor_sent (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sent_at INTEGER NOT NULL,
                    headline TEXT NOT NULL,
                    title TEXT NOT NULL,
                    entity TEXT NOT NULL,
                    url TEXT NOT NULL,
                    url_key TEXT NOT NULL,
                    title_key TEXT NOT NULL,
                    tokens TEXT NOT NULL,
                    status TEXT NOT NULL
                )"""
            )
            self.db.execute("CREATE INDEX IF NOT EXISTS editor_sent_time ON editor_sent(sent_at)")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS editor_screened (key TEXT PRIMARY KEY, seen_at INTEGER NOT NULL)"
            )
            self.db.execute("CREATE TABLE IF NOT EXISTS editor_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.db.close()

    def prune(self, now: datetime) -> None:
        stamp = int(now.timestamp())
        with self.db:
            self.db.execute("DELETE FROM editor_sent WHERE sent_at < ?", (stamp - SENT_MEMORY_DAYS * 86400,))
            self.db.execute("DELETE FROM editor_sent WHERE status = 'sending' AND sent_at < ?", (stamp - 3600,))
            self.db.execute("DELETE FROM editor_screened WHERE seen_at < ?", (stamp - SCREENED_MEMORY_DAYS * 86400,))

    def recent(self, now: datetime, hours: float) -> list[SentStory]:
        since = int((now - timedelta(hours=hours)).timestamp())
        rows = self.db.execute(
            "SELECT id, sent_at, headline, entity, tokens FROM editor_sent "
            "WHERE sent_at >= ? AND status IN ('sent', 'uncertain', 'sending') ORDER BY sent_at DESC",
            (since,),
        ).fetchall()
        return [
            SentStory(row_id, datetime.fromtimestamp(at, timezone.utc), headline, entity, frozenset(json.loads(tokens)))
            for row_id, at, headline, entity, tokens in rows
        ]

    def sent_count(self, now: datetime, hours: float = 24) -> int:
        return self.sent_since(now - timedelta(hours=hours))

    def sent_since(self, since: datetime) -> int:
        return self.db.execute(
            "SELECT COUNT(*) FROM editor_sent WHERE sent_at >= ? AND status IN ('sent', 'uncertain', 'sending')",
            (int(since.timestamp()),),
        ).fetchone()[0]

    def knows(self, *keys: str) -> bool:
        keys = tuple(k for k in keys if k)
        if not keys:
            return False
        slots = ",".join("?" for _ in keys)
        if self.db.execute(f"SELECT 1 FROM editor_screened WHERE key IN ({slots})", keys).fetchone():
            return True
        return self.db.execute(
            f"SELECT 1 FROM editor_sent WHERE status != 'failed' AND (url_key IN ({slots}) OR title_key IN ({slots}))",
            keys + keys,
        ).fetchone() is not None

    def was_sent(self, *keys: str) -> bool:
        """True when one of these keys belongs to an alert that went out, not merely to a headline that was judged."""
        keys = tuple(k for k in keys if k)
        slots = ",".join("?" for _ in keys)
        return bool(keys) and self.db.execute(
            f"SELECT 1 FROM editor_sent WHERE status != 'failed' AND (url_key IN ({slots}) OR title_key IN ({slots}))",
            keys + keys,
        ).fetchone() is not None

    def sent_at_url(self, key: str) -> SentStory | None:
        """The newest alert sent (or possibly sent) from this exact link, if any."""
        row = self.db.execute(
            "SELECT id, sent_at, headline, entity, tokens FROM editor_sent "
            "WHERE url_key = ? AND status != 'failed' ORDER BY sent_at DESC LIMIT 1",
            (key,),
        ).fetchone()
        if not row:
            return None
        row_id, at, headline, entity, tokens = row
        return SentStory(row_id, datetime.fromtimestamp(at, timezone.utc), headline, entity, frozenset(json.loads(tokens)))

    def mark_screened(self, keys: Iterable[str], now: datetime) -> None:
        stamp = int(now.timestamp())
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO editor_screened VALUES (?, ?)", ((k, stamp) for k in keys if k)
            )

    def begin_send(self, headline: str, candidate: Candidate, entity: str, url: str, now: datetime) -> int:
        with self.db:
            cursor = self.db.execute(
                "INSERT INTO editor_sent (sent_at, headline, title, entity, url, url_key, title_key, tokens, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'sending')",
                (
                    int(now.timestamp()), headline, candidate.title, entity, url, url_key(url),
                    title_key(candidate.title),
                    json.dumps(sorted(title_tokens(candidate.title) | title_tokens(headline))),
                ),
            )
        return int(cursor.lastrowid)

    def finish_send(self, row_id: int, status: str) -> None:
        with self.db:
            if status == "failed":
                self.db.execute("DELETE FROM editor_sent WHERE id = ?", (row_id,))
            else:
                self.db.execute("UPDATE editor_sent SET status = ? WHERE id = ?", (status, row_id))

    def is_empty(self) -> bool:
        return self.db.execute("SELECT 1 FROM editor_sent LIMIT 1").fetchone() is None

    def seed(self, headline: str, entity: str, url: str, sent_at: datetime) -> None:
        """Remember an alert sent before this memory existed (e.g. read back from ntfy)."""
        headline = " ".join(headline.split())
        if len(headline) < 15:
            return
        with self.db:
            self.db.execute(
                "INSERT INTO editor_sent (sent_at, headline, title, entity, url, url_key, title_key, tokens, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'sent')",
                (
                    int(sent_at.timestamp()), headline[:200], headline, entity, url, url_key(url) if url else "",
                    title_key(headline), json.dumps(sorted(title_tokens(headline))),
                ),
            )

    def get_meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM editor_meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO editor_meta VALUES (?, ?)", (key, value))

    def delete_meta(self, key: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM editor_meta WHERE key = ?", (key,))


def seed_from_ntfy(
    memory: NewsMemory, topic_url: str, token: str, now: datetime, timeout: float = 15, *, since: str = "48h",
) -> int:
    """Read the topic's cached messages (no notification is sent) so memory knows recent alerts."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        response = requests.get(topic_url.rstrip("/") + "/json", params={"poll": "1", "since": since},
                                headers=headers, timeout=timeout)
        if response.status_code != 200:
            return 0
    except requests.RequestException:
        return 0
    seeded = 0
    for line in response.text.splitlines():
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict) or message.get("event") != "message":
            continue
        body = str(message.get("message") or "")
        title = str(message.get("title") or "")
        try:
            title = str(make_header(decode_header(title)))
        except (ValueError, LookupError):
            pass
        if (
            body.startswith("[TEST]")
            or "test" in (message.get("tags") or [])
            or title.rstrip().upper().endswith("· TEST")
            or "this is a test notification" in body.lower()
        ):
            continue
        click_url = str(message.get("click") or "")
        headline_part = re.split(r"(?<=[.!?])\s+(?=[A-Z\"“'\d])", " ".join(body.split()), maxsplit=1)[0]
        if memory.knows(url_key(click_url) if click_url else "", title_key(headline_part), title_key(body)):
            continue
        entity = title.split("·")[0].strip()
        stamp = message.get("time")
        sent_at = datetime.fromtimestamp(stamp, timezone.utc) if isinstance(stamp, (int, float)) else now
        memory.seed(headline_part, entity, click_url, sent_at)
        seeded += 1
    return seeded


# ---------------------------------------------------------------------------
# Picking fresh candidates


def candidate_keys(candidate: Candidate) -> tuple[str, str]:
    if candidate.kind == "status" and candidate.external_id:
        # Status pages reuse names ("Disruption with some GitHub services"), so the incident's own id is what repeats.
        return url_key(candidate.url), _hash("s:" + candidate.external_id)
    return url_key(candidate.url), title_key(candidate.title)


def is_official_reset_notice(candidate: Candidate) -> bool:
    """A verified lab post, or a NextReset usage notice, that announces or confirms a reset."""
    if not official_usage_reset(f"{candidate.title} {candidate.summary or ''}"):
        return False
    source = (candidate.source or "").casefold()
    if "usage notices" in source or "nextreset" in source:
        return True
    return candidate.kind == "social" and bool(candidate.verified)


_LAUNCH_POST = re.compile(
    r"^(?:introducing|announcing|launching|meet)\b|\b(?:is|are) (?:now )?(?:here|available|live|rolling out)\b|"
    r"\bwe(?:['’]re| are) (?:launching|releasing|open[- ]sourcing|rolling out)\b", re.I,
)
LAUNCH_POST_LIKES = 3000
_NOT_A_LAUNCH = re.compile(
    r"\b(?:teams?|tickets?|hackathons?|webinars?|events?|podcasts?|episodes?|merch|livestream|register|registration|"
    r"hiring|recap|soon|tomorrow|not)\b", re.I,
)


def is_official_launch_post(candidate: Candidate) -> bool:
    """A lab's own widely seen launch post about a model: safe to send even when no model is there to judge it."""
    return (
        candidate.role == "official"
        and candidate.likes >= LAUNCH_POST_LIKES
        and bool(_LAUNCH_POST.search(candidate.title))
        and not _NOT_A_LAUNCH.search(candidate.title)
        and bool(RULE_FLAGSHIP.search(candidate.title))
    )


# A reset posted this long after the last alert about one is a new reset, however alike the wording.
RESET_REPEAT_HOURS = 18.0


def _is_later_reset(candidate: Candidate, story: SentStory) -> bool:
    return (
        is_official_reset_notice(candidate)
        and candidate.published_at is not None
        and candidate.published_at - story.sent_at > timedelta(hours=RESET_REPEAT_HOURS)
    )


def _is_new_incident(candidate: Candidate, story: SentStory) -> bool:
    """An outage that began after an alert went out is not the outage that alert was about."""
    return candidate.kind == "status" and candidate.published_at is not None and candidate.published_at > story.sent_at


def _reset_phase(candidate: Candidate) -> str:
    text = f"{candidate.title} {candidate.summary or ''}"
    if re.search(r"\b(?:landed|is done|complete(?:d)?)\b", text, re.I):
        return "landed"
    return "scheduled"


def _source_authority(candidate: Candidate) -> int:
    source = candidate.source or ""
    if is_official_reset_notice(candidate):
        return 4
    if candidate.role in {"official", "bench"}:
        return 3
    if candidate.role in {"staff", "analyst"}:
        return 1
    if candidate.kind == "social" or LOW_TIER.search(source):
        return 0
    if candidate.verified or candidate.kind in {"filing", "macro", "regulator", "status"}:
        return 3
    if TIER1.search(source):
        return 2
    return 1


def _strip_overlapping_lead(title: str, summary: str) -> str:
    clean = " ".join((summary or "").split())
    if not clean:
        return ""
    title_toks = title_tokens(title)
    parts = re.split(r"(?<=[.!?])\s+", clean, maxsplit=1)
    if len(parts) == 2 and similar(title_tokens(parts[0]), title_toks):
        return parts[1].strip()
    if similar(title_tokens(clean[:200]), title_toks):
        return ""
    return clean


def _outlet(item: Candidate) -> str:
    """One name per publisher, so "CNBC" and "CNBC.com" or two feeds of one site count once.

    Posts by individuals count as one outlet together: a rumour several people repeat is not wide coverage.
    """
    if item.role in {"staff", "analyst", "tracker", "copy"}:
        return "x"
    name = re.sub(r"\.(?:com|net|org|co\.uk|in)\b", "", (item.source or "").casefold())
    return re.sub(r"[^a-z0-9]+", "", name.split(" - ")[0]) or "unknown"


def _earlier_coverage(
    clusters: list[tuple[list[Candidate], frozenset[str], str]], passed_over: list[Candidate],
) -> dict[int, list[Candidate]]:
    """For each new story, the articles about it that earlier runs judged and did not send."""
    by_word: dict[str, set[int]] = {}
    for index, (_members, tokens, _entity) in enumerate(clusters):
        for token in tokens:
            by_word.setdefault(token, set()).add(index)
    found: dict[int, list[Candidate]] = {}
    for item in passed_over:
        title = clean_title(item.title)
        tokens = title_tokens(title)
        shared: dict[int, int] = {}
        for token in tokens:
            for index in by_word.get(token, ()):
                shared[index] = shared.get(index, 0) + 1
        close = [index for index, count in shared.items() if count >= 2]
        if not close or editor_junk_reason(item):
            continue
        entity = item.entity or next((n for n, p in RULE_ENTITIES.items() if p.search(title)), "")
        for index in sorted(close, key=lambda i: shared[i], reverse=True):
            if same_event(tokens, clusters[index][1], entity, clusters[index][2]):
                found.setdefault(index, []).append(item)
                break
    return found


def fresh_candidates(
    news: list[Candidate],
    memory: NewsMemory,
    now: datetime,
    window_hours: float,
    *,
    already_sent: Callable[[Candidate], bool] | None = None,
    collapsed: list[Candidate] | None = None,
    rejected: list[Candidate] | None = None,
    possible_updates: dict[Candidate, tuple[int, list[str]]] | None = None,
    recent_hours: float | None = None,
    corroboration: dict[Candidate, list[str]] | None = None,
    fused_summaries: dict[Candidate, str] | None = None,
) -> list[Candidate]:
    """New headlines inside the window, minus ones judged or sent before, one per near-identical title.

    Near-identical titles are clustered so primary/Tier-1 wires win over aggregators and contribute
    corroboration counts + sibling summaries. Dropped siblings are added to ``collapsed`` (only for
    clusters whose representative survives into the returned slate), and obvious non-news is added
    to ``rejected``, so the caller can mark both as judged too.
    """
    since = now - timedelta(hours=window_hours)
    sent = memory.recent(now, PROMPT_SENT_HOURS)
    prompt_sent_ids = {story.row_id for story in sent[:MAX_PROMPT_SENT]}
    clusters: list[tuple[list[Candidate], frozenset[str], str]] = []
    passed_over: list[Candidate] = []  # judged in an earlier run and not sent; they still show how widely a story is carried
    echoes: set[int] = set()  # groups made only of headlines whose exact wording was judged before
    aware_news = [c for c in news if c.published_at is not None and c.published_at.utcoffset() is not None]
    for candidate in sorted(aware_news, key=lambda c: c.published_at, reverse=True):
        if not (since <= candidate.published_at <= now + timedelta(minutes=10)):
            continue
        title = clean_title(candidate.title)
        if len(title) < 20:
            continue
        link_key, wording_key = candidate_keys(candidate)
        echo = False
        if memory.knows(wording_key) and not (
            # Labs announce separate resets in the same words, so a reset post is known by its link alone.
            is_official_reset_notice(candidate) and not memory.knows(link_key)
        ):
            if corroboration is None or candidate.role or memory.was_sent(link_key, wording_key):
                continue
            if memory.knows(link_key):
                passed_over.append(candidate)
                continue
            echo = True  # another outlet running the same headline: worth a second look only once many do
        url_story = None
        if memory.knows(link_key):
            # The same link with new wording: a live-updated article ("Fed meets" -> "Fed cuts rates 25 bp").
            # Let it through only when it now states a hard fact the earlier version lacked.
            url_story = memory.sent_at_url(link_key)
            if url_story is not None:
                if not new_hard_facts(candidate.title, url_story):
                    continue
            elif not has_hard_facts(candidate.title):
                continue
        if already_sent and already_sent(candidate):
            continue
        if editor_junk_reason(candidate) or off_topic(candidate):
            if rejected is not None:
                rejected.append(candidate)
            continue
        tokens = title_tokens(title)
        cand_entity = candidate.entity or next((n for n, p in RULE_ENTITIES.items() if p.search(title)), "")
        overlap = [
            story for story in sent
            if same_event(tokens, story.tokens, cand_entity, story.entity)
            and not _is_later_reset(candidate, story) and not _is_new_incident(candidate, story)
        ]
        if url_story is not None and any(story.row_id == url_story.row_id for story in sent):
            overlap = [url_story] + [story for story in overlap if story.row_id != url_story.row_id]
        if overlap:
            # Same wording (or link) as a sent story. Keep it only when it carries a hard fact that none of
            # those alerts had (a number or a decision such as "closes" or "raises guidance"); the model then
            # decides if it is an update.
            story = overlap[0]
            facts = new_hard_facts(candidate.title, story)
            for other in overlap[1:]:
                other_facts = set(new_hard_facts(candidate.title, other))
                facts = [fact for fact in facts if fact in other_facts]
            if not facts or possible_updates is None:
                continue
            if story.row_id in prompt_sent_ids:
                possible_updates[candidate] = (story.row_id, facts)
        matched_cluster = next(
            (cluster for cluster in clusters if same_event(tokens, cluster[1], cand_entity, cluster[2])),
            None,
        )
        if matched_cluster is not None:
            matched_cluster[0].append(candidate)
            if not echo:
                echoes.discard(id(matched_cluster[0]))
            continue
        clusters.append(([candidate], tokens, cand_entity))
        if echo:
            echoes.add(id(clusters[-1][0]))
        # A caller that does not ask for a ranked slate keeps the historical newest-90 cut.
        if recent_hours is None and len(clusters) >= MAX_PROMPT_ITEMS:
            break

    earlier = _earlier_coverage(clusters, passed_over)

    def _rep_rank(item: Candidate) -> tuple[int, int, int, datetime]:
        t = clean_title(item.title)
        return (
            _source_authority(item),
            int(has_hard_facts(t)),
            min(len(item.summary or ""), 400),
            item.published_at,
        )

    picked: list[Candidate] = []
    cluster_siblings: dict[int, list[Candidate]] = {}
    for index, (members, _, _) in enumerate(clusters):
        # Old articles about a story that already went out must not replace the new development.
        known = [
            item for item in earlier.get(index, [])
            if not any(same_event(title_tokens(clean_title(item.title)), story.tokens, item.entity, story.entity) for story in sent)
        ]
        wide = len({_outlet(m) for m in [*members, *known]}) >= WIDE_COVERAGE
        if id(members) in echoes and not wide:
            continue
        if known and wide:
            # Skipped when one site had it, but now many do: show it again, led by the best outlet.
            members = [*members, *known]
            known = []
        best = max(members, key=_rep_rank)
        siblings = [m for m in members if m is not best]
        picked.append(best)
        cluster_siblings[id(best)] = siblings
        if possible_updates is not None and best not in possible_updates:
            for sib in siblings:
                if sib in possible_updates:
                    possible_updates[best] = possible_updates[sib]
                    break
        if corroboration is not None and (siblings or known):
            distinct_sources = list({
                _outlet(m): m.source.strip() for m in reversed([best, *siblings, *known]) if (m.source or "").strip()
            }.values())[::-1]
            if len(distinct_sources) >= 2:
                corroboration[best] = distinct_sources
        if fused_summaries is not None and siblings:
            best_title = clean_title(best.title)
            base_summary = _strip_overlapping_lead(best_title, best.summary)
            parts = [base_summary] if base_summary else []
            seen_toks = [title_tokens(best_title), *(title_tokens(p) for p in parts)]
            for sib in sorted(siblings, key=lambda m: len(m.summary or ""), reverse=True):
                extra = _strip_overlapping_lead(best_title, sib.summary)
                if not extra:
                    continue
                extra_toks = title_tokens(extra)
                if any(similar(extra_toks, prev) for prev in seen_toks):
                    continue
                parts.append(extra)
                seen_toks.append(extra_toks)
                if sum(len(p) for p in parts) >= 650:
                    break
            if len(parts) > (1 if base_summary else 0):
                fused_summaries[best] = " ".join(parts)[:650]

    selected = picked
    if recent_hours is not None:
        # Posts have their own seats: judged as headlines they would lose every one to the news wires.
        posts = [item for item in picked if item.role]
        selected = [item for item in picked if not item.role]
        if len(selected) > MAX_PROMPT_ITEMS:
            selected = _prompt_slate(selected, now, recent_hours, corroboration)
        selected = selected + _x_slate(posts)
    # A reset post is short and social, so the 90-seat slate can drop it. Keep every one.
    seen = {id(item) for item in selected}
    selected.extend(item for item in picked if is_official_reset_notice(item) and id(item) not in seen)
    if collapsed is not None:
        selected_ids = {id(item) for item in selected}
        for item_id in selected_ids:
            collapsed.extend(cluster_siblings.get(item_id, ()))
    return selected


# ---------------------------------------------------------------------------
# Language model (any OpenAI-compatible chat endpoint)


class ModelUnavailable(RuntimeError):
    pass


SYSTEM_PROMPT = f"""You are the news editor for one reader's desktop News Wire. The reader is a finance student and
investor in India. He used to spend hours a day scrolling X for AI and tech knowledge: new models, usage-limit
resets, what is coming next, benchmark results, bugs and outages, and the chip and market news around them. This
wire replaces that scrolling. Tell him what a well-informed person on tech X would know today, and leave out the noise.

NEW ITEMS mixes news articles with posts read straight from X. A post is tagged with who is speaking:
- official: a company or product account. Treat its own announcements as confirmed.
- staff: a named person at that company. Confirmed for launches, limits, resets and fixes at their own company;
  opinions, jokes and teasers are not news.
- bench: an independent evaluator (Artificial Analysis, Arena, Epoch, METR, ARC Prize). Confirmed for its results.
- tracker: a leak or release watcher. Unconfirmed. Usable only when the post names concrete evidence.
- copy: someone else's copy of a company's or staff member's X posts, read when X itself is down. Usable for plainly
  worded launches, limits, resets and fixes. Prefer any other item about the same event, and never use a surprising claim.
- analyst: a chip, market or developer voice. Usable for reported facts and measurements, not for takes.
Likes show how much attention a post got. High likes on a joke, demo clip or opinion do not make it news.

What he follows, in order:
1. AI models and labs: OpenAI, Anthropic, Google DeepMind/Gemini, xAI, Meta AI, DeepSeek, Alibaba/Qwen, Moonshot/Kimi,
   Zhipu/Z.ai, MiniMax, Mistral, Thinking Machines Lab, Microsoft AI.
   - New models, open weights, and major product or agent launches (Claude Code, Codex, Antigravity, Gemini app...).
   - Usage limits: resets, doubled or cut quotas, new plans, price changes, free access periods, with the end date.
   - Coming next: credible evidence of an unreleased model or feature (a model ID in a shipped build or API, a
     model being tested in an arena under a codename, a dated official teaser).
   - Benchmarks: a new number 1, a record, or how a just-released model ranks, with the score and the margin.
   - Bugs: outages, a confirmed model regression, a broken release, and the fix.
   - Research or safety disclosures with a striking concrete finding.
2. Chips and memory: Nvidia, AMD, Intel, TSMC, Broadcom, Micron, SK Hynix, Samsung, SanDisk, Western Digital, ASML;
   DRAM / NAND / HBM contract, spot price, or market-share moves; export controls on chips.
3. His watchlist: Amazon (AMZN), SanDisk (SNDK), Micron (MU), Marksans Pharma (India). Hard news about these
   (results, guidance, filings, deals, regulator action, big price moves with a stated cause) scores 8+.
4. Big Tech: Microsoft, Alphabet/Google, Amazon, Meta, Apple, Alibaba, Tesla. SpaceX only for its AI business, an IPO
   or a deal, never for rockets or satellites.
5. Macro and politics that move tech or markets: Fed / ECB / RBI / BoJ decisions, US CPI / PCE / jobs prints, India
   CPI / GDP, tariffs, sanctions, export controls, antitrust, AI law, major IPOs, large tech M&A, extreme index moves,
   bank or fund failures, and cyberattacks or outages that hit a major AI service or cloud (not one software firm).

Every alert needs a CONCRETE NEW FACT stated in the item itself: a number (rate, price, revenue, deal value,
benchmark score, market share, % move, limit), a decision (ruling, approval, ban, rate decision), a filing (8-K, 10-Q,
S-1, 13D), a launch or release, an outage or fix, a reset or limit change, or named evidence of an unreleased model.
No concrete new fact means a score of 5 or less.

ACCEPT (examples of 8-10): "OpenAI releases GPT-6", "Claude usage limits doubled until Jan 3", "Codex weekly limits
reset for all plans", "Moonshot releases Kimi K3.2 Flash with open weights", "Claude Opus 5.6 takes number 1 on the
Artificial Analysis index with 65", "Leak: claude-opus-5-6 model ID appears in Claude Code 2.1.354", "Anthropic
confirms a bug degraded Claude Code and resets limits", "Google launches the Antigravity mobile app on iOS and Android",
"Fed cuts rates by 25 bps to 3.75%", "RBI holds repo rate at 5.5%", "Micron forecasts Q2 revenue of $18.7B, above
estimates", "Samsung raises DRAM contract prices 60%", "US adds HBM to China export controls",
"Marksans Pharma gets USFDA approval for ...", "SanDisk falls 15% after cutting guidance".

REJECT (score 1-5), however big the name in it:
- Opinion, columns, explainers, "why X matters", deep dives, interviews, hot takes, predictions, model-versus-model
  impressions ("feels slow", "insane model"), demo clips, prompts and tips, memes, jokes, vague teasers ("soon", "?!"),
  hiring posts, thank-yous, engagement bait, and lists that recap the day.
- Finance previews and rumour: "ahead of", "awaits", "what to expect", "eyes", "to report earnings", "could", "may",
  "in talks", "considering". The only unconfirmed items allowed are AI model or product leaks with named evidence.
- Market chatter: daily wraps, "stocks rise/fall", "biggest movers", "stocks to buy/watch", analyst notes,
  upgrades/downgrades and price targets, valuation pieces, routine fund-holding changes, crypto promotion.
- Listicles, roundups, newsletters, podcasts, videos, live blogs, how-tos, reviews, modding and hobby projects, deals and
  discounts, sponsored content, celebrity, lifestyle, sport, local politics, and business with no tech, chip or macro
  link: consumer goods, car retail, food, fashion, hospitality, small securities-fraud cases, data breaches at
  a government office outside tech.
- US domestic politics and routine agency personnel votes: confirmations, nominee rejections, hearings, partisan fights,
  or leadership vacancies at US agencies (FTC, SEC, CFPB, CFTC, FCC) UNLESS the action directly enacts a concrete rule,
  export control, tariff, antitrust order, or market-moving policy affecting global tech, chips, AI, or markets.
- Medicines, clinical trials and biotech, even when AI helped find them (Marksans Pharma is the only exception).
- Space launches, school and education policy, one user's anecdote about a product, a lab's internal process, and benchmarks few people follow.
- Trivial product tweaks (a menu change, a patch version with small fixes, "now in X more countries"), awards, hires
  below CEO level, small partnerships.
- Stale news: anything that happened more than a day before the current time, or an anniversary or recap. The age shown
  is the page's date, and stock sites re-date old pages: reject results for a quarter that was due weeks ago.

Score each item 1-10:
- 10: industry-defining or market-moving and already happened: a flagship model from a top lab, a Fed / RBI
  decision, a CPI print, a $20B+ tech deal, a sweeping ban or export control, a megacap or watchlist earnings shock.
- 9: an official usage reset or limit change (even when the post is casual or the reset lands later the same day; a
  later post that it landed is an update, not a repeat), a new model or open-weight release from any lab he follows,
  a widespread AI or cloud outage, a new number 1 on a major leaderboard.
- 8: other important concrete news on the topics above: a major product launch, a strong leak with named
  evidence, a notable benchmark result, a $500M+ AI or chip deal or funding round, earnings and guidance, a court ruling
  or regulator action, a memory-price move, a material SEC filing.
- 7: one concrete new fact on these topics that he would be glad to know today. Never lift a weak item to 7 to fill an hour.
- 6 or less: minor, niche, off topic, or thin. Do not return it.

Rules:
- Only score what the item itself says happened. Do not invent facts or numbers.
- "[N sources: ...]" means N outlets carry the event. Wide coverage of a story on his topics is strong evidence that it
  matters: with 4 or more outlets, a real event on topics 1-5 is an 8 or higher. It never rescues an off-topic story.
- Government action in motion is news, not a rumour, when a top wire or named officials report something specific that
  would move chips, AI or markets: a government weighing named export curbs or tariffs as retaliation, a president
  saying whether he will sign a bill that has passed, or banned chips found where they should not be. Score 8.
  Word it as what is reported ("China weighs ...", "Trump declines to say ..."), never as done.
- Several items about one event: pick only one, preferring the primary source (the company's own post or release, SEC
  filing, central bank, regulator), then a top wire (Reuters, Bloomberg, WSJ, FT, CNBC, AP), then others. A model
  launch and an independent benchmark result for that model are two different events.
- ALREADY SENT lists alerts the reader already got. If an item is about the same event, set "sent_id" to
  that id, even when the wording, outlet, or named company differs ("House votes to restrict chip exports" and
  "Congress approves stricter AI chip controls" are the same event). Set "update": true only when the item adds a
  materially new number or decision (the deal closed or was blocked, the ruling came out, actual results were
  released, a leaked model launched, a reset landed). Follow-ups are repeats: reactions, share moves on the same news,
  analyst takes, "what's next", more detail, other outlets' versions and re-reports of a sent event are not updates;
  leave them out.
- An item marked "(possible update of S12; new: ...)" overlaps that sent alert but has those new numbers or
  decision words. If they are a material new fact by the rule above, set "sent_id": "S12" and "update": true;
  if it is only a rewrite, a share move or a re-report of the same fact, leave it out.

Write a self-sufficient, concise two-sentence wire brief (headline + 1-2 short context sentences) so the
reader understands the entire story without clicking the source link. The dashboard shows "headline" as the
bold title and "why" as the compact brief below it:
- "headline": one factual sentence, at most 140 characters, naming the actor and the key number or decision.
  Copy every number exactly as the item states it (rounding is fine, changing is not). Rewrite a post in plain news
  style: no first person, publisher names, clickbait, hashtags or emojis. Start an unconfirmed leak with "Leak:".
- "why": one or two short, complete sentences, at most 260 characters in total, starting with a capital letter:
  1) The details he would otherwise open the link for: what it does, who gets it, price, limits, end date, the score and
     what it beat, or how the event happened. If a lesser-known company, model, benchmark or bill is named, say what
     it is in a few words. For a leak, say who spotted it and what the evidence is.
  2) Only if the item supports it, the concrete effect on users, AI compute, chip/memory supply or markets.
  NEVER restate the headline or write generic textbook filler ("marks a strategic shift", "expands frontier
  capabilities", "central bank rate changes alter borrowing costs", "sets a regulatory precedent", "maintains competitive
  edge"). Do not invent any number, date, or unstated event claim not in the item. Use "" only when the item truly
  has nothing beyond the headline.
- "entity": the main company, lab or topic (e.g. "Nvidia", "Fed", "OpenAI").
- "category": one of {", ".join(CATEGORIES)}. Use "Model" for a model release, "Limits" for resets, quotas, plans and
  prices, "Benchmark" for scores and rankings, "Leak" for unconfirmed evidence, "Outage" for outages and bugs.

Reply with JSON only:
{{"picks": [{{"id": "N3", "score": 9, "entity": "...", "category": "...", "headline": "...", "why": "...",
"sent_id": null, "update": false}}]}}
List only items scoring 7 or more, best first, at most 8. Use {{"picks": []}} when every remaining item is a
repeat, junk, off topic, or has no concrete fact. An empty hour is better than a bad alert."""


def build_user_prompt(
    items: list[Candidate], sent: list[SentStory], now: datetime,
    possible_updates: dict[Candidate, tuple[int, list[str]]] | None = None,
    *,
    corroboration: dict[Candidate, list[str]] | None = None,
    fused_summaries: dict[Candidate, str] | None = None,
) -> str:
    lines = [f"Current time (UTC): {now:%Y-%m-%d %H:%M}", "", "ALREADY SENT (newest first):"]
    if sent:
        for story in sent[:MAX_PROMPT_SENT]:
            age = max(1, int((now - story.sent_at).total_seconds() // 3600))
            lines.append(f"S{story.row_id} ({age}h ago) {story.entity}: {story.headline}")
    else:
        lines.append("(none)")
    lines += ["", "NEW ITEMS:"]
    for index, item in enumerate(items, 1):
        title = clean_title(item.title)[:180]
        summary = (fused_summaries or {}).get(item) or _strip_overlapping_lead(title, item.summary)
        extra = ""
        if summary:
            extra = f" | {summary[:650]}"
        outlets = (corroboration or {}).get(item)
        if outlets and len(outlets) >= 2:
            extra += f" [{len(outlets)} sources: {', '.join(outlets[:3])}]"
        hint = (possible_updates or {}).get(item)
        if hint:
            extra += f" (possible update of S{hint[0]}; new: {', '.join(hint[1])[:60]})"
        age_tag = ""
        if item.published_at is not None:
            age_mins = max(0, int((now - item.published_at).total_seconds() // 60))
            age_tag = f" ({age_mins}m ago)" if age_mins < 90 else f" ({age_mins // 60}h ago)"
        source = item.source[:40]
        if item.role:
            likes = f"{item.likes / 1000:.0f}K" if item.likes >= 10_000 else str(item.likes)
            source = f"{source}, {item.role}" + (f", {likes} likes" if item.likes else "")
        lines.append(f"N{index} [{source}]{age_tag} {title}{extra}")
    return "\n".join(lines)


GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"


def _is_gemini(config: EditorConfig) -> bool:
    return "generativelanguage.googleapis.com" in config.api_url


# Gemini 4 dropped the Flash name: Hydrogen and Helium are the ones with a free allowance (Carbon and Neon have none).
_FREE_GEMINI = re.compile(r"gemini-(\d+(?:\.\d+)?)-(?:flash|hydrogen|helium)(-lite)?(?:-preview)?")


def _listed_models(config: EditorConfig) -> list[str]:
    """Newest Flash-class text models the provider lists, best first (empty when unknown)."""
    try:
        if _is_gemini(config):
            response = requests.get(f"{GEMINI_BASE}/models", params={"pageSize": 1000},
                                    headers={"x-goog-api-key": config.token}, timeout=15)
        else:
            base = config.api_url.rsplit("/chat/completions", 1)[0]
            response = requests.get(base + "/models", headers={"Authorization": f"Bearer {config.token}"}, timeout=15)
        if response.status_code != 200:
            return []
        data = response.json()
        listed = (data.get("models") or data.get("data")) if isinstance(data, dict) else data
        ids = [str(m.get("name") or m.get("id") or "") for m in listed or [] if isinstance(m, dict)]
    except (requests.RequestException, ValueError, AttributeError):
        return []
    ranked = []
    for model_id in ids:
        name = model_id.split("/", 1)[1] if model_id.startswith("models/") else model_id
        match = _FREE_GEMINI.fullmatch(name)
        if match:
            version = tuple(int(part) for part in match.group(1).split("."))
            if version >= (3,):  # 2.5 is still listed but answers 404
                ranked.append((match.group(2) is None, version, name))
    ranked.sort(reverse=True)
    full = [name for is_full, _version, name in ranked if is_full]
    small = [name for is_full, _version, name in ranked if not is_full]
    return full[:MODEL_LIST_LIMIT] + small[:2]


def _quota_names(response: requests.Response) -> str:
    """Which free-tier limit was hit (per minute or per day). Quota names only, never the reply text."""
    try:
        details = response.json()["error"]["details"]
        names = {
            f"{re.sub(r'[^A-Za-z0-9_-]', '', str(violation.get('quotaId')))[:80]} (limit {int(violation.get('quotaValue') or 0)})"
            for detail in details for violation in detail.get("violations") or []
        }
    except (AttributeError, KeyError, TypeError, ValueError):
        names = set()
    return ", ".join(sorted(names)) or "unnamed limit"


def _call_gemini(config: EditorConfig, model: str, system: str, user: str) -> tuple[int, str]:
    """Google's native endpoint, which accepts both AIza and newer AQ. keys in x-goog-api-key."""
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 4096,
            "responseMimeType": "application/json",
            "thinkingConfig": {"thinkingLevel": "low"},
        },
    }

    def post(payload: dict) -> requests.Response:
        return requests.post(f"{GEMINI_BASE}/models/{model}:generateContent",
                             headers={"x-goog-api-key": config.token, "Content-Type": "application/json"},
                             json=payload, timeout=config.timeout)

    response = post(body)
    if response.status_code == 400:
        # Older models reject thinkingLevel; ask once more without it.
        body = {**body, "generationConfig": {k: v for k, v in body["generationConfig"].items() if k != "thinkingConfig"}}
        response = post(body)
    if response.status_code == 429:
        LOG.info("Gemini quota reached for %s: %s.", model, _quota_names(response))
    if response.status_code != 200:
        return response.status_code, ""
    try:
        parts = response.json()["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError, TypeError, ValueError):
        return 200, ""
    return 200, "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict) and not p.get("thought"))


def _post_within(url: str, headers: dict, body: dict, seconds: float) -> tuple[int, bytes]:
    """POST with a limit on the whole answer. OpenRouter sends blank bytes while it waits, which resets a normal timeout."""
    end = time.monotonic() + seconds
    with requests.post(url, headers=headers, json=body, timeout=seconds, stream=True) as response:
        parts = []
        for part in response.iter_content(8192):
            parts.append(part)
            if time.monotonic() > end:
                raise requests.Timeout("the answer took too long")
        return response.status_code, b"".join(parts)


def _call_openai_compatible(config: EditorConfig, model: str, system: str, user: str) -> tuple[int, str]:
    body = {
        "model": model,
        "temperature": 0.1,
        "max_tokens": 4000,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }
    if urlsplit(config.api_url).hostname == "openrouter.ai":
        body["reasoning"] = {"enabled": False}  # its free models otherwise think for over a minute, longer than a run can wait
    status, content = _post_within(
        config.api_url, {"Authorization": f"Bearer {config.token}", "Content-Type": "application/json"}, body, config.timeout)
    if status != 200:
        return status, ""
    try:
        return 200, str(json.loads(content)["choices"][0]["message"]["content"] or "")
    except (KeyError, IndexError, TypeError, ValueError):
        return 200, ""


_SMALL_MODEL = re.compile(r"(?:^|[-/])(?:lite|mini|nano)(?:$|[-/])")


# Time kept for the backup providers and Gemini's small model when the full models are slow to fail.
BACKUP_SHARE = 0.55


def ask_model(
    config: EditorConfig, system: str, user: str, *,
    skip: frozenset[str] = frozenset(), on_failure: Callable[[str], None] | None = None,
    budget: float | None = None,
) -> tuple[str, dict]:
    """Ask the full Gemini models, then any backup provider, and only then Gemini's small model."""
    if not config.backups or not config.token:
        return _ask_provider(config, system, user, skip=skip, on_failure=on_failure, budget=budget)
    total = MODEL_TIME_BUDGET if budget is None else budget
    deadline = time.monotonic() + total
    small_reserve = min(MODEL_LAST_RESORT_SECONDS, total * 0.4)  # slow backups must not starve the model that usually answers
    errors = []
    try:
        return _ask_provider(config, system, user, skip=skip, on_failure=on_failure, budget=total * BACKUP_SHARE, sizes="full")
    except ModelUnavailable as error:
        errors.append(str(error))
    for backup in config.backups:
        left = deadline - time.monotonic() - small_reserve
        if left < 10:
            break
        prefix = f"{backup.name}:"
        other = replace(config, api_url=backup.api_url, token=backup.token, models=backup.models, auto_models=False, backups=())
        try:
            model, reply = _ask_provider(
                other, system, user, skip=frozenset(m.removeprefix(prefix) for m in skip if m.startswith(prefix)),
                on_failure=(lambda m, prefix=prefix: on_failure(prefix + m)) if on_failure else None, budget=left)
            LOG.info("Backup provider %s answered.", backup.name)
            return prefix + model, reply
        except ModelUnavailable as error:
            errors.append(f"{backup.name} {error}")
    try:
        return _ask_provider(
            config, system, user, skip=skip, on_failure=on_failure, budget=max(12.0, deadline - time.monotonic()), sizes="small")
    except ModelUnavailable as error:
        raise ModelUnavailable("; ".join([*errors, str(error)])) from None


def _ask_provider(
    config: EditorConfig, system: str, user: str, *,
    skip: frozenset[str] = frozenset(), on_failure: Callable[[str], None] | None = None,
    budget: float | None = None, sizes: str = "all",
) -> tuple[str, dict]:
    if not config.token:
        raise ModelUnavailable("no LLM_API_KEY")
    deadline = time.monotonic() + (MODEL_TIME_BUDGET if budget is None else budget)
    models = list(config.models)
    if config.auto_models and deadline - time.monotonic() > (25 if sizes != "small" else 10):
        listed = _listed_models(config)
        if listed:
            # "-latest" names share a listed model's daily allowance, so asking them too only costs time.
            models = [m for m in models if not (_is_gemini(config) and m.endswith("-latest"))]
        models = list(dict.fromkeys(listed + models))
    if skip:
        # Try models that failed recently last, so one slow or overloaded model does not cost every run a minute.
        models = [m for m in models if m not in skip] + [m for m in models if m in skip]
    # A small model misjudges far more stories, so it is asked only after every full one has failed.
    models.sort(key=lambda m: bool(_SMALL_MODEL.search(m)))
    if sizes != "all":
        models = [m for m in models if bool(_SMALL_MODEL.search(m)) == (sizes == "small")]
        if not models:
            raise ModelUnavailable(f"no {sizes} model listed")
    call = _call_gemini if _is_gemini(config) else _call_openai_compatible
    last_error = "no model tried"

    def bounded() -> EditorConfig:
        # Half the time left per request, since one call may post twice (the thinkingLevel retry).
        left = deadline - time.monotonic()
        return replace(config, timeout=max(5.0, min(config.timeout, MODEL_CALL_TIMEOUT, left / 2)))

    retried: set[str] = set()
    queue = list(models)
    while queue:
        model = queue.pop(0)
        left = deadline - time.monotonic()
        if left < MODEL_LAST_RESORT_SECONDS and _SMALL_MODEL.search(models[-1]) and not _SMALL_MODEL.search(model):
            continue  # keep the rest of the budget for the model that nearly always answers
        if left < 10:
            last_error = f"{last_error}; out of time"
            LOG.warning("Editor model calls ran out of time; skipping the remaining models.")
            break
        try:
            status, content = call(bounded(), model, system, user)
            # A Gemini 429 is usually the day's quota for that model, so move on to the next one instead of waiting.
            retryable = status == 503 or (status == 429 and not _is_gemini(config))
            # Another full model is a better use of the time than asking an overloaded one twice in a row.
            alternative = _is_gemini(config) and any(not _SMALL_MODEL.search(m) and m not in retried for m in queue)
            if retryable and not alternative and deadline - time.monotonic() > 20:
                time.sleep(5)  # Gemini is often briefly overloaded; one short retry usually succeeds
                status, content = call(bounded(), model, system, user)
        except requests.RequestException as error:
            last_error = f"{model}: {type(error).__name__}"
            LOG.warning("Editor model %s unreachable (%s).", model, type(error).__name__)
            if on_failure:
                on_failure(model)
            continue
        if status != 200:
            last_error = f"{model}: HTTP {status}"
            LOG.warning("Editor model %s returned HTTP %d.", model, status)
            if status == 503 and model not in retried and not _SMALL_MODEL.search(model) and _SMALL_MODEL.search(models[-1]):
                # Overload passes in seconds to a minute: come back to it once, just before settling for the small model.
                retried.add(model)
                queue.insert(next(i for i, name in enumerate(queue) if _SMALL_MODEL.search(name)), model)
            if status in (401, 403):
                break  # the key itself was refused; other models will refuse it too
            if on_failure:
                on_failure(model)
            continue
        try:
            return model, parse_json(content)
        except ValueError as error:
            last_error = f"{model}: bad reply ({type(error).__name__})"
            LOG.warning("Editor model %s gave an unreadable reply.", model)
            if on_failure:
                on_failure(model)
    raise ModelUnavailable(last_error)


def parse_json(content: str) -> dict:
    content = (content or "").strip()
    fenced = re.search(r"\{.*\}", content, re.S)
    try:
        data = json.loads(fenced.group(0) if fenced else content)
    except ValueError:
        data = _salvage_picks(content)
        if data is None:
            raise
    if not isinstance(data, dict):
        raise ValueError("reply is not an object")
    return data


def _salvage_picks(content: str) -> dict | None:
    """The complete pick objects of a reply cut off mid-way (e.g. at the output token limit), else None."""
    match = re.search(r'"picks"\s*:\s*\[', content)
    if not match:
        return None
    decoder = json.JSONDecoder()
    picks, index = [], match.end()
    while True:
        while index < len(content) and content[index] in " \t\r\n,":
            index += 1
        if index >= len(content) or content[index] != "{":
            break
        try:
            entry, index = decoder.raw_decode(content, index)
        except ValueError:
            break
        picks.append(entry)
    if not picks and not content[match.end():].lstrip().startswith("]"):
        return None
    return {"picks": picks}


# ---------------------------------------------------------------------------
# Choosing what to send


@dataclass(frozen=True)
class Pick:
    candidate: Candidate
    score: int
    entity: str
    category: str
    headline: str
    why: str
    update: bool
    source_summary: str = ""
    checked: bool = False  # the desk check wrote this and tied its numbers to the article
    outlets: int = 0  # how many outlets carry the story


def _short(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split()).strip(" -–—|")
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(",;:")
    return cut + "…"


_ABBREVIATION_END = re.compile(r"(?:^|[\s(])(?:[A-Z]\.)+$|\b(?:Inc|Corp|Ltd|Co|Mr|Mrs|Ms|Dr|Sen|Rep|Gov|St|No|vs|approx)\.$")


def _whole_sentences(text: str, limit: int) -> str:
    """At most ``limit`` characters, ending on a finished sentence whenever there is one to end on."""
    text = " ".join(str(text or "").split()).strip(" -–—|")
    # Feeds sometimes glue sentences together ("possible.With the ...").
    text = re.sub(r"(?<=[a-z]{2}[.!?])(?=[A-Z][a-z])", " ", text)
    if len(text) <= limit and not text.endswith(("…", "...")):
        return text
    window = text[:limit]
    for match in reversed(list(re.finditer(r"[.!?][\"”’')\]]*(?=\s|$)", window))):
        if text[match.start():match.start() + 3] == "..." or window[:match.end()].endswith("..."):
            continue
        done = window[:match.end()]
        if len(done) >= 40 and not _ABBREVIATION_END.search(done):
            return done
    return _short(text, limit)


def _sent_ref(value) -> str:
    """Normalise the model's sent_id ("S12", "s12", "12", 12) to "S12"; "" for none."""
    if value is None or isinstance(value, bool):
        return ""
    text = str(value).strip().upper()
    if text in {"", "NULL", "NONE", "N/A", "NA", "0", "FALSE"}:
        return ""
    return f"S{text}" if text.isdigit() else text


def _entity_recently_alerted(entity: str, sent: list[SentStory], picks: list, cutoff: datetime | None) -> bool:
    if any(_same_entity(entity, pick.entity) for pick in picks):
        return True
    if cutoff is None:
        return False
    return any(story.sent_at >= cutoff and _same_entity(entity, story.entity) for story in sent)


def _lab_cutoff(
    entity: str, tokens: frozenset[str], sent: list[SentStory], cutoff: datetime | None, now: datetime,
) -> datetime | None:
    """A followed lab gets the short cooldown, unless a recent alert about it shares this story's wording."""
    if cutoff is None or _canonical_entity(entity) not in AI_LABS:
        return cutoff
    core = _non_entity_tokens(tokens, entity)
    if any(
        story.sent_at >= cutoff and _same_entity(entity, story.entity)
        and len(core & _non_entity_tokens(story.tokens, story.entity)) >= 2
        for story in sent
    ):
        return cutoff
    return max(cutoff, now - timedelta(hours=AI_LAB_COOLDOWN_HOURS))


def choose(
    reply: dict,
    items: list[Candidate],
    sent: list[SentStory],
    config: EditorConfig,
    room_today: int,
    now: datetime | None = None,
    *,
    sent_this_hour: int = 0,
    floor_score: int = WIRE_FLOOR_SCORE,
    eligible_out: list | None = None,
    fused_summaries: dict[Candidate, str] | None = None,
    corroboration: dict[Candidate, list[str]] | None = None,
) -> list[Pick]:
    by_id = {f"N{index}": item for index, item in enumerate(items, 1)}
    sent_ids = {f"S{story.row_id}" for story in sent}
    now = now or datetime.now(timezone.utc)
    cutoff = None if config.entity_cooldown_hours <= 0 else now - timedelta(hours=config.entity_cooldown_hours)
    picks: list[Pick] = []
    raw = reply.get("picks") if isinstance(reply, dict) else None
    scored_entries: list[tuple[int, int, dict]] = []
    for idx, entry in enumerate(raw if isinstance(raw, list) else []):
        if not isinstance(entry, dict):
            continue
        try:
            sc = int(float(entry.get("score", 0)))
        except (TypeError, ValueError, OverflowError):
            continue
        scored_entries.append((sc, -idx, entry))
    scored_entries.sort(reverse=True)
    for score, _neg_idx, entry in scored_entries:
        candidate = by_id.get(str(entry.get("id", "")).strip().upper())
        if candidate is None or score < min(config.min_score, floor_score):
            continue
        sent_id = _sent_ref(entry.get("sent_id"))
        flag = entry.get("update")
        if isinstance(flag, str):
            flag = flag.strip().lower() in {"true", "yes", "1"}
        update = bool(flag) and sent_id in sent_ids
        if sent_id and not update:
            # The model tied this item to an alert already sent (even with an id we cannot
            # resolve, such as "12" or "S99"), and it adds nothing new: it is a repeat.
            continue
        headline = _short(entry.get("headline") or clean_title(candidate.title), HEADLINE_MAX_CHARS)
        if len(headline) < 15:
            headline = _short(clean_title(candidate.title), HEADLINE_MAX_CHARS)
        category = str(entry.get("category") or "").strip()
        category = next((c for c in CATEGORIES if c.lower() == category.lower()), "News")
        if category == "Leak" and candidate.role != "official" and not re.match(r"leak\b", headline, re.I):
            headline = _short("Leak: " + headline, HEADLINE_MAX_CHARS)
        entity = _short(entry.get("entity") or candidate.entity or category, 40)
        if not update and off_topic(candidate, headline):
            continue  # the model sometimes lifts a rocket, a drug or a car dealer to a 7 to fill an hour
        named = bool(str(entry.get("entity") or candidate.entity or "").strip())
        tokens = title_tokens(headline) | title_tokens(candidate.title)
        if not update and any(
            same_event(tokens, story.tokens, entity, story.entity) and not _is_new_incident(candidate, story) for story in sent
        ):
            continue
        if any(
            same_event(tokens, title_tokens(p.headline) | title_tokens(p.candidate.title), entity, p.entity)
            for p in picks
        ):
            continue
        # Never send two non-update alerts for the same entity in a single poll unless the second
        # is a completely unrelated 10/10 blockbuster.
        if named and not update and any(_same_entity(entity, p.entity) for p in picks):
            same_ent_picks = [p for p in picks if _same_entity(entity, p.entity)]
            l_core = _non_entity_tokens(tokens, entity)
            overlapping_same_poll = any(
                len(l_core & _non_entity_tokens(title_tokens(p.headline) | title_tokens(p.candidate.title), p.entity)) >= 2
                for p in same_ent_picks
            )
            if score < 10 or overlapping_same_poll:
                continue
        if (
            named and not update and score < config.entity_repeat_score
            and _entity_recently_alerted(entity, sent, picks, _lab_cutoff(entity, tokens, sent, cutoff, now))
        ):
            continue
        picks.append(Pick(
            candidate=candidate,
            score=min(score, 10),
            entity=entity,
            category=category,
            headline=("Update: " + headline) if update and not headline.lower().startswith("update") else headline,
            why=_whole_sentences(entry.get("why"), WHY_MAX_CHARS),
            update=update,
            source_summary=(fused_summaries or {}).get(candidate, ""),
            outlets=len((corroboration or {}).get(candidate, ())),
        ))
    picks.sort(key=lambda p: (p.score, p.outlets), reverse=True)
    if eligible_out is not None:
        eligible_out.extend(p for p in picks if p.score >= config.min_score or _concrete_floor(p))
    return _cap_wire_picks(picks, config, room_today, sent_this_hour, floor_score)


def _cap_wire_picks(
    picks: list[Pick], config: EditorConfig, room_today: int, sent_this_hour: int, floor_score: int,
) -> list[Pick]:
    """Up to three stories at or above min_score per hour, or one floor-score story when there is no blockbuster.

    Once the day is a third spent, an hour carries one ordinary story and a second only when it is strong, so big news
    does not queue for hours behind small news. A 10 still goes out when the day's room is already gone.
    """
    breaking = [p for p in picks if p.score >= config.min_score]
    daily_limit = max(0, min(config.max_per_run, room_today))
    quiet_floor = min(QUIET_ROOM_FLOOR, max(0, config.max_per_day - 3))
    sent_this_hour = max(0, sent_this_hour)
    if not breaking:
        pool = [p for p in picks if p.score >= floor_score and _concrete_floor(p)]
        kept = pool[:min(daily_limit, 0 if sent_this_hour else 1)]
    elif room_today > quiet_floor:
        kept = breaking[:min(daily_limit, max(0, HOURLY_BREAKING_CAP - sent_this_hour))]
    else:
        kept = []
        for pick in breaking:
            taken = sent_this_hour + len(kept)
            if len(kept) < daily_limit and taken < (STRONG_HOURLY_CAP if _strong(pick) else 1):
                kept.append(pick)
    # A 10 still goes out when the day is full, once in that clock hour.
    if room_today <= 0 and sent_this_hour <= 0:
        seen = {id(p.candidate) for p in kept}
        extra = max(0, config.max_per_run - len(kept))
        overflow = [p for p in picks if p.score >= 10 and id(p.candidate) not in seen]
        kept += overflow[:extra]
    return kept


def reserve_fits(pick: Pick, taken: int, config: EditorConfig, room_today: int) -> bool:
    """Whether a held-back story may take a dropped one's place when the hour already has `taken` alerts."""
    if pick.score < config.min_score:
        return not taken
    if room_today > min(QUIET_ROOM_FLOOR, max(0, config.max_per_day - 3)):
        return taken < HOURLY_BREAKING_CAP
    return taken < (STRONG_HOURLY_CAP if _strong(pick) else 1)


def _strong(pick: Pick) -> bool:
    return pick.score >= 9 or (pick.score >= 8 and pick.outlets >= WIDE_COVERAGE)


def _different_labs(left: str, right: str) -> bool:
    """Two known, different AI labs: a reset at one says nothing about the other."""
    left, right = _canonical_entity(left), _canonical_entity(right)
    return left in AI_LABS and right in AI_LABS and left != right


def _carry_official_resets(items: list[Candidate], picks: list[Pick], sent: list[SentStory]) -> list[Pick]:
    """Send an official usage-reset post even when the model treats the casual wording as chatter."""
    carried = list(picks)
    for item in items:
        if not is_official_reset_notice(item):
            continue
        phase = _reset_phase(item)
        tokens = title_tokens(item.title)
        lab = item.entity or ""
        if any(
            not _different_labs(lab, pick.entity)
            and similar(tokens, title_tokens(pick.candidate.title)) and _reset_phase(pick.candidate) == phase
            for pick in carried
        ):
            continue
        if any(
            not _different_labs(lab, story.entity) and not _is_later_reset(item, story)
            and similar(tokens, story.tokens) and _reset_phase_text(story) == phase
            for story in sent
        ):
            continue
        sentence = official_usage_reset(f"{item.title} {item.summary or ''}") or clean_title(item.title)
        headline = _short(sentence, HEADLINE_MAX_CHARS)
        rest = [
            part.strip() for part in re.split(r"(?<=[.!?])\s+", clean_title(item.title))
            if part.strip() and part.strip() != sentence and not part.strip().lower().startswith("merry ")
        ]
        why = _short(rest[0], WHY_MAX_CHARS) if rest else ""
        inferred = next((name for name, pat in RULE_ENTITIES.items() if pat.search(f"{item.title} {item.source}")), "")
        entity = item.entity or inferred or "OpenAI"
        if entity == "Alphabet / Google":
            entity = "Google"
        carried.append(Pick(item, 9, entity, "AI", headline, why, False))
    carried.sort(key=lambda pick: pick.score, reverse=True)
    return carried


def _reset_phase_text(story: SentStory) -> str:
    if re.search(r"\b(?:landed|is done|complete(?:d)?)\b", story.headline, re.I):
        return "landed"
    return "scheduled"


def _keep_official_resets(
    items: list[Candidate],
    picks: list[Pick],
    sent: list[SentStory],
    config: EditorConfig,
    room: int,
    sent_this_hour: int,
    floor_score: int,
    eligible: list[Pick] | None = None,
) -> list[Pick]:
    """Keep an official reset on the wire even when the hour is already full."""
    carried = _carry_official_resets(items, picks, sent)
    if eligible is not None:
        eligible.extend(
            pick for pick in carried
            if is_official_reset_notice(pick.candidate) and pick not in eligible
        )
    kept = _cap_wire_picks(carried, config, room, sent_this_hour, floor_score)
    kept_ids = {id(pick.candidate) for pick in kept}
    extra = [
        pick for pick in carried
        if is_official_reset_notice(pick.candidate) and id(pick.candidate) not in kept_ids
    ]
    return kept + extra[:1]


def _concrete_floor(pick: Pick) -> bool:
    """A quiet-hour 7 must name a number or a real event, and it must not be junk."""
    if editor_junk_reason(pick.candidate):
        return False
    title = clean_title(pick.candidate.title)
    probe = f"{title} {(pick.candidate.summary or '')[:300]} {pick.headline}"
    return has_hard_facts(probe) or bool(RULE_EVENT.search(probe))


def numbers_grounded(written: str, source: str) -> bool:
    """True when every number the model wrote appears in the source, allowing plain rounding (11.44 -> 11.4)."""
    available = _numbers(source)
    available_floats: list[float] = []
    for item in available:
        try:
            parsed = float(item)
        except ValueError:
            continue
        if parsed != 0:
            available_floats.append(parsed)
    for number in _numbers(written):
        if number in available:
            continue
        decimals = len(number.split(".")[1]) if number.count(".") == 1 else 0
        try:
            value = float(number)
        except ValueError:
            return False
        if not any(round(s_val, decimals) == value for s_val in available_floats):
            return False
    return True


def _floats(numbers: set[str]) -> list[float]:
    """The numbers that parse as floats (version strings such as 26.1.2 do not)."""
    values = []
    for number in numbers:
        try:
            values.append(float(number))
        except ValueError:
            continue
    return values


_TEXTBOOK_WHY_FILLER = re.compile(
    r"\b(?:alter(?:s|ing)? borrowing costs|"
    r"sets? a (?:severe |new |major )?regulatory precedent|"
    r"directly impacts? component margins|"
    r"redefine(?:s|ing)? import tariffs|"
    r"maintain(?:s|ing)? [\w'’]+(?:\s+\w+){0,2} competitive (?:edge|position|advantage)|"
    r"expands? (?:foreign )?semiconductor manufacturing footprint|"
    r"signals? (?:growing|increasing|rising) (?:demand|pressure|competition)|"
    r"highlights? (?:growing|increasing|rising) (?:demand|pressure|concerns|scrutiny)|"
    r"underscores? (?:broader|growing) (?:concerns|demand|momentum)|"
    r"reflects? ongoing pricing adjustments|"
    r"amid ongoing efforts to evaluate|"
    r"fill(?:s|ing)? persistent vacancies|"
    r"stalls? the administration['’]s leadership transition|"
    r"reflects? tax obligations settled)\b",
    re.I,
)


def _clean_why(headline: str, why: str) -> str:
    clean = (why or "").strip()
    if not clean:
        return ""
    h_toks = title_tokens(headline)
    w_toks = title_tokens(clean)
    if h_toks and w_toks:
        overlap = len(h_toks & w_toks) / min(len(h_toks), len(w_toks))
        if overlap >= 0.70 and not _numbers(clean) - _numbers(headline):
            return ""
    if _TEXTBOOK_WHY_FILLER.search(clean) and not _numbers(clean):
        return ""
    if AUTHOR_BIO_RE.search(clean):
        return ""
    return clean


def _fallback_why(headline: str, summary: str) -> str:
    """One or two distinct source sentences the headline does not already say, or nothing."""
    extra = _strip_overlapping_lead(headline, summary)
    if not extra:
        return ""
    extra = re.sub(r"(?<=[a-z]{2}[.!?])(?=[A-Z][a-z])", " ", extra)
    raw_sentences = re.split(r"(?<=[.!?…])\s+", extra)
    kept: list[str] = []
    source_probe = f"{headline} {summary}"
    for part in raw_sentences:
        sentence = part.strip()
        if AUTHOR_BIO_RE.search(sentence):
            break  # what follows a byline is about the writer too
        if len(sentence) < 35 or sentence.endswith(("…", "...")):
            continue
        if _TEXTBOOK_WHY_FILLER.search(sentence) and not _numbers(sentence):
            continue
        if not numbers_grounded(sentence, source_probe):
            continue
        kept.append(sentence)
        if len(kept) >= 2 or sum(len(s) for s in kept) >= WHY_MAX_CHARS - 20:
            break
    if not kept:
        return ""
    combined = _whole_sentences(" ".join(kept), WHY_MAX_CHARS)
    if combined and combined[0].islower():
        combined = combined[0].upper() + combined[1:]
    if combined and combined[-1] not in ".!?…":
        combined += "."
    return combined


_POST_BRACKETS = re.compile(r"\[(?:quoting @|X community note)[^\]]*\]?")
_POST_SYMBOLS = re.compile(r"[\u2190-\u21ff\u2300-\u27bf\u2900-\u2bff\ufe0f\u200d\U0001f000-\U0001faff]")
_POST_LABEL = re.compile(r"(?:(?<=^)|(?<=[.!?]\s))(?:[A-Z][A-Z0-9&.-]{2,}\s*){1,3}:\s+")
_POST_FIRST_PERSON = re.compile(r"\b(?:I|I['’]\w+|my|we|we['’]\w+|our|you|your)\b", re.I)


def _post_prose(text: str) -> str:
    """An X post's plain factual sentences, for the rare brief the model leaves blank."""
    text = _POST_BRACKETS.sub(" ", text)
    text = " ".join(_POST_SYMBOLS.sub(" ", text).replace(" > ", " ").split())
    text = _POST_LABEL.sub("", re.sub(r"\s+([:.,!?])", r"\1", text))
    return " ".join(
        part for part in re.split(r"(?<=[.!?])\s+", text)
        if not _POST_FIRST_PERSON.search(part) and re.search(r"[.!?]$", part)
    )


def _grounded(pick: Pick) -> Pick:
    if pick.checked:
        return pick
    extra_summary = pick.source_summary or ""
    source = f"{pick.candidate.title} {pick.candidate.summary} {extra_summary}"
    headline, why = pick.headline, _clean_why(pick.headline, pick.why)
    body = headline[len("Update: "):] if pick.update and headline.startswith("Update: ") else headline
    if not numbers_grounded(body, source):
        LOG.warning("Editor headline changed a number; using the source headline instead.")
        body = _short(clean_title(pick.candidate.title), HEADLINE_MAX_CHARS)
        if pick.category == "Leak" and pick.candidate.role != "official" and not re.match(r"leak\b", body, re.I):
            body = _short("Leak: " + body, HEADLINE_MAX_CHARS)  # unconfirmed news must never lose its label
        headline = ("Update: " + body) if pick.update else body
    if why and not numbers_grounded(why, source):
        why = ""
    if not why:
        combined_summary = f"{pick.candidate.summary or ''} {extra_summary}".strip()
        if pick.candidate.role:
            combined_summary = _post_prose(combined_summary)
        why = _fallback_why(headline, combined_summary)
    return Pick(pick.candidate, pick.score, pick.entity, pick.category, headline, why, pick.update, extra_summary)


def to_alert(pick: Pick, url: str) -> Alert:
    pick = _grounded(pick)
    line = pick.headline.rstrip(".")
    if pick.why:
        sep = " " if line.endswith(("…", "!", "?")) else ". "
        line = f"{line}{sep}{pick.why}"
    return Alert(
        title=line,
        url=url,
        entity=pick.entity,
        category=pick.category.upper(),
        urgency="CRITICAL" if pick.score >= 10 else "HIGH",
        source=pick.candidate.source,
        keys=(f"editor:{url_key(url)}", f"editor:{title_key(pick.candidate.title)}"),
        published_at=pick.candidate.published_at,
        summary=pick.why,
        editorial=True,
    )


# ---------------------------------------------------------------------------
# Built-in scorer (no API key, or the model is down)

_RX = lambda pattern: re.compile(pattern, re.I)  # noqa: E731
RULE_ENTITIES = {
    "Nvidia": r"nvidia|\bnvda\b|jensen huang", "AMD": r"\bamd\b|advanced micro", "Intel": r"\bintel\b",
    "TSMC": r"\btsmc\b|taiwan semiconductor", "Broadcom": r"broadcom|\bavgo\b", "Micron": r"\bmicron\b|\bmu\b",
    "SK Hynix": r"hynix", "Samsung": r"samsung", "SanDisk": r"sandisk|\bsndk\b", "Western Digital": r"western digital|\bwdc\b",
    "ASML": r"\basml\b", "Qualcomm": r"qualcomm", "Arm": r"\barm holdings\b", "Microsoft": r"microsoft|\bazure\b",
    "Google": r"google|alphabet|gemini|deepmind|waymo", "Amazon": r"amazon|\baws\b|\bamzn\b", "Meta": r"\bmeta\b|facebook|instagram|whatsapp",
    "Apple": r"\bapple\b|iphone", "Alibaba": r"alibaba|\bqwen\b", "Tesla": r"tesla|elon musk", "OpenAI": r"openai|chatgpt|sam altman",
    "Anthropic": r"anthropic|\bclaude\b", "xAI": r"\bxai\b|\bgrok\b", "DeepSeek": r"deepseek", "Moonshot AI": r"moonshot|\bkimi\b",
    "Zhipu AI": r"zhipu|\bglm-", "ByteDance": r"bytedance|tiktok", "Thinking Machines Lab": r"thinking machines",
    "Oracle": r"\boracle\b", "CoreWeave": r"coreweave", "Databricks": r"databricks", "SpaceX": r"spacex|starlink",
    "SoftBank": r"softbank", "Fed": r"\bfed\b|federal reserve|fomc|powell", "US Inflation": r"\bu\.?s\.? (?:cpi|inflation|pce)|consumer price",
    "Jobs": r"payrolls|jobs report|unemployment rate", "RBI": r"\brbi\b|reserve bank of india", "ECB": r"\becb\b|european central bank",
    "BoJ": r"\bboj\b|bank of japan", "Marksans Pharma": r"marksans", "SEBI": r"\bsebi\b",
    "SEC": r"\bsec\b|securities and exchange", "DOJ": r"\bdoj\b|justice department", "FTC": r"\bftc\b", "FDA": r"\busfda\b|\bfda\b",
}
RULE_ENTITIES = {name: _RX(pattern) for name, pattern in RULE_ENTITIES.items()}
RULE_TOPIC = _RX(r"\bai\b|artificial intelligence|chip|semiconductor|\bhbm\b|\bdram\b|\bnand\b|memory price|data cent(?:er|re)|"
                 r"export (?:control|curb|ban|restriction)|antitrust|cyber|breach|ransomware|zero-day|\bipo\b|merger|acquisition|"
                 r"interest rate|rate (?:hike|cut)|\bcpi\b|inflation|treasury|bitcoin|stock market|s&p 500|nasdaq|sensex|nifty")
RULE_EVENT = _RX(r"\b(?:acquires?|acquired|to (?:buy|acquire)|buys|agrees? to (?:buy|acquire|merge|sell)|takeover|merger deal|"
                 r"invests?|invested|signs?|signed|partners? with|resigns?|steps? down|settles?|settled|halts?|halted|pauses?|paused|suspends?|suspended|defaults?|"
                 r"launch(?:es|ed)?|unveil(?:s|ed)?|releases?d?|introduc(?:es|ed)|debuts?|rolls out|"
                 r"rais(?:es|ed) \$|funding round|valued at|files? for (?:an? )?ipo|prices? ipo|files? form 8-k|"
                 r"sues?|sued|lawsuit|fined?|fines|penalty|bans?|banned|approv(?:es|ed)|clears?|cleared|blocks?|blocked|"
                 r"indict(?:s|ed|ment)?|charged|convicted|rul(?:es|ed|ing)|verdict|loses? (?:\w+ ){0,3}(?:case|fight|appeal|bid)|wins? (?:\w+ ){0,3}(?:case|appeal)|"
                 r"lay(?:s|ing)? off|layoffs?|job cuts|cut(?:s|ting)? (?:\w+ ){0,3}(?:jobs|workforce)|"
                 r"(?:reports?|posts?|beats?|miss(?:es)?|tops?) (?:\w+ ){0,3}(?:revenue|profit|earnings|estimates|loss)|"
                 r"(?:raises?|cuts?|lowers?|lifts?) (?:\w+ ){0,2}(?:guidance|forecast|outlook)|"
                 r"(?:hikes?|cuts?|raises?|holds?|keeps?|leaves?) (?:\w+ ){0,2}rates?|"
                 r"(?:cpi|inflation|prices?|payrolls) (?:rose|rises|fell|falls|jumps?|slows?|accelerates?|eases?)|"
                 r"outage|breach(?:ed)?|hacked|recalls?|export (?:curbs?|controls?|restrictions?)|tariffs? on|sanctions?)\b")
RULE_WEAK = _RX(r"\bahead of\b|\bawait|\blooms?\b|\beyes\b|what to (?:expect|know|watch)|preview|\bcould\b|\bmay\b|\bmight\b|"
                r"\bshould\b|\bwould\b|\?|podcast|\bvideo\b|\bwatch\b|interview|opinion|analysis|explainer|how to|\bwhy\b|"
                r"price target|upgrade|downgrade|(?:stocks?|shares|futures|indexes|indices|markets?) (?:\w+ ){0,2}(?:rise|rises|fall|falls|dip|dips|gain|gains|slip|slips|edge|edges|climb|climbs|slide|slides|rally|tumble)|"
                r"little changed|\blive\b|q&a|submit your questions|top .* searches|rumou?r|\bleak|forecast 👀|"
                r"\bsays\b|\bsaid\b|\btold\b|\bset to\b|\bplans? to\b|\bconsider|\bweighs?\b|\bin talks\b|\breportedly\b")
RULE_INTERVIEW = re.compile(r"^(?:\[[^\]]+\]\s*)?[^:]{2,45}:\s")
RULE_JUNK = _RX(r"deals? and freebies|app deals|price drop|lowest price|discount|\bon sale\b|\bkb\d{6,}|cumulative update|"
                r"\bdrivers?\b|interesting fact|\bguide\b|takeaways|key facts|newsletter|risk report|stock market news|"
                r"live updates|\bseries\b|\bpodcast|\bquiz|\bhoroscope|\brecipe|\bdeal of the day|"
                r"\betf\b|\([A-Z0-9]{1,6}\.[A-Z]{1,3}\)|\bper ?cent off\b|\d% off\b|^what .+ means?\b")
RULE_SMALL_MONEY = re.compile(r"\$\s?(\d+(?:\.\d+)?)\s?(?:million|mn|m)\b", re.I)
RULE_MONEY = re.compile(r"\$\s?(\d+(?:\.\d+)?)\s?(billion|bn|b\b|trillion|tn)", re.I)
TIER1 = _RX(r"reuters|bloomberg|wall street journal|\bwsj\b|financial times|\bft\b|\bcnbc\b|associated press|\bap news|"
            r"the information|nikkei|techcrunch|the verge|axios|ars technica|semianalysis|south china morning post|\bscmp\b|"
            r"trendforce|hugging face|aws news|federal reserve|bureau of labor|\bbea\b|\bsec\b|newsroom|"
            r"white house|federal register|\bofficial\b|\bblog\b|press release|investor relations|openai|anthropic|google|nvidia|microsoft")
LOW_TIER = _RX(r"富途|futu|marketscreener|inshorts|yugatech|dataconomy|arise|benzinga|investing\.com|seeking alpha|"
               r"motley fool|zacks|tipranks|gurufocus|stocktwits|msn|yahoo|ndtv|times now|news18|tradingkey|scconline|"
               r"smbtech|mashable|wccftech|globenewswire|accesswire|ein presswire|x: |reddit|medium|substack")


# Subjects the reader never asked for, whoever publishes them. Each one here was sent to his phone by mistake once.
_TECH_LINK = _RX(r"\bai\b|artificial intelligence|\bchips?\b|chipmak|semiconductor|\bgpus?\b|memory|data cent(?:er|re)|\bcloud\b|"
                 r"software|\btech|\bllms?\b|photonic|\bservers?\b|foundry|\bfabs?\b|synopsys|cadence|ansys|marvell|(?-i:\bArm\b)|robot|quantum|cyber|\bapp\b|internet|telecom|\biphone|export control")
_OFF_TOPIC = (
    ("space", _RX(r"\bstarship\b|\brockets?\b|spacecraft|\bastronauts?\b|\bbooster (?:catch|landing)|\bfalcon (?:9|heavy)\b|\blaunchpad\b"),
     _RX(r"\bipo\b|\bai\b|\bchips?\b|\bnvidia\b|\$\s?\d|\bshares?\b|\bstocks?\b|\bearnings\b|\bguidance\b|\brevenue\b|"
         r"\bmicron\b|sandisk|\bamd\b|\bintel\b|\btsmc\b|hynix")),
    ("medicine", _RX(r"\bdrugs?\b|\bhuman trials?\b|\bclinical (?:trials?|stage)\b|\bphase (?:[1-3]|i{1,3})\b(?= (?:\w+ )?(?:trial|study|data|results))|\btherap(?:y|ies)\b|\bvaccines?\b|"
                     r"parkinson|alzheimer|\bcancer\b|\boncology\b|\bobesity\b"), _RX(r"marksans|\btariff|\bamazon\b|\bamzn\b")),
    ("hobby hardware", _RX(r"\bmodders?\b|\bmodded\b|\boverclock"), None),
    ("ex-official's opinion", _RX(r"\b(?:ex|former)[- ](?:[\w-]+ ){0,4}(?:policymaker|governor|official|economist|board member|president|chief)s?\b"
                                  r".{0,20}\b(?:says?|said|sees?|expects?|warns?|predicts?)\b"), None),
    ("market wrap", _RX(r"\b(?:wall st(?:reet)?|s&p 500|nasdaq|dow|sensex|nifty|stocks|markets?|futures)\b(?: \w+){0,2} "
                        r"(?:closes?|ends?|opens?|finish(?:es)?|settles?) (?:\w+ ){0,2}(?:higher|lower|up|down|flat|mixed|green|red)\b"),
     _RX(r"\b(?:record|circuit breaker|worst|biggest|crash)")),
    ("small fraud case", _RX(r"\bsec\b.{0,20}\bcharges?\b|\bcharged (?:in|with)\b.{0,60}\bfraud|\bponzi\b|\bfraud scheme\b"), None),
    ("gift", _RX(r"\btrump accounts?\b|\bcharitable (?:gift|donation)"), None),
)
_BREACH = _RX(r"\bdata (?:breach|leak)\b|\bbreach(?:ed|es)?\b|\bhack(?:ed|ers?)\b|\bransomware\b|\bcyber-?attack|\boffline after\b")
_CLOUD_NAMES = _RX(r"github|cloudflare|\bokta\b|crowdstrike|snowflake|hugging face|\bnpm\b|pypi|\bstripe\b|\bvercel\b|mistral|perplexity|"
                   r"cursor|\bai (?:lab|model|agent)|\brbi\b|\bbank|exchange\b|billion")
_DEAL = _RX(r"\bto (?:buy|acquire)\b|\bacqui(?:res?|red|sition)\b|\bmerg(?:er|es|ing)\b|\bbuyout\b|\btakeover\b")


def off_topic(item: Candidate, headline: str = "") -> str:
    """Which unwanted subject a story is about, or "". Followed companies' own posts and filings always pass."""
    if item.role in {"official", "staff", "bench"} or item.kind in {"filing", "macro", "regulator", "status"} and item.verified:
        return ""
    title = f"{clean_title(item.title)} {headline}".strip()
    if "marksans" in title.lower():
        return ""
    for name, subject, excuse in _OFF_TOPIC:
        if subject.search(title) and not (excuse and excuse.search(title)):
            if name == "small fraud case" and any(
                pattern.search(title) for key, pattern in RULE_ENTITIES.items() if key not in {"SEC", "DOJ", "FTC", "FDA"}
            ):
                continue
            return name
    followed = any(pattern.search(title) for key, pattern in RULE_ENTITIES.items() if key not in {"SEC", "DOJ", "FTC", "FDA"})
    if _BREACH.search(title) and not followed and not _CLOUD_NAMES.search(title):
        return "breach at an ordinary organisation"
    if _DEAL.search(title) and not followed:
        text = f"{title} {(item.summary or '')[:400]}"
        money = max((float(n) * (1000 if unit.lower().startswith("t") else 1) for n, unit in RULE_MONEY.findall(text)), default=0)
        if money < 20 and not _TECH_LINK.search(text):
            return "deal with no tech link"
    host = (urlsplit(item.url).hostname or "").lower()
    if item.source == "Hacker News" and host in {"news.ycombinator.com", "gist.github.com"}:
        return "personal post"
    return ""


def rule_score(item: Candidate) -> tuple[int, str]:
    """A strict, explainable importance score for one headline, with the entity it is about."""
    title = clean_title(item.title)
    text = f"{title} {(item.summary or '')[:200]}"
    if RULE_JUNK.search(title):
        return 1, ""
    entity = next((name for name, pattern in RULE_ENTITIES.items() if pattern.search(title)), "")
    score = 4
    if is_official_reset_notice(item):
        return 9, item.entity or entity or "OpenAI"
    if is_official_launch_post(item):
        return 9, item.entity or entity
    if entity:
        score += 2
    else:
        entity = next((name for name, pattern in RULE_ENTITIES.items() if pattern.search(text)), "")
        if entity or RULE_TOPIC.search(text):
            score += 1
        else:
            return 2, ""
    if RULE_EVENT.search(title):
        score += 2
    money = max((float(n) * (1000 if unit.lower().startswith("t") else 1) for n, unit in RULE_MONEY.findall(text)),
                default=0)
    if money >= 10:
        score += 2
    elif money >= 1:
        score += 1
    elif RULE_SMALL_MONEY.search(title):
        score -= 2  # a small funding round or deal
    if TIER1.search(item.source):
        score += 1
    if LOW_TIER.search(item.source) or item.kind == "social":
        score -= 2
    if RULE_WEAK.search(title):
        score -= 3
    elif item.kind != "status" and RULE_INTERVIEW.match(title):
        score -= 2
    if not RULE_ENTITIES.get(entity, re.compile("^$")).search(title) and money < 10:
        score = min(score, 7)  # not clearly about a followed company or the Fed
    return max(1, min(score, 10)), entity or "Markets"


def rule_category(text: str) -> str:
    checks = (
        ("Macro", r"\bfed\b|federal reserve|fomc|\bcpi\b|inflation|payrolls|\brbi\b|\becb\b|rate (?:hike|cut)|rates"),
        ("Regulation", r"court|ruling|lawsuit|sue|fine|ban|antitrust|indict|charged|regulator|export"),
        ("Deal", r"acquir|to buy|buys|merger|takeover|deal"),
        ("Funding", r"rais(?:es|ed) \$|funding|valued at|\bipo\b"),
        ("Earnings", r"revenue|profit|earnings|guidance|quarter"),
        ("Security", r"breach|hack|ransomware|zero-day|vulnerabilit|outage"),
        ("Memory", r"\bdram\b|\bnand\b|\bhbm\b|memory"),
        ("Chips", r"chip|semiconductor|gpu"),
        ("AI", r"\bai\b|model|chatbot|gemini|claude|chatgpt|grok"),
    )
    return next((name for name, pattern in checks if re.search(pattern, text, re.I)), "Big Tech")


RULE_MIN_SCORE = 8
# Without a model, a bare "launches/unveils" headline is too often a minor product update; only a top
# lab's new model or Nvidia's new chip can go out that way, and only from a top-tier or official source.
RULE_LAUNCH = _RX(r"launch(?:es|ed)?|unveil(?:s|ed)?|releases?d?|introduc(?:es|ed)|debuts?|rolls out")
RULE_LAUNCH_ENTITIES = frozenset({"OpenAI", "Anthropic", "Google", "DeepSeek", "xAI", "Nvidia"})
RULE_FLAGSHIP = _RX(r"\bmodels?\b|\bgpt-?\d|\bgemini \d|\bclaude (?:\w+ )?\d|\bgrok \d|\bdeepseek[- ]?[rv]\d|"
                    r"\bgpus?\b|\bchips?\b|blackwell|rubin")
FALLBACK_META = "rule_sent_at"


def _launch_only(title: str) -> bool:
    events = [m.group(0) for m in RULE_EVENT.finditer(title)]
    return bool(events) and all(RULE_LAUNCH.fullmatch(event) for event in events)


_ENTITY_CANONICAL = {
    "alphabet": "google", "google deepmind": "google", "deepmind": "google", "alphabet / google": "google",
    "federal reserve": "fed", "fomc": "fed", "fed rate": "fed",
    "aws": "amazon", "amazon web services": "amazon",
    "meta ai": "meta", "facebook": "meta",
    "chatgpt": "openai", "claude": "anthropic", "grok": "xai", "tiktok": "bytedance",
    "qwen": "alibaba", "kimi": "moonshot ai", "moonshot": "moonshot ai", "gemini": "google", "codex": "openai",
    "claude code": "anthropic", "zhipu": "zhipu ai", "z.ai": "zhipu ai", "mistral": "mistral ai",
    "thinking machines": "thinking machines lab", "reserve bank of india": "rbi",
    "european central bank": "ecb", "bank of japan": "boj",
}


def _canonical_entity(name: str) -> str:
    low = name.casefold().strip()
    return _ENTITY_CANONICAL.get(low, low)


def _same_entity(left: str, right: str) -> bool:
    left, right = left.casefold().strip(), right.casefold().strip()
    if not (left and right):
        return False
    c_left, c_right = _canonical_entity(left), _canonical_entity(right)
    if c_left == c_right:
        return True
    l_parts = {_canonical_entity(p) for p in left.split(" / ")}
    r_parts = {_canonical_entity(p) for p in right.split(" / ")}
    return bool(l_parts & r_parts)


def rule_picks(
    items: list[Candidate], sent: list[SentStory], config: EditorConfig, room: int, now: datetime,
) -> list[Pick]:
    min_score = max(config.min_score, RULE_MIN_SCORE)
    cooldown = timedelta(hours=max(20.0, config.entity_cooldown_hours))
    recent_entities = {story.entity for story in sent if now - story.sent_at < cooldown}
    picks = []
    for item in items:
        score, entity = rule_score(item)
        if score < min_score:
            continue
        launch_post = is_official_launch_post(item)
        if (item.kind == "social" and not launch_post and not is_official_reset_notice(item)) or editor_junk_reason(item):
            continue
        if not launch_post and _launch_only(clean_title(item.title)) and not (
            entity in RULE_LAUNCH_ENTITIES and TIER1.search(item.source) and RULE_FLAGSHIP.search(item.title)
        ):
            continue
        title = _short(clean_title(item.title), 110)
        tokens = title_tokens(title)
        if any(
            similar(tokens, story.tokens) and not _different_actors(tokens, story.tokens, entity, story.entity)
            for story in sent
        ):
            continue
        if any(
            similar(tokens, title_tokens(p.headline))
            and not _different_actors(tokens, title_tokens(p.headline), entity, p.entity)
            for p in picks
        ):
            continue
        # Without a model to tell events apart, allow one alert per company or topic a day.
        # An official usage reset is not blocked by an earlier alert about the same lab.
        if not is_official_reset_notice(item) and any(
            _same_entity(entity, other) for other in recent_entities | {p.entity for p in picks}
        ):
            continue
        category = "AI" if is_official_reset_notice(item) else rule_category(title)
        picks.append(Pick(item, score, entity, category, title, "", False))
    picks.sort(key=lambda p: p.score, reverse=True)
    # One a run: an hourly poll during a long outage must not turn into a stream of keyword matches.
    return picks[: max(0, min(1, config.max_per_run, room))]


def _fallback_sent(memory: NewsMemory, now: datetime) -> list[str]:
    try:
        stamps = json.loads(memory.get_meta(FALLBACK_META) or "[]")
    except ValueError:
        return []
    recent = []
    for stamp in stamps if isinstance(stamps, list) else []:
        try:
            if now - datetime.fromisoformat(str(stamp)) < timedelta(hours=24):
                recent.append(str(stamp))
        except ValueError:
            continue
    return recent


def _fallback_picks(
    items: list[Candidate], sent: list[SentStory], config: EditorConfig, room: int, now: datetime, memory: NewsMemory,
    *,
    sent_this_hour: int = 0,
) -> list[Pick]:
    """The built-in scorer's picks, held to its own daily cap (counted whether or not delivery works)."""
    used = _fallback_sent(memory, now)
    room = min(room, max(0, config.fallback_max_per_day - len(used)))
    picks = rule_picks(items, sent, config, room, now)
    picks = _carry_official_resets(items, picks, sent)
    # A second poll in the same hour stays quiet unless the keyword scorer found a 10
    # or an official developer posted a usage reset.
    if sent_this_hour:
        picks = [pick for pick in picks if pick.score >= 10 or is_official_reset_notice(pick.candidate)]
    if picks:
        memory.set_meta(FALLBACK_META, json.dumps(used + [now.isoformat()] * len(picks)))
    return picks


@dataclass
class EditorResult:
    model: str = ""
    considered: int = 0
    picks: list[Pick] = field(default_factory=list)
    fallback: bool = False  # the model was configured but failed; items stay open for the next run
    note: str = ""
    raw: list = field(default_factory=list)
    reserves: list[Pick] = field(default_factory=list)  # good enough to send, held back only by the hourly cap
    reserve_fits: Callable[[Pick, int], bool] = lambda _pick, _kept: True
    waiting: bool = False  # a mid-hour check that found nothing urgent and asked no model
    judged: list = field(default_factory=list)  # every headline this run settled, to skip next time

    @property
    def judge(self) -> str:
        if self.model:
            return self.model
        if self.waiting:
            return self.note
        if self.fallback:
            return f"built-in scorer (model unavailable: {self.note})"
        return "built-in scorer" if self.considered else "not needed"


def _known_failed(memory: NewsMemory) -> list[str]:
    rows = memory.db.execute("SELECT key FROM editor_meta WHERE key LIKE 'model_failed:%'").fetchall()
    return [key.split(":", 1)[1] for (key,) in rows]


def _prompt_signal(candidate: Candidate) -> int:
    """Cheap rank used only to decide which headlines reach the model. It never sends an alert."""
    title = clean_title(candidate.title)
    probe = f"{title} {(candidate.summary or '')[:240]}"
    score = 0
    if has_hard_facts(title):
        score += 5
    elif has_hard_facts(probe):
        score += 3
    if RULE_EVENT.search(title):
        score += 3
    if candidate.entity or any(pattern.search(title) for pattern in RULE_ENTITIES.values()):
        score += 3
    source = candidate.source or ""
    if candidate.verified or candidate.kind in {"filing", "macro", "regulator", "status"}:
        score += 3
    elif TIER1.search(source):
        score += 2
    if is_official_reset_notice(candidate):
        score += 10
    elif LOW_TIER.search(source) or candidate.kind == "social":
        score -= 4
    return score


def _take_diverse(
    items: list[Candidate], limit: int, *, minimum: int | None = None, per_source: int = 6,
    corroboration: dict[Candidate, list[str]] | None = None,
) -> list[Candidate]:
    if limit <= 0:
        return []

    def signal(item: Candidate) -> int:
        outlets = len((corroboration or {}).get(item, ()))
        return _prompt_signal(item) + (min(outlets, 8) if outlets >= 3 else 0)

    pool = [item for item in items if minimum is None or signal(item) >= minimum]
    pool.sort(key=lambda item: (signal(item), item.published_at), reverse=True)
    chosen: list[Candidate] = []
    deferred: list[Candidate] = []
    counts: dict[str, int] = {}
    for item in pool:
        source = (item.source or "").casefold()
        if source and counts.get(source, 0) >= per_source:
            deferred.append(item)
            continue
        chosen.append(item)
        if source:
            counts[source] = counts.get(source, 0) + 1
        if len(chosen) >= limit:
            return chosen
    if len(chosen) < limit:
        chosen.extend(deferred[: limit - len(chosen)])
    return chosen


_X_ROLE_WEIGHT = {"official": 2.0, "bench": 1.5, "staff": 1.0, "tracker": 1.0, "copy": 2.0, "analyst": 0.5}


def _x_slate(posts: list[Candidate]) -> list[Candidate]:
    """The posts most worth a seat: who is speaking first, then attention, with a cap per account."""
    ranked = sorted(
        posts, key=lambda p: (_X_ROLE_WEIGHT.get(p.role, 0.0) + math.log10(max(p.likes, 1)), p.published_at),
        reverse=True,
    )
    chosen: list[Candidate] = []
    counts: dict[str, int] = {}
    for post in ranked:
        if counts.get(post.account, 0) >= X_PROMPT_PER_ACCOUNT:
            continue
        counts[post.account] = counts.get(post.account, 0) + 1
        chosen.append(post)
        if len(chosen) >= X_PROMPT_SLOTS:
            break
    return sorted(chosen, key=lambda p: p.published_at, reverse=True)


def _prompt_slate(
    items: list[Candidate], now: datetime, recent_hours: float,
    corroboration: dict[Candidate, list[str]] | None = None,
) -> list[Candidate]:
    """When more than 90 headlines survive, keep recent ones and reserve seats for older hard facts."""
    recent_cut = now - timedelta(hours=recent_hours)
    recent: list[Candidate] = []
    older: list[Candidate] = []
    for item in items:
        (recent if item.published_at >= recent_cut else older).append(item)
    chosen_recent = _take_diverse(recent, min(PROMPT_RECENT_SLOTS, MAX_PROMPT_ITEMS), corroboration=corroboration)
    older_limit = min(PROMPT_OLDER_SLOTS, MAX_PROMPT_ITEMS - len(chosen_recent))
    chosen_older = _take_diverse(older, older_limit, minimum=3, corroboration=corroboration)
    spare = MAX_PROMPT_ITEMS - len(chosen_recent) - len(chosen_older)
    if spare:
        used = {id(item) for item in chosen_recent + chosen_older}
        rest = [item for item in recent + older if id(item) not in used]
        chosen_older.extend(_take_diverse(rest, spare, corroboration=corroboration))
    return sorted(chosen_recent + chosen_older, key=lambda item: item.published_at, reverse=True)


# The filler skips the model, so it only takes a hard story about a followed company, lab or central bank
# from a primary source or top wire. Everything else leaves the hour empty.
FILL_MIN_SCORE = 7
_FILL_SKIP_ENTITIES = frozenset({"SEC", "DOJ", "FTC", "FDA", "SpaceX", "Tesla"})
_FILL_REJECT = _RX(r"\bwall st(?:reet)?\b|\bstocks?\b|\bshares\b|\bfutures\b|\b(?:ex|former)[- ]|\bexpect(?:s|ed)?\b|\bsurvey\b|"
                   r"\bpoll\b|\bmodders?\b|\bhacked\b|\bnext year\b|\bgift\b|\bsafeguards?\b|\blikely to\b|^scoop\b|\bdavos\b|\bnonprofit\b")


def _hourly_fill_ok(
    item: Candidate,
    sent: list[SentStory],
    already_sent: Callable[[Candidate], bool] | None,
    *,
    memory: NewsMemory | None = None,
    cutoff: datetime | None = None,
) -> bool:
    """A quiet hour may carry this story only when it is unused, concrete, and not junk."""
    if item.published_at is None or item.published_at.utcoffset() is None:
        return False
    title = clean_title(item.title)
    if len(title) < 20:
        return False
    if item.kind == "social" and not is_official_reset_notice(item):
        return False
    if editor_junk_reason(item) or off_topic(item) or RULE_JUNK.search(title):
        return False
    if already_sent and already_sent(item):
        return False
    if memory is not None and memory.sent_at_url(url_key(item.url)) is not None:
        return False
    if RULE_WEAK.search(title) and not has_hard_facts(title):
        return False
    score, entity = rule_score(item)
    if not is_official_reset_notice(item) and (
        score < FILL_MIN_SCORE
        or _source_authority(item) < 2
        or entity in _FILL_SKIP_ENTITIES
        or not any(pattern.search(title) for pattern in RULE_ENTITIES.values())
        or _FILL_REJECT.search(title)
    ):
        return False
    resolved_entity = item.entity or entity
    if _launch_only(title) and not (
        entity in RULE_LAUNCH_ENTITIES and TIER1.search(item.source) and RULE_FLAGSHIP.search(item.title)
    ):
        return False
    probe = f"{title} {(item.summary or '')[:300]}"
    if not (
        has_hard_facts(title)
        or RULE_EVENT.search(title)
        or has_hard_facts(probe)
        or is_official_reset_notice(item)
    ):
        return False
    tokens = title_tokens(title)
    if any(same_event(tokens, story.tokens, resolved_entity, story.entity) for story in sent):
        return False
    if cutoff is not None and resolved_entity and _entity_recently_alerted(resolved_entity, sent, [], cutoff):
        return False
    return True


def _hourly_fill(
    news: list[Candidate],
    sent: list[SentStory],
    config: EditorConfig,
    now: datetime,
    already_sent: Callable[[Candidate], bool] | None = None,
    *,
    memory: NewsMemory | None = None,
) -> Pick | None:
    """Best unused concrete story for an hour that would otherwise stay silent."""
    since = now - timedelta(hours=config.max_window_hours)
    cutoff = None if config.entity_cooldown_hours <= 0 else now - timedelta(hours=config.entity_cooldown_hours)
    pool = [
        item for item in news
        if item.published_at is not None
        and item.published_at.utcoffset() is not None
        and since <= item.published_at <= now + timedelta(minutes=10)
        and _hourly_fill_ok(item, sent, already_sent, memory=memory, cutoff=cutoff)
    ]
    if not pool:
        return None
    pool.sort(key=lambda item: (_prompt_signal(item), _source_authority(item), item.published_at), reverse=True)
    item = pool[0]
    title = clean_title(item.title)
    headline = _short(title, HEADLINE_MAX_CHARS)
    why = _fallback_why(headline, item.summary or "")
    _score, entity = rule_score(item)
    entity = item.entity or entity or "Markets"
    if entity == "Alphabet / Google":
        entity = "Google"
    category = "AI" if is_official_reset_notice(item) else rule_category(title)
    return Pick(item, WIRE_FLOOR_SCORE, entity, category, headline, why, False)


def _apply_hourly_fill(
    result: EditorResult,
    news: list[Candidate],
    memory: NewsMemory,
    config: EditorConfig,
    now: datetime,
    already_sent: Callable[[Candidate], bool] | None = None,
) -> None:
    """If this clock hour has sent nothing, put one concrete unused story on the wire."""
    if not config.token or result.fallback or result.picks:
        return
    if memory.sent_count(now) >= config.max_per_day:
        return
    sent_this_hour = memory.sent_since(now.replace(minute=0, second=0, microsecond=0))
    if sent_this_hour:
        return
    pick = _hourly_fill(news, memory.recent(now, PROMPT_SENT_HOURS), config, now, already_sent, memory=memory)
    if pick is None:
        return
    result.picks = [pick]
    if all(id(item) != id(pick.candidate) for item in result.judged):
        result.judged.append(pick.candidate)


MID_HOUR_MINUTES = 40


def _urgent(item: Candidate, corroboration: dict[Candidate, list[str]]) -> bool:
    """Worth a model request between two hourly runs: a lab's own launch, limit or outage notice, or a wide story."""
    if is_official_reset_notice(item) or is_official_launch_post(item) or item.kind in {"status", "model", "macro"}:
        return True
    if item.role in {"official", "bench"} or (item.verified and not item.role):
        return has_hard_facts(clean_title(item.title)) or bool(RULE_EVENT.search(item.title))
    return len(corroboration.get(item, ())) >= WIDE_COVERAGE


def _can_wait(
    items: list[Candidate], corroboration: dict[Candidate, list[str]], memory: NewsMemory, last_run: str, now: datetime,
) -> bool:
    try:
        gap = (now - datetime.fromisoformat(last_run)).total_seconds() / 60
    except ValueError:
        return False
    if not 0 <= gap < MID_HOUR_MINUTES or not memory.sent_since(now.replace(minute=0, second=0, microsecond=0)):
        return False  # an hour that has sent nothing yet always gets the full treatment
    return not any(_urgent(item, corroboration) for item in items)


def review(
    news: list[Candidate],
    memory: NewsMemory,
    config: EditorConfig,
    now: datetime,
    *,
    already_sent: Callable[[Candidate], bool] | None = None,
) -> tuple[EditorResult, list[Candidate]]:
    """Score fresh headlines. Returns the result and the items shown to the model."""
    last_run = memory.get_meta("last_review_at")
    window = config.window_hours
    if last_run:
        try:
            gap = (now - datetime.fromisoformat(last_run)).total_seconds() / 3600
            window = min(max(window, gap + 1), config.max_window_hours)
        except ValueError:
            pass
    collapsed: list[Candidate] = []
    rejected: list[Candidate] = []
    possible_updates: dict[Candidate, tuple[int, list[str]]] = {}
    corroboration: dict[Candidate, list[str]] = {}
    fused_summaries: dict[Candidate, str] = {}
    # Always look back as far as max_window_hours. recent_hours is the fresh band; older hard facts
    # keep reserved seats so they are not crowded out of the 90 lines the model sees.
    lookback = max(window, config.max_window_hours)
    items = fresh_candidates(news, memory, now, lookback, already_sent=already_sent, collapsed=collapsed,
                             rejected=rejected, possible_updates=possible_updates, recent_hours=window,
                             corroboration=corroboration, fused_summaries=fused_summaries)
    result = EditorResult(considered=len(items), judged=items + collapsed + rejected)
    if items and last_run and _can_wait(items, corroboration, memory, last_run, now):
        # A mid-hour check: nothing here is urgent, so leave it all for the next full run and save the model request.
        result.judged, result.note, result.waiting = [], "mid-hour check, nothing urgent", True
        return result, items
    if not items:
        result.note = "no fresh headlines"
        _apply_hourly_fill(result, news, memory, config, now, already_sent)
        return result, items
    sent = memory.recent(now, PROMPT_SENT_HOURS)
    room = max(0, config.max_per_day - memory.sent_count(now))
    sent_this_hour = memory.sent_since(now.replace(minute=0, second=0, microsecond=0))
    if not config.token:
        result.picks = _keep_official_resets(
            items, _fallback_picks(items, sent, config, room, now, memory, sent_this_hour=sent_this_hour),
            sent, config, room, sent_this_hour, WIRE_FLOOR_SCORE,
        )
        return result, items
    def recently_failed(model: str) -> bool:
        stamp = memory.get_meta(f"model_failed:{model}")
        try:
            return bool(stamp) and now - datetime.fromisoformat(stamp) < timedelta(hours=MODEL_FAILURE_COOLDOWN_HOURS)
        except ValueError:
            return False

    candidates_models = set(config.models)
    skip = frozenset(m for m in candidates_models | set(_known_failed(memory)) if recently_failed(m))
    try:
        model, reply = ask_model(
            config,
            SYSTEM_PROMPT,
            build_user_prompt(
                items, sent, now, possible_updates,
                corroboration=corroboration, fused_summaries=fused_summaries,
            ),
            skip=skip,
            on_failure=lambda name: memory.set_meta(f"model_failed:{name}", now.isoformat()),
        )
    except ModelUnavailable as error:
        # Only clear-cut big news goes out while the model is down.
        result.fallback = True
        result.note = str(error)
        result.picks = _keep_official_resets(
            items, _fallback_picks(items, sent, config, room, now, memory, sent_this_hour=sent_this_hour),
            sent, config, room, sent_this_hour, WIRE_FLOOR_SCORE,
        )
        return result, items
    memory.delete_meta(f"model_failed:{model}")
    result.model = model
    if isinstance(reply.get("picks"), list):
        result.raw = reply["picks"]
    base_min_score = config.min_score
    config_before_penalty = config
    floor_score = WIRE_FLOOR_SCORE
    is_lite = bool(_SMALL_MODEL.search(model))
    if is_lite:
        # A smaller fallback model is looser with the rubric, so it must score one point higher
        # and does not get the quiet-hour floor; held 7s/8s stay unscreened for full Flash next poll.
        config = replace(config, min_score=min(10, config.min_score + 1))
        floor_score = config.min_score
    eligible: list[Pick] = []
    result.picks = choose(
        reply, items, sent, config, room, now,
        sent_this_hour=sent_this_hour, floor_score=floor_score, eligible_out=eligible,
        fused_summaries=fused_summaries, corroboration=corroboration,
    )
    kept_ids = {id(pick.candidate) for pick in result.picks}
    # Stories that cleared the bar but lost the hourly or daily cap stay eligible next poll.
    held_ids = {id(pick.candidate) for pick in eligible if id(pick.candidate) not in kept_ids}
    if is_lite and result.raw:
        # Keep items a lite model scored at the wire floor or normal bar but held back for the +1 penalty.
        by_id = {f"N{index}": item for index, item in enumerate(items, 1)}
        for entry in result.raw:
            if not isinstance(entry, dict):
                continue
            cand = by_id.get(str(entry.get("id", "")).strip().upper())
            try:
                sc = int(float(entry.get("score", 0)))
            except (TypeError, ValueError, OverflowError):
                continue
            if cand is not None and WIRE_FLOOR_SCORE <= sc < config.min_score and (
                sc >= base_min_score or has_hard_facts(clean_title(cand.title)) or bool(RULE_EVENT.search(clean_title(cand.title)))
            ):
                held_ids.add(id(cand))
    lite_held = set(held_ids)
    result.picks = _keep_official_resets(
        items, result.picks, sent, config, room, sent_this_hour, floor_score, eligible,
    )
    if is_lite and not result.picks and not sent_this_hour and room > 0:
        # Its best 8 may still carry an empty hour: judged and written up beats a raw filler headline.
        result.picks = choose(
            reply, items, sent, config_before_penalty, room, now,
            sent_this_hour=sent_this_hour, floor_score=base_min_score, fused_summaries=fused_summaries,
            corroboration=corroboration,
        )[:1]
    kept_ids = {id(pick.candidate) for pick in result.picks}
    held_ids = lite_held | {id(pick.candidate) for pick in eligible if id(pick.candidate) not in kept_ids}
    if held_ids:
        result.judged = [item for item in result.judged if id(item) not in held_ids]
    result.reserve_fits = lambda pick, kept: reserve_fits(pick, sent_this_hour + kept, config, room)
    result.reserves = sorted(
        {id(p.candidate): p for p in eligible if id(p.candidate) not in kept_ids}.values(),
        key=lambda p: p.score, reverse=True,
    )
    _apply_hourly_fill(result, news, memory, config, now, already_sent)
    return result, items
