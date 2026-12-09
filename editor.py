"""News editor: choose the few tech and finance stories that deserve a phone alert.

Each poll hands the editor every fresh headline. The editor

1. drops headlines it has already judged or sent (it remembers real headlines for 14 days),
2. asks a language model on GitHub Models (free with the workflow's own token) to score
   what is left against a strict "important, concrete, tech or finance" bar, and to say
   whether a story is the same event as something already sent,
3. sends only high scorers, with no daily quota to fill, and records them.

If the model cannot be reached, a conservative rule fallback sends only critical rule
matches, so an outage never turns into a flood of weak alerts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
from typing import Callable, Iterable

import requests

from models import Alert, Candidate


LOG = logging.getLogger("phone-alert-bot.editor")

MODELS_URL = "https://models.github.ai/inference/chat/completions"
CATALOG_URL = "https://models.github.ai/catalog/models"
DEFAULT_MODELS = (
    "openai/gpt-4.1",
    "openai/gpt-4o",
    "openai/gpt-4.1-mini",
    "openai/gpt-4o-mini",
)
SENT_MEMORY_DAYS = 14
SCREENED_MEMORY_DAYS = 4
PROMPT_SENT_HOURS = 72
MAX_PROMPT_ITEMS = 90
MAX_PROMPT_SENT = 40
CATEGORIES = (
    "AI", "Chips", "Memory", "Big Tech", "Deal", "Earnings", "Funding",
    "Macro", "Markets", "Regulation", "Security",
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
class EditorConfig:
    enabled: bool = True
    token: str = field(default="", repr=False)
    models: tuple[str, ...] = DEFAULT_MODELS
    min_score: int = 8
    max_per_run: int = 3
    max_per_day: int = 12
    window_hours: float = 3.0
    max_window_hours: float = 12.0
    timeout: float = 60.0

    @classmethod
    def from_env(cls) -> "EditorConfig":
        def number(name: str, default, low, high, kind=int):
            raw = os.getenv(name, "").strip()
            try:
                value = kind(raw) if raw else default
            except ValueError:
                return default
            return min(max(value, low), high)

        models = tuple(m.strip() for m in os.getenv("EDITOR_MODELS", "").split(",") if m.strip())
        return cls(
            enabled=os.getenv("EDITOR_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"},
            token=(os.getenv("MODELS_TOKEN") or os.getenv("GITHUB_TOKEN") or "").strip(),
            models=models or DEFAULT_MODELS,
            min_score=number("EDITOR_MIN_SCORE", 8, 5, 10),
            max_per_run=number("EDITOR_MAX_PER_RUN", 3, 1, 10),
            max_per_day=number("EDITOR_MAX_PER_DAY", 12, 1, 50),
        )


# ---------------------------------------------------------------------------
# Text helpers


def clean_title(title: str) -> str:
    title = " ".join((title or "").split())
    stripped = PUBLISHER_SUFFIX.sub("", title)
    return stripped if len(stripped) >= 20 else title


def title_tokens(text: str) -> frozenset[str]:
    words = WORD.findall(clean_title(text).lower().replace("’", "'"))
    return frozenset(w.strip(".") for w in words if len(w.strip(".")) >= 3 and w.strip(".") not in STOPWORDS)


def similar(left: frozenset[str], right: frozenset[str]) -> bool:
    if not left or not right:
        return False
    shared = len(left & right)
    if shared < 3:
        return False
    if shared / len(left | right) >= 0.5:
        return True
    return shared >= 4 and shared / min(len(left), len(right)) >= 0.75


def _hash(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def url_key(url: str) -> str:
    url = (url or "").strip()
    url = re.sub(r"[?#].*$", "", url).rstrip("/").lower()
    url = re.sub(r"^https?://(www\.)?", "", url)
    return _hash("u:" + url)


def title_key(title: str) -> str:
    return _hash("t:" + " ".join(sorted(title_tokens(title))))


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
        since = int((now - timedelta(hours=hours)).timestamp())
        return self.db.execute(
            "SELECT COUNT(*) FROM editor_sent WHERE sent_at >= ? AND status IN ('sent', 'uncertain', 'sending')",
            (since,),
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


def seed_from_ntfy(memory: NewsMemory, topic_url: str, token: str, now: datetime, timeout: float = 15) -> int:
    """Read the topic's cached messages (no notification is sent) so a fresh memory knows recent alerts."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        response = requests.get(topic_url.rstrip("/") + "/json", params={"poll": "1", "since": "48h"},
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
        if body.startswith("[TEST]") or "test" in (message.get("tags") or []):
            continue
        entity = str(message.get("title") or "").split("·")[0].strip()
        stamp = message.get("time")
        sent_at = datetime.fromtimestamp(stamp, timezone.utc) if isinstance(stamp, (int, float)) else now
        memory.seed(body, entity, str(message.get("click") or ""), sent_at)
        seeded += 1
    return seeded


# ---------------------------------------------------------------------------
# Picking fresh candidates


def candidate_keys(candidate: Candidate) -> tuple[str, str]:
    return url_key(candidate.url), title_key(candidate.title)


def fresh_candidates(
    news: list[Candidate],
    memory: NewsMemory,
    now: datetime,
    window_hours: float,
    *,
    already_sent: Callable[[Candidate], bool] | None = None,
) -> list[Candidate]:
    """New headlines inside the window, minus ones judged or sent before, one per near-identical title."""
    since = now - timedelta(hours=window_hours)
    sent = memory.recent(now, PROMPT_SENT_HOURS)
    picked: list[tuple[Candidate, frozenset[str]]] = []
    for candidate in sorted(news, key=lambda c: c.published_at or since, reverse=True):
        if candidate.published_at is None or not (since <= candidate.published_at <= now + timedelta(minutes=10)):
            continue
        title = clean_title(candidate.title)
        if len(title) < 20:
            continue
        if memory.knows(*candidate_keys(candidate)):
            continue
        if already_sent and already_sent(candidate):
            continue
        tokens = title_tokens(title)
        if any(similar(tokens, story.tokens) for story in sent):
            # Same wording as a sent story; a real follow-up will carry new words.
            continue
        if any(similar(tokens, other) for _, other in picked):
            continue
        picked.append((candidate, tokens))
        if len(picked) >= MAX_PROMPT_ITEMS:
            break
    return [candidate for candidate, _ in picked]


# ---------------------------------------------------------------------------
# GitHub Models


class ModelUnavailable(RuntimeError):
    pass


SYSTEM_PROMPT = f"""You are the news editor for one reader's phone alerts. The reader is a finance student and
investor who follows global technology and financial markets. He wants ONLY important, concrete tech or
finance news: a handful of alerts on a busy day, none on a quiet one. Missing a minor story is fine.
Sending a weak, vague or repeated story is a failure.

What he follows most:
- AI labs and models: OpenAI, Anthropic, Google DeepMind/Gemini, xAI, Meta AI, DeepSeek, Alibaba/Qwen,
  Moonshot, Zhipu, Thinking Machines Lab, Microsoft AI.
- Chips and memory: Nvidia, AMD, Intel, TSMC, Broadcom, Micron, SK Hynix, Samsung, SanDisk, Western Digital,
  ASML; DRAM / NAND / HBM price moves; export controls on chips.
- Big Tech: Microsoft, Alphabet/Google, Amazon, Meta, Apple, Alibaba, Tesla.
- Macro and markets: Fed / ECB / RBI rate decisions, US CPI / PCE / jobs prints, large market moves,
  major IPOs, large M&A, big bank or fund events.
- Regulation, antitrust, court rulings and government action that hit tech or finance; major cyberattacks.

Score each item 1-10:
- 10: market-moving or industry-defining and already happened. Fed decision, CPI print, flagship model launch
  from a top lab, $20B+ deal, sweeping ban or export control, megacap earnings shock.
- 8-9: important and concrete. A real product or model launch, a $1B+ deal or funding round, earnings of a
  followed company, a court ruling or regulator action, large layoffs, a major breach or outage, official
  memory-price moves.
- 6-7: real but minor or niche news.
- 1-5: everything else, including previews ("ahead of", "awaits", "what to expect", "eyes"), daily market
  wraps and "stocks rise/fall" pieces unless the move is extreme, opinion, analysis, interviews, podcasts,
  videos, executives talking without news, rumours, leaks, forecasts and predictions (including AI-tracker
  "forecast" posts), analyst notes and price targets, listicles, how-tos, lifestyle, sport, local politics,
  and companies outside tech and finance.

Rules:
- Only score what the item itself says happened. Do not invent facts or numbers.
- Several items about one event: pick only the most informative one.
- ALREADY SENT lists alerts the reader already got. If an item is about the same event, set "sent_id" to
  that id. Set "update": true only when the item adds a materially new fact (the deal closed or was
  blocked, the ruling came out, actual numbers were released, a launch followed an announcement).
  Reactions, analysis and re-reports of a sent event are not updates; leave them out.

Write for a phone lock screen:
- "headline": plain English, at most 100 characters, says what happened, with the key name and number.
  No publisher names, no clickbait, no emojis.
- "why": at most 110 characters, why it matters for markets or the tech industry, without repeating the
  headline.
- "entity": the main company, lab or topic (e.g. "Nvidia", "Fed", "OpenAI").
- "category": one of {", ".join(CATEGORIES)}.

Reply with JSON only:
{{"picks": [{{"id": "N3", "score": 9, "entity": "...", "category": "...", "headline": "...", "why": "...",
"sent_id": null, "update": false}}]}}
List only items scoring 7 or more, best first, at most 8. Use {{"picks": []}} when nothing qualifies."""


def build_user_prompt(items: list[Candidate], sent: list[SentStory], now: datetime) -> str:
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
        summary = " ".join((item.summary or "").split())
        extra = ""
        if summary and not similar(title_tokens(summary[:200]), title_tokens(title)):
            extra = f" | {summary[:160]}"
        lines.append(f"N{index} [{item.source[:40]}] {title}{extra}")
    return "\n".join(lines)


def _available_models(token: str, timeout: float) -> set[str] | None:
    try:
        response = requests.get(
            CATALOG_URL, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"}, timeout=timeout
        )
        if response.status_code != 200:
            return None
        return {str(m.get("id")) for m in response.json() if isinstance(m, dict)}
    except (requests.RequestException, ValueError):
        return None


def ask_model(config: EditorConfig, system: str, user: str) -> tuple[str, dict]:
    if not config.token:
        raise ModelUnavailable("no GitHub Models token")
    available = _available_models(config.token, 15)
    models = [m for m in config.models if available is None or m in available] or list(config.models)
    last_error = "no model tried"
    for model in models:
        try:
            response = requests.post(
                MODELS_URL,
                headers={
                    "Authorization": f"Bearer {config.token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                json={
                    "model": model,
                    "temperature": 0.1,
                    "max_tokens": 1800,
                    "response_format": {"type": "json_object"},
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                },
                timeout=config.timeout,
            )
        except requests.RequestException as error:
            last_error = f"{model}: {type(error).__name__}"
            LOG.warning("Editor model %s unreachable (%s).", model, type(error).__name__)
            continue
        if response.status_code != 200:
            last_error = f"{model}: HTTP {response.status_code}"
            LOG.warning("Editor model %s returned HTTP %d.", model, response.status_code)
            continue
        try:
            content = response.json()["choices"][0]["message"]["content"]
            return model, parse_json(content)
        except (KeyError, IndexError, TypeError, ValueError) as error:
            last_error = f"{model}: bad reply ({type(error).__name__})"
            LOG.warning("Editor model %s gave an unreadable reply.", model)
    raise ModelUnavailable(last_error)


def parse_json(content: str) -> dict:
    content = (content or "").strip()
    fenced = re.search(r"\{.*\}", content, re.S)
    data = json.loads(fenced.group(0) if fenced else content)
    if not isinstance(data, dict):
        raise ValueError("reply is not an object")
    return data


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


def _short(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split()).strip(" -–—|")
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(",;:")
    return cut + "…"


def choose(
    reply: dict,
    items: list[Candidate],
    sent: list[SentStory],
    config: EditorConfig,
    room_today: int,
) -> list[Pick]:
    by_id = {f"N{index}": item for index, item in enumerate(items, 1)}
    sent_ids = {f"S{story.row_id}" for story in sent}
    picks: list[Pick] = []
    raw = reply.get("picks") if isinstance(reply, dict) else None
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, dict):
            continue
        candidate = by_id.get(str(entry.get("id", "")).strip().upper())
        try:
            score = int(float(entry.get("score", 0)))
        except (TypeError, ValueError):
            continue
        if candidate is None or score < config.min_score:
            continue
        sent_id = str(entry.get("sent_id") or "").strip().upper()
        update = bool(entry.get("update")) and sent_id in sent_ids
        if sent_id in sent_ids and not update:
            continue
        headline = _short(entry.get("headline") or clean_title(candidate.title), 110)
        if len(headline) < 15:
            headline = _short(clean_title(candidate.title), 110)
        tokens = title_tokens(headline) | title_tokens(candidate.title)
        if not update and any(similar(tokens, story.tokens) for story in sent):
            continue
        if any(similar(tokens, title_tokens(p.headline) | title_tokens(p.candidate.title)) for p in picks):
            continue
        category = str(entry.get("category") or "").strip()
        category = next((c for c in CATEGORIES if c.lower() == category.lower()), "News")
        picks.append(Pick(
            candidate=candidate,
            score=min(score, 10),
            entity=_short(entry.get("entity") or candidate.entity or category, 40),
            category=category,
            headline=("Update: " + headline) if update and not headline.lower().startswith("update") else headline,
            why=_short(entry.get("why"), 120),
            update=update,
        ))
    picks.sort(key=lambda p: p.score, reverse=True)
    limit = max(0, min(config.max_per_run, room_today))
    # A 10 (Fed decision, CPI print, flagship launch) still goes out when the day is full.
    kept = picks[:limit]
    kept += [p for p in picks[limit:] if p.score >= 10][: max(0, config.max_per_run - len(kept))]
    return kept


def to_alert(pick: Pick, url: str) -> Alert:
    line = pick.headline.rstrip(".")
    if pick.why:
        line = f"{line}. {pick.why}"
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


@dataclass
class EditorResult:
    model: str = ""
    considered: int = 0
    picks: list[Pick] = field(default_factory=list)
    fallback: bool = False
    note: str = ""
    raw: list = field(default_factory=list)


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
    items = fresh_candidates(news, memory, now, window, already_sent=already_sent)
    result = EditorResult(considered=len(items))
    if not items:
        result.note = "no fresh headlines"
        return result, items
    sent = memory.recent(now, PROMPT_SENT_HOURS)
    room = max(0, config.max_per_day - memory.sent_count(now))
    try:
        model, reply = ask_model(config, SYSTEM_PROMPT, build_user_prompt(items, sent, now))
    except ModelUnavailable as error:
        result.fallback = True
        result.note = str(error)
        return result, items
    result.model = model
    if isinstance(reply.get("picks"), list):
        result.raw = reply["picks"]
    result.picks = choose(reply, items, sent, config, room)
    return result, items
