from __future__ import annotations

from email.header import Header
from hashlib import sha256
from datetime import datetime, timezone
from ipaddress import ip_address
import json
import logging
import re
import sqlite3
from time import sleep, time
from typing import TYPE_CHECKING
from unicodedata import category
from urllib.parse import urlsplit, urlunsplit

import requests

from config import (
    AI_TRACKER_ACCOUNTS,
    BRAND_SOCIAL_ACCOUNTS,
    CHANNELS,
    ConfigurationError,
    SPEAKER_LABELS,
)
from state import AlertState, NtfyLimitError, TelegramLimitError, WhatsAppLimitError

if TYPE_CHECKING:
    from config import Settings
    from models import Alert


LOG = logging.getLogger("phone-alerts")
NTFY_HEADLINE_MAX_CHARS = 180
NTFY_BODY_MAX_CHARS = 380
NTFY_SH_DAILY_LIMIT = 250


WHATSAPP_ERRORS = {
    190: "WhatsApp access token expired or was rejected. Update it in the bot settings.",
    131021: "WhatsApp needs separate sender and recipient phone numbers.",
    131026: "WhatsApp could not deliver. Check the recipient number and its test registration.",
    131042: "WhatsApp refused this send due to the account's billing eligibility or free allowance.",
    131047: "WhatsApp's 24-hour window is closed. Reply to the sender from the recipient's phone.",
}


class DeliveryError(RuntimeError):
    """Indicates whether a failed attempt might already have been accepted."""

    def __init__(self, message: str, *, uncertain: bool, per_alert: bool = False) -> None:
        super().__init__(message)
        self.uncertain = uncertain
        self.per_alert = per_alert


class DeliveryDeferred(DeliveryError):
    """A local notification limit prevented a send."""


def _one_line(value: str, limit: int) -> str:
    line = " ".join(value.split())
    if len(line) > limit:
        return line[: limit - 1].rstrip() + "…"
    return line


def _source_url(value: str) -> str:
    try:
        url = urlsplit(value)
        if (
            url.scheme in {"http", "https"}
            and url.hostname
            and url.username is None
            and not any(character.isspace() or ord(character) < 32 for character in value)
        ):
            host = url.hostname.encode("idna").decode("ascii")
            if ":" in host:
                host = f"[{host}]"
            port = url.port
            netloc = f"{host}:{port}" if port is not None else host
            rebuilt = urlunsplit((url.scheme, netloc, url.path, url.query, url.fragment))
            quoted = requests.utils.requote_uri(rebuilt)
            quoted.encode("ascii")
            return quoted
    except (ValueError, UnicodeError, requests.exceptions.RequestException):
        pass
    return ""


def _heading(alert: Alert) -> str:
    icon = "🚨" if alert.urgency.upper() == "CRITICAL" else "⚡"
    return _one_line(f"{icon} {alert.urgency.upper()} [{alert.category}] | {alert.entity}", 180)


_NTFY_CATEGORY_TAGS = {
    "AI LEAK": "detective",
    "CONTROVERSY": "warning",
    "AI OUTAGE": "warning",
    "AI RELEASE": "robot",
    "AI ACCESS": "robot",
    "AI RESEARCH": "robot",
    "DEAL / M&A": "moneybag",
    "FUNDING": "moneybag",
    "AI PRICING": "moneybag",
    "EARNINGS": "chart_with_upwards_trend",
    "EARNINGS REMINDER": "chart_with_upwards_trend",
    "REGULATORY": "scales",
    "SEC ACTION": "scales",
    "FED RATE": "bank",
    "US INFLATION": "bank",
}


_QUIET_HOURS_RE = re.compile(r"^\s*(\d{2}):(\d{2})\s*-\s*(\d{2}):(\d{2})\s*$")


def _in_quiet_hours(window: str, now: datetime | None = None) -> bool:
    """Return True when *now* (UTC) falls inside a 'HH:MM-HH:MM' quiet window."""
    if not isinstance(window, str) or not window.strip():
        return False
    match = _QUIET_HOURS_RE.match(window)
    if not match:
        return False
    start_hour, start_minute, end_hour, end_minute = (int(part) for part in match.groups())
    if not (0 <= start_hour <= 23 and 0 <= start_minute <= 59 and 0 <= end_hour <= 23 and 0 <= end_minute <= 59):
        return False
    start_total = start_hour * 60 + start_minute
    end_total = end_hour * 60 + end_minute
    if start_total == end_total:
        return False
    if now is None:
        current = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        current = now.replace(tzinfo=timezone.utc)
    else:
        current = now.astimezone(timezone.utc)
    current_total = current.hour * 60 + current.minute
    if start_total < end_total:
        return start_total <= current_total < end_total
    return current_total >= start_total or current_total < end_total


def _ntfy_tags(alert: Alert) -> str:
    if alert.urgency.upper() == "CRITICAL":
        return "rotating_light"
    return _NTFY_CATEGORY_TAGS.get(alert.category.upper(), "zap")


def _ntfy_title(alert: Alert) -> str:
    return _one_line(f"{alert.entity} · {alert.category}", 180)


_NTFY_URL_RE = re.compile(r"(?i)\b(?:https?://|www\.)\S+")
_RAW_AT_HANDLE_PREFIX_RE = re.compile(r"^@([A-Za-z0-9_]{1,15}):\s*")
_KNOWN_SPEAKER_LABEL_RE = re.compile(
    r"^("
    + "|".join(re.escape(label) for label in sorted(set(SPEAKER_LABELS.values()), key=len, reverse=True))
    + r")(?:\s*\([^)]{1,30}\))?:\s*",
    re.I,
)
_NTFY_SPEAKER_PREFIX_RE = re.compile(
    r"^(?:@[A-Za-z0-9_]{1,15}|(?:"
    + "|".join(re.escape(label) for label in sorted(set(SPEAKER_LABELS.values()), key=len, reverse=True))
    + r")(?:\s*\([^)]{1,30}\))?):\s*",
    re.I,
)
_NTFY_HN_PREFIX_RE = re.compile(r"(?i)^hacker\s+news(?:\s*\(\d+\s+points?\))?\.?\s*")
_NTFY_WP_TAIL_RE = re.compile(r"(?i)\bthe\s+post\b.*?\bappeared\s+first\s+on\b.*$")
_NTFY_TRAILING_NOISE_RE = re.compile(
    r"(?i)(?:\s*(?:\[\.{3}\]|\[…\]|\b(?:read\s+more|continue\s+reading|more)\s*(?:\.{3}|…)))+\s*$"
)
_MD_LINE_QUOTE_RE = re.compile(r"(?m)^\s*(?:>\s*)+(?=[A-Za-z\"'“‘(\[])|^\s*>\s*$")
_MD_INLINE_QUOTE_RE = re.compile(r'(?<=[.!?:"”’)\]])\s+(?:>\s*)+(?=[A-Za-z"\'“‘(\[])')
_CONVERSATIONAL_LEAD_IN_RE = re.compile(
    r"^(?:"
    r"just\s+to\s+make\s+clear\s+what\s+happened(?:\s+here)?\s*[:,\-–—]\s*|"
    r"just\s+to\s+be\s+clear(?:\s+here)?\s*[:,\-–—]\s*|"
    r"just\s+to\s+clarify(?:\s+what\s+happened(?:\s+here)?)?\s*[:,\-–—]\s*|"
    r"to\s+clarify(?:\s+what\s+happened(?:\s+here)?)?\s*[:,\-–—]\s*|"
    r"(?:(?:quick|short|small|an)\s+)?update\s+on\s+this\s*[:\-–—]\s*|"
    r"(?:quick|short|small)\s+(?:note|update)\s*[:\-–—]\s*|"
    r"(?:psa|thread|mini[- ]thread|update|note|fwiw|icymi|tl;?dr|heads\s+up|reminder)\s*[:\-–—]\s*"
    r")",
    re.I,
)
_RE_QUOTE_AT_HANDLE_RE = re.compile(r"\(Re\s+@([A-Za-z0-9_]{1,15}):\s*", re.I)
_RE_QUOTE_PREFIX_RE = re.compile(r"^(\(Re(?:\s+[^:()]{1,40})?:\s*)(.*)$", re.I)
_NTFY_FLUFF_RE = re.compile(
    r"(?:"
    r"\bwill\s+continue\s+to\b|"
    r"\bhope\s+(?:the|this)\s+clarification\b|"
    r"\bclears?\s+up\s+the\s+narrative\b|"
    r"\btake\s+(?:these|such)\s+cases\s+(?:very\s+)?seriously\b|"
    r"\bstay\s+tuned\b|"
    r"\b(?:excited|thrilled|proud|delighted|stoked|pumped)\s+to\b|"
    r"\b(?:has|have)\s+joined\s+the\s+.{1,40}\bfamily\b|"
    r"\bwelcome\s+to\s+the\s+.{1,40}\bfamily\b|"
    r"\b(?:read|learn|find\s+out|see)\s+more\b(?:\s+(?:here|below|at|in\s+our|on\s+our|about))?|"
    r"\bclick\s+here\b|"
    r"\bfor\s+more\s+(?:details|information|info)\b|"
    r"\bearlier\s+this\s+month\b.{0,60}\bteasers?\b|"
    r"\b(?:subscribe|sign\s+up)\s+(?:to|for|now|today)\b|"
    r"\bfollow\s+us\b|"
    r"\bthank(?:s|\s+you)\s+(?:to\s+everyone|for\s+(?:your\s+patience|reading|watching|listening|joining|supporting))\b|"
    r"\bcan['’]?t\s+wait\s+(?:for\s+you|to\s+see|to\s+hear)\b|"
    r"\blet\s+us\s+know\s+what\s+you\s+think\b|"
    r"\bcheck\s+(?:it\s+out|out\s+(?:our|the)\s+(?:blog|post|docs|link|thread))\b|"
    r"\bmore\s+(?:details|updates|info)\s+(?:coming\s+)?soon\b|"
    r"\bwe['’]?ll\s+share\s+more\s+soon\b|"
    r"\bdid(?:n['’]?t|\s+not)\s+expect\s+(?:so\s+many|this\s+many|this\s+to)\b"
    r")",
    re.I,
)
_DETAIL_NUMBER_RE = re.compile(
    r"(?:"
    r"\$\d[\d,.]*\s*(?:[bmk]|billion|million|trillion)?\b|"
    r"\b\d+(?:\.\d+)?%|"
    r"\b\d+(?:\.\d+)?[x×]\b|"
    r"\b\d[\d,.]*\s*(?:billion|million|trillion|thousand|percent|bps|basis\s+points|"
    r"users|customers|developers|sessions|tokens|requests|days|hours|months|years|weeks|"
    r"gb|tb|mw|gw|nm|nodes|gpus|chips|parameters|layers|seats)\b"
    r")",
    re.I,
)
_DETAIL_CAUSAL_RE = re.compile(
    r"\b(?:"
    r"because|due\s+to|caused\s+by|means|found|allows?|enables?|causes?|"
    r"doubles?|triples?|halves?|cuts?|reduces?|increases?|raises?|lowers?|"
    r"expands?|blocks?|bans?|unbanned|restored|fixes?|resolves?|breaks?|consumes?|charges?|drains?|billed|billing|counts?|"
    r"instead\s+of|rather\s+than|after|before|while|unlike|targeting|affecting|impacting|"
    r"requires?|limits?|resets?|shifts?|switches?|pairs?|uses?|runs?|delivers?|"
    r"beats?|outperforms?|urged|accused|accusing|filed|alleged|alleging|denied|confirmed|disclosed|reported|shows?|reveals?|flags?|"
    r"released|launched|shipped|added|introduced|announced|supports?|sharing|in\s+the\s+works|tells?|gives?|strengthens?"
    r")\b",
    re.I,
)
_DETAIL_IMPACT_NOUN_RE = re.compile(
    r"\b(?:"
    r"users|developers|customers|teams|sessions|accounts?|enterprises|plans|subscribers|"
    r"models?|chips?|servers?|clusters?|benchmarks?|guardrails?|quotas?|pricing|limits?|"
    r"revenue|profit|margin|valuation|shares|tariffs?|exports?|safety|bug|regression|outage|"
    r"lawsuit|complaint|filing|study|audit|evaluation|research|non-commercial|license|access|"
    r"memory|bandwidth|throughput|speed|inference|"
    r"training|checkpoint|checkpoints|budget|api|support|configs?|workspaces?|reasoning|synthesis"
    r")\b",
    re.I,
)
_DETAIL_HYPE_RE = re.compile(
    r"\b(?:"
    r"game[- ]changer|revolutionary|incredible|amazing|awesome|historic|unprecedented|"
    r"huge\s+milestone|big\s+day|next\s+chapter|new\s+era|journey|vision|mission|community"
    r")\b",
    re.I,
)
_DETAIL_VAGUE_LEDE_RE = re.compile(
    r"\b(?:"
    r"has\s+been\s+trying\s+to\s+address|"
    r"has\s+fired\s+back|"
    r"has\s+found\s+itself\s+at\s+the\s+center\s+of"
    r")\b",
    re.I,
)
_DETAIL_DANGLING_VERB_REF_RE = re.compile(
    r"\b(?:denied|rejected|dismissed|granted|approved|confirmed|overturned|reversed)\s+(?:it|that|this|them)\b",
    re.I,
)
_DETAIL_DANGLING_PRONOUN_START_RE = re.compile(
    r"^(?:he|she|it|that|they)\s+(?:also\s+)?(?:said|added|noted|claimed|denied|rejected|dismissed|argued|told|wrote|found|did|didn['’]?t|was|were|had)\b",
    re.I,
)
_DETAIL_BACKGROUND_TIME_RE = re.compile(
    r"^(?:earlier\s+(?:this|last)\s+year|last\s+year|previously|back\s+in\s+20\d{2}|in\s+20(?:1\d|2[0-5]))\b",
    re.I,
)
_NTFY_ABBREVIATIONS = frozenset({
    "u.s.", "u.k.", "u.n.", "e.u.", "mr.", "mrs.", "ms.", "dr.", "prof.", "sr.", "jr.",
    "inc.", "corp.", "ltd.", "co.", "vs.", "no.", "st.", "jan.", "feb.", "mar.", "apr.",
    "jun.", "jul.", "aug.", "sep.", "sept.", "oct.", "nov.", "dec.", "etc.", "e.g.", "i.e.",
    "approx.", "fig.", "al.",
})
_NTFY_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "over", "under",
    "after", "before", "about", "amid", "says", "said", "will", "would", "could",
    "should", "has", "have", "had", "was", "were", "are", "been", "being", "its",
    "their", "his", "her", "our", "your", "they", "them", "who", "what", "when",
    "where", "why", "how", "more", "most", "new", "now", "out", "off", "all",
    "but", "not", "can", "may", "than", "then", "also", "just", "only", "still",
    "here", "there", "some", "any", "each", "both", "few", "via", "per",
})


def _capitalize_at_boundary(replacement: str, full_text: str, start: int) -> str:
    if not replacement:
        return replacement
    if start == 0 or re.search(r"[.!?]\s+$", full_text[:start]):
        return replacement[0].upper() + replacement[1:]
    return replacement


def _capitalize_sentence_start(text: str) -> str:
    if not text or not text[0].islower():
        return text
    first_token = text.split(None, 1)[0]
    if len(first_token) > 1 and (
        any(ch.isupper() or ch in "._/" for ch in first_token[1:])
        or any(ch.isdigit() for ch in first_token)
    ):
        return text
    return text[0].upper() + text[1:]


def _detach_speaker_prefix(text: str) -> tuple[str, str]:
    raw_match = _RAW_AT_HANDLE_PREFIX_RE.match(text)
    if raw_match:
        handle_key = raw_match.group(1).casefold()
        rest = text[raw_match.end():].strip()
        if handle_key in SPEAKER_LABELS:
            label = SPEAKER_LABELS[handle_key]
            if rest.casefold().startswith(label.casefold()):
                return "", rest
            return f"{label}: ", rest
        if handle_key in BRAND_SOCIAL_ACCOUNTS or handle_key in AI_TRACKER_ACCOUNTS:
            return "", rest
        return "", rest
    known_match = _KNOWN_SPEAKER_LABEL_RE.match(text)
    if known_match:
        return known_match.group(0), text[known_match.end():].strip()
    return "", text


def _replace_bps(match: re.Match[str]) -> str:
    full = match.string
    start = match.start()
    before = full[max(0, start - 10):start]
    if re.search(r"%\s*\(\s*$", before):
        return match.group(0)
    n = int(match.group(1))
    return f"{n / 100:.2f}% ({n} bps)"


def _replace_13f(match: re.Match[str]) -> str:
    full = match.string
    before = full[max(0, match.start() - 25):match.start()]
    after = full[match.end():min(len(full), match.end() + 20)]
    if re.search(r"\bfilings?\s*\(?\s*$", before, re.I) or re.match(r"^\s*\)?\s*\bfilings?\b", after, re.I):
        return match.group(0)
    return _capitalize_at_boundary("quarterly portfolio filing (13F)", full, match.start())


def _plain_english(text: str) -> str:
    """Translate insider jargon, strip tweet filler lead-ins, and remove Markdown quote clutter."""
    if not isinstance(text, str) or not text.strip():
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _MD_LINE_QUOTE_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split())
    cleaned = _MD_INLINE_QUOTE_RE.sub(" ", cleaned)
    if not cleaned:
        return ""

    speaker_prefix, body = _detach_speaker_prefix(cleaned)
    body = re.sub(r"^(?:>\s*)+(?=[A-Za-z\"'“‘(\[])", "", body).strip()

    # Replace raw @handles inside parenthetical quote attributions "(Re @handle: ...)" cleanly.
    body = _RE_QUOTE_AT_HANDLE_RE.sub(
        lambda m: (
            f"(Re {SPEAKER_LABELS[m.group(1).casefold()]}: "
            if m.group(1).casefold() in SPEAKER_LABELS
            else "(Re: "
        ),
        body,
    )
    quote_prefix = ""
    quote_match = _RE_QUOTE_PREFIX_RE.match(body)
    if quote_match:
        quote_prefix = quote_match.group(1)
        body = quote_match.group(2).strip()

    for _ in range(2):
        lead_match = _CONVERSATIONAL_LEAD_IN_RE.match(body)
        if not lead_match:
            break
        remainder = body[lead_match.end():].strip()
        if len(remainder) >= 15:
            body = remainder
        else:
            break

    # Deterministic, idempotent, word-boundary-safe jargon translations.
    body = re.sub(
        r"\b(?:test\s+)?ckpts\b",
        lambda m: _capitalize_at_boundary("test checkpoints", m.string, m.start()),
        body,
        flags=re.I,
    )
    body = re.sub(
        r"\b(?:test\s+)?ckpt\b",
        lambda m: _capitalize_at_boundary("test checkpoint", m.string, m.start()),
        body,
        flags=re.I,
    )
    body = re.sub(
        r"\bJV\s+of\s+(\d+)\b",
        lambda m: f"{_capitalize_at_boundary('thinking budget', m.string, m.start())} of {m.group(1)}",
        body,
    )
    body = re.sub(
        r"\bxhigh(?:\s+mode)?\b",
        lambda m: _capitalize_at_boundary("max-effort mode", m.string, m.start()),
        body,
        flags=re.I,
    )
    body = re.sub(
        r"\bSOTA\b",
        lambda m: _capitalize_at_boundary("state-of-the-art", m.string, m.start()),
        body,
    )
    body = re.sub(
        r"\bYoY\b",
        lambda m: _capitalize_at_boundary("year-over-year", m.string, m.start()),
        body,
        flags=re.I,
    )
    body = re.sub(
        r"\bMoM\b",
        lambda m: _capitalize_at_boundary("month-over-month", m.string, m.start()),
        body,
    )
    body = re.sub(
        r"\bQoQ\b",
        lambda m: _capitalize_at_boundary("quarter-over-quarter", m.string, m.start()),
        body,
        flags=re.I,
    )
    body = re.sub(r"\b(\d+)\s*bps\b", _replace_bps, body, flags=re.I)
    body = re.sub(
        r"(?<!\d)(?<!\d\s)\bbps\b",
        lambda m: _capitalize_at_boundary("basis points", m.string, m.start()),
        body,
        flags=re.I,
    )
    body = re.sub(r"\b(?:Form\s+)?13F\b", _replace_13f, body, flags=re.I)
    body = re.sub(r"\bgenerally\s+available\s*\(\s*GA\s*\)", "generally available", body)
    body = re.sub(
        r"(?<!,\s)\bGA\b(?!\s+\d{5})",
        lambda m: (
            m.group(0)
            if re.search(r"\bgenerally\s+available\s*\(?\s*$", m.string[max(0, m.start() - 28):m.start()], re.I)
            else _capitalize_at_boundary("generally available", m.string, m.start())
        ),
        body,
    )
    if "annual recurring revenue" not in body.casefold():
        body = re.sub(
            r"\bARR\b",
            lambda m: _capitalize_at_boundary("annual recurring revenue (ARR)", m.string, m.start()),
            body,
            count=1,
        )
    body = re.sub(
        r"\bcapex\b",
        lambda m: (
            "Capital spending"
            if m.group(0)[0].isupper()
            else _capitalize_at_boundary("capital spending", m.string, m.start())
        ),
        body,
        flags=re.I,
    )
    if "packaging" not in body.casefold():
        body = re.sub(
            r"\bCoWoS\b",
            lambda m: _capitalize_at_boundary("advanced chip packaging (CoWoS)", m.string, m.start()),
            body,
            count=1,
            flags=re.I,
        )
    if "justice department" not in body.casefold():
        body = re.sub(
            r"\b(?:U\.?S\.?\s+)?DOJ\b",
            "US Justice Department",
            body,
            count=1,
        )
    lower_body = body.casefold()
    if "antitrust" not in lower_body and "trade commission" not in lower_body:
        body = re.sub(
            r"\b(?:U\.?S\.?\s+)?FTC\b",
            "US antitrust regulator (FTC)",
            body,
            count=1,
        )
    lower_body = body.casefold()
    if ("antigravity" in lower_body or "agent" in lower_body) and "agent protocol" not in lower_body:
        body = re.sub(
            r"\bACP\b",
            lambda m: _capitalize_at_boundary("agent protocol (ACP)", m.string, m.start()),
            body,
            count=1,
        )

    body = _capitalize_sentence_start(body)
    body = " ".join(body.split()).strip()
    if quote_prefix:
        body = f"{quote_prefix}{body}" if body else ""
    if not body:
        return speaker_prefix.rstrip(": ")
    return f"{speaker_prefix}{body}" if speaker_prefix else body


def _clean_ntfy_headline(value: str) -> str:
    cleaned = _NTFY_URL_RE.sub("", value or "")
    cleaned = _NTFY_TRAILING_NOISE_RE.sub("", cleaned)
    return _plain_english(" ".join(cleaned.split()))


def _clean_ntfy_summary(value: str) -> str:
    cleaned = (value or "").replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _MD_LINE_QUOTE_RE.sub("", cleaned)
    cleaned = _NTFY_URL_RE.sub("", cleaned)
    cleaned = _NTFY_WP_TAIL_RE.sub("", cleaned)
    cleaned = _NTFY_HN_PREFIX_RE.sub("", cleaned)
    cleaned = _NTFY_TRAILING_NOISE_RE.sub("", cleaned)
    cleaned = _MD_INLINE_QUOTE_RE.sub(" ", cleaned)
    return " ".join(cleaned.split()).strip(" -–—|")


def _split_sentences(text: str) -> list[str]:
    if not text or not text.strip():
        return []
    sentences: list[str] = []
    for raw_para in re.split(r"\r?\n+", text):
        normalized = " ".join(raw_para.split())
        if not normalized:
            continue
        start = 0
        for match in re.finditer(r'[.!?]["”’\')]*(?=\s|$)', normalized):
            end = match.end()
            segment = normalized[start:end]
            depth = 0
            for ch in segment:
                if ch == "(":
                    depth += 1
                elif ch == ")" and depth > 0:
                    depth -= 1
            if depth > 0:
                continue
            if end < len(normalized):
                last_token = segment.rsplit(None, 1)[-1].lstrip("\"'([“‘").rstrip("\"'”’)]").casefold()
                if last_token in _NTFY_ABBREVIATIONS or re.fullmatch(r"[a-z]\.", last_token):
                    continue
            piece = segment.strip()
            if piece:
                sentences.append(piece)
            start = end
            while start < len(normalized) and normalized[start].isspace():
                start += 1
        tail = normalized[start:].strip()
        if tail:
            sentences.append(tail)
    return sentences


def _trim_at_boundary(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    sentences = _split_sentences(text)
    if sentences:
        accumulated = ""
        for sentence in sentences:
            candidate = f"{accumulated} {sentence}".strip() if accumulated else sentence
            if len(candidate) <= limit:
                accumulated = candidate
            else:
                break
        if accumulated and len(accumulated) >= min(45, limit // 2):
            return accumulated
    prefix = text[: limit - 1]
    if not text[limit - 1].isspace():
        prefix = prefix.rpartition(" ")[0] or prefix
    prefix = prefix.rstrip(" ,;:-–—")
    open_parens = prefix.count("(") - prefix.count(")")
    if open_parens > 0:
        last_open = prefix.rfind("(")
        if last_open != -1:
            after_open = prefix[last_open + 1 :].strip()
            before_open = prefix[:last_open].rstrip(" ,;:-–—")
            if len(after_open) < 15 and before_open:
                if before_open[-1] in ".!?":
                    return before_open
                return before_open[: limit - 1].rstrip(" ,;:-–—") + "…"
            # Close the open parenthetical cleanly within limit ("…)").
            max_content = max(1, limit - 2)
            if len(prefix) > max_content:
                trimmed = text[:max_content]
                if not text[max_content].isspace():
                    trimmed = trimmed.rpartition(" ")[0] or trimmed
                prefix = trimmed.rstrip(" ,;:-–—")
            return (prefix + "…)") if prefix.count("(") > prefix.count(")") else (prefix + "…")
    return prefix + "…"


def _ntfy_content_words(text: str) -> set[str]:
    stripped = _NTFY_SPEAKER_PREFIX_RE.sub("", text or "").casefold()
    words: set[str] = set()
    for token in re.findall(r"[a-z0-9]{3,}", stripped):
        if token in _NTFY_STOPWORDS:
            continue
        if len(token) > 4 and token.endswith("s") and not token.endswith(("ss", "us", "is")):
            token = token[:-1]
        if token not in _NTFY_STOPWORDS:
            words.add(token)
    return words


def _detail_overlap(headline_words: set[str], detail: str) -> float:
    detail_words = _ntfy_content_words(detail)
    if not detail_words:
        return 1.0
    if not headline_words:
        return 0.0
    return len(headline_words & detail_words) / len(detail_words)


def _strip_repeated_headline_prefix(headline: str, detail: str) -> str:
    base_headline = _NTFY_SPEAKER_PREFIX_RE.sub("", headline).strip().rstrip(".…!?:;—–- ")
    if not base_headline:
        return detail
    if detail.casefold().startswith(base_headline.casefold()):
        remainder = detail[len(base_headline):].lstrip(" .,:;—–-!?")
        return remainder
    return detail


def _join_detail_sentences(sentences: list[str]) -> str:
    result = ""
    for piece in sentences:
        text = piece.strip()
        if not text:
            continue
        if not result:
            result = text
            continue
        if result[-1] not in ".!?…" and not result.endswith(('."', '.”', '!"', '!”', '?"', '?”', '.)', '!)')):
            result = f"{result}."
        result = f"{result} {text}"
    return result


def _score_detail_sentence(sentence: str, position: int) -> float:
    score = 0.0
    num_hits = len(_DETAIL_NUMBER_RE.findall(sentence))
    has_digit = bool(re.search(r"\b\d+\b", sentence))
    score += min(5.0, num_hits * 2.5)
    if num_hits == 0 and has_digit:
        score += 1.2
    causal_hits = len({m.group(0).casefold() for m in _DETAIL_CAUSAL_RE.finditer(sentence)})
    score += min(4.5, causal_hits * 1.5)
    noun_hits = len({m.group(0).casefold() for m in _DETAIL_IMPACT_NOUN_RE.finditer(sentence)})
    score += min(2.4, noun_hits * 0.8)
    if num_hits == 0 and not has_digit and causal_hits == 0 and noun_hits == 0:
        return 0.0
    hype_hits = len(_DETAIL_HYPE_RE.findall(sentence))
    score -= hype_hits * 2.0
    is_vague_lede = bool(_DETAIL_VAGUE_LEDE_RE.search(sentence)) and num_hits == 0
    if is_vague_lede:
        score -= 2.5
    if position >= 1 and _DETAIL_DANGLING_VERB_REF_RE.search(sentence[:55]):
        score -= 3.0
    if position >= 2 and _DETAIL_DANGLING_PRONOUN_START_RE.match(sentence):
        score -= 2.5
    if position >= 3 and _DETAIL_BACKGROUND_TIME_RE.match(sentence):
        score -= 1.5
    stripped_end = sentence.rstrip(' "\'”’)]')
    stripped_start = sentence.lstrip(' "\'“‘([')
    if stripped_end.endswith(("...", "…")) or stripped_start.startswith(("...", "…")):
        score -= 2.5
    if sentence.endswith("!") and num_hits == 0 and causal_hits == 0:
        score -= 1.5
    elif sentence.endswith("?"):
        score -= 1.0
    if 45 <= len(sentence) <= 220:
        score += 0.5
    elif len(sentence) < 35:
        score -= 0.4
    if position == 0:
        if not is_vague_lede:
            score += 1.5
    elif position == 1:
        score += 1.0
    elif position == 2:
        score += 0.5
    elif position == 4:
        score -= 1.2
    elif position >= 5:
        score -= 2.5
    return score


def _select_best_detail(headline: str, raw_summary: str, *, max_chars: int = NTFY_BODY_MAX_CHARS) -> str:
    """Pick the top 1-2 highest-substance factual sentences, rejecting PR fluff and headline repeats."""
    if not isinstance(raw_summary, str) or not raw_summary.strip() or max_chars < 25:
        return ""

    prepared_lines: list[str] = []
    for raw_line in raw_summary.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        cleaned_line = _clean_ntfy_summary(raw_line)
        if cleaned_line:
            prepared_lines.append(cleaned_line)
    if not prepared_lines:
        return ""

    prepared_lines[0] = _strip_repeated_headline_prefix(headline, prepared_lines[0])
    raw_sentences: list[str] = []
    for line in prepared_lines:
        if line:
            raw_sentences.extend(_split_sentences(line))
    if not raw_sentences:
        return ""

    headline_words = _ntfy_content_words(headline)
    scored: list[tuple[float, int, str]] = []
    for idx, raw_sentence in enumerate(raw_sentences):
        sentence = _plain_english(raw_sentence)
        if len(sentence) < 20:
            continue
        if sentence.rstrip(' "\'”’').endswith(":"):
            continue
        if _NTFY_FLUFF_RE.search(sentence):
            continue
        if _detail_overlap(headline_words, sentence) >= 0.65:
            continue
        score = _score_detail_sentence(sentence, idx)
        if score < 0.5:
            continue
        scored.append((score, idx, sentence))

    if not scored:
        return ""

    scored.sort(key=lambda item: (-item[0], item[1]))
    deduped: list[tuple[float, int, str]] = []
    for item in scored:
        cand_words = _ntfy_content_words(item[2])
        if any(
            _detail_overlap(cand_words, kept[2]) >= 0.70 or _detail_overlap(_ntfy_content_words(kept[2]), item[2]) >= 0.70
            for kept in deduped
        ):
            continue
        deduped.append(item)

    chosen = [deduped[0]]
    if len(deduped) >= 2:
        best = deduped[0]
        for runner_up in deduped[1:]:
            pair = sorted([best, runner_up], key=lambda item: (item[2].startswith("(Re "), item[1]))
            combined = _join_detail_sentences([pair[0][2], pair[1][2]])
            if len(combined) <= max_chars:
                chosen = pair
                break

    detail = _join_detail_sentences([item[2] for item in chosen])
    if len(detail) < 25 or _detail_overlap(headline_words, detail) >= 0.65:
        return ""
    trimmed = _trim_at_boundary(detail, max_chars)
    return trimmed if len(trimmed) >= 25 else ""


def _ntfy_body(alert: Alert) -> str:
    headline = _clean_ntfy_headline(alert.title) or f"{alert.entity} {alert.category} update"
    headline = _trim_at_boundary(headline, NTFY_HEADLINE_MAX_CHARS)

    raw_summary = getattr(alert, "summary", "") or ""
    if not raw_summary:
        return headline

    remaining = NTFY_BODY_MAX_CHARS - len(headline) - 1
    if remaining < 25:
        return headline

    detail = _select_best_detail(headline, raw_summary, max_chars=remaining)
    if not detail:
        return headline
    return f"{headline}\n{detail}"


def _telegram_chunks(text: str, limit: int = 4096) -> list[str]:
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit + 1)
        if cut <= 0:
            cut = text.rfind(" ", 0, limit + 1)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n ")
    if text:
        chunks.append(text)
    return chunks


def _telegram_category(category_name: str) -> str:
    category_name = category_name.upper()
    if category_name == "TEST":
        return "TEST"
    if "EARNINGS" in category_name:
        return "EARNINGS"
    if "SEC" in category_name or "REGULAT" in category_name:
        return "SEC"
    if "AI" in category_name:
        return "AI"
    if "GOVERNANCE" in category_name:
        return "STOCK"
    return "NEWS"


def _whatsapp_line(value: str, limit: int) -> str:
    filtered = "".join(char if category(char) not in {"Cc", "Cf"} else " " for char in value)
    return _one_line(re.sub(r"(?i)\b(?:https?://|www\.)\S+", "", filtered), limit)


def _whatsapp_source_url(value: str) -> str:
    if any(category(char) in {"Cc", "Cf"} for char in value):
        return ""
    url = _source_url(value)
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return ""
    host = (parsed.hostname or "").rstrip(".")
    if (
        parsed.scheme != "https" or port not in {None, 443} or "." not in host
        or host.rsplit(".", 1)[-1].isdigit()
        or host.endswith((".localhost", ".local", ".internal", ".test", ".onion"))
    ):
        return ""
    try:
        ip_address(host)
    except ValueError:
        return url
    return ""


class Notifier:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def channels(self, alert: Alert, *, test: bool = False) -> tuple[str, ...]:
        selected = self.settings.notification_channels
        urgency = alert.urgency.upper()
        ntfy_ok = urgency == "CRITICAL" or (
            self.settings.ntfy_min_urgency == "high" and urgency == "HIGH"
        )
        return tuple(
            channel
            for channel in CHANNELS
            if channel in selected
            and (channel != "ntfy" or test or ntfy_ok)
        )

    def send(self, channel: str, alert: Alert) -> None:
        if channel not in self.settings.notification_channels:
            raise DeliveryError("Notification channel is disabled.", uncertain=False)
        if channel == "telegram":
            self._telegram(alert)
        elif channel == "ntfy":
            self._ntfy(alert)
        elif channel == "whatsapp":
            self._whatsapp(alert)
        else:
            raise DeliveryError("Unknown notification channel.", uncertain=False)

    def _telegram(self, alert: Alert) -> None:
        try:
            self.settings.validate_telegram()
        except ConfigurationError as error:
            raise DeliveryError(str(error), uncertain=False) from None
        url = _source_url(alert.url)
        stamp = alert.published_at.isoformat(timespec="minutes") if alert.published_at else "Time unavailable"
        text = f"[{_telegram_category(alert.category)}] | {_one_line(alert.entity, 180)}\n{alert.title}\nSource: {_one_line(alert.source, 180)}\nTime: {stamp}"
        if url:
            text += f"\n{url}"
        chunks = _telegram_chunks(text)
        sender_id = self.settings.telegram_chat_id
        try:
            with AlertState(self.settings.state_path) as state:
                for index, chunk in enumerate(chunks):
                    digest = sha256((repr(alert.keys) + str(index) + chunk).encode("utf-8")).hexdigest()
                    part_key = ("id:" + digest,)
                    now = datetime.now(timezone.utc)
                    if len(chunks) > 1 and state.seen("telegram-part", part_key, now):
                        continue
                    try:
                        attempt = self._reserve_telegram_attempt(state, sender_id)
                    except TelegramLimitError as error:
                        if error.cap_reached:
                            claim = state.claim_telegram_cap_notice(
                                sender_id, time(), self.settings.send_spacing_seconds, self.settings.max_sends_per_24h
                            )
                            if claim:
                                try:
                                    self._telegram_post("Alert limit reached. Further alerts will be retried later.")
                                except DeliveryError as notice_error:
                                    if not notice_error.uncertain:
                                        state.reject_telegram_cap_notice(claim)
                        raise DeliveryDeferred(str(error), uncertain=False) from None
                    try:
                        self._telegram_post(chunk)
                    except DeliveryError as error:
                        if not error.uncertain:
                            state.reject_telegram_attempt(attempt)
                        raise
                    if len(chunks) > 1:
                        part_claim = state.claim("telegram-part", part_key, now)
                        if part_claim:
                            state.complete(part_claim)
        except (sqlite3.Error, OSError):
            raise DeliveryError("Telegram safety state is unavailable.", uncertain=True) from None

    def _reserve_telegram_attempt(self, state: AlertState, sender_id: str) -> str:
        spacing = self.settings.send_spacing_seconds
        limit = self.settings.max_sends_per_24h
        try:
            return state.reserve_telegram_attempt(sender_id, time(), spacing, limit)
        except TelegramLimitError as error:
            if error.wait_seconds is None or error.wait_seconds >= self.settings.poll_seconds:
                raise
            sleep(error.wait_seconds + 0.05)
            return state.reserve_telegram_attempt(sender_id, time(), spacing, limit)

    def _telegram_post(self, text: str) -> None:
        endpoint = f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/sendMessage"
        for attempt in range(3):
            try:
                response = requests.post(
                    endpoint,
                    json={"chat_id": self.settings.telegram_chat_id, "text": text,
                          "link_preview_options": {"is_disabled": True}},
                    timeout=self.settings.http_timeout,
                    allow_redirects=False,
                )
            except requests.exceptions.ConnectTimeout:
                raise DeliveryError("Telegram connection timed out.", uncertain=False) from None
            except requests.exceptions.RequestException:
                raise DeliveryError("Telegram request ended without confirmation.", uncertain=True) from None
            if response.status_code == 429:
                try:
                    retry_after = response.json()["parameters"]["retry_after"]
                except (ValueError, TypeError, KeyError):
                    retry_after = None
                if type(retry_after) is int and retry_after >= 0:
                    sleep(retry_after)
                    if attempt < 2:
                        continue
                raise DeliveryError("Telegram rate limit was reached; retry next poll.", uncertain=False)
            if not 200 <= response.status_code < 300:
                uncertain = not (400 <= response.status_code < 500 and response.status_code != 408)
                raise DeliveryError(f"Telegram returned HTTP {response.status_code}.", uncertain=uncertain)
            try:
                body = response.json()
            except ValueError:
                raise DeliveryError("Telegram returned an unreadable response.", uncertain=True) from None
            result = body.get("result") if isinstance(body, dict) else None
            if isinstance(body, dict) and body.get("ok") is True and isinstance(result, dict) and isinstance(result.get("message_id"), int):
                LOG.info("Telegram accepted message ID %d.", result["message_id"])
                return
            raise DeliveryError("Telegram returned an unconfirmed response.", uncertain=True)

    def _reserve_ntfy_attempt(self, state: AlertState, target: str) -> str:
        spacing = self.settings.send_spacing_seconds
        limit = self.settings.max_sends_per_24h
        if urlsplit(target).hostname == "ntfy.sh":
            limit = min(limit, NTFY_SH_DAILY_LIMIT)
        try:
            return state.reserve_ntfy_attempt(target, time(), spacing, limit)
        except NtfyLimitError as error:
            if error.wait_seconds is None or error.wait_seconds >= self.settings.poll_seconds:
                raise
            sleep(error.wait_seconds + 0.05)
            return state.reserve_ntfy_attempt(target, time(), spacing, limit)

    def _ntfy(self, alert: Alert) -> None:
        if not self.settings.ntfy_url:
            raise DeliveryError("An ntfy topic URL is required.", uncertain=False)

        is_critical = alert.urgency.upper() == "CRITICAL"
        quiet_hours_utc = getattr(self.settings, "quiet_hours_utc", "")
        if is_critical:
            priority = "5"
        elif _in_quiet_hours(quiet_hours_utc):
            priority = "2"
        else:
            priority = "4"
        try:
            url = _source_url(alert.url)
            encoded_title = Header(_ntfy_title(alert), "utf-8").encode(linesep=" ")
            encoded_title.encode("ascii")
            headers = {
                "Content-Type": "text/plain; charset=utf-8",
                "X-Title": encoded_title,
                "X-Priority": priority,
                "X-Tags": _ntfy_tags(alert),
            }
            if url:
                url.encode("ascii")
                headers["X-Click"] = url
            body = _ntfy_body(alert).encode("utf-8")
        except (UnicodeEncodeError, ValueError):
            raise DeliveryError("ntfy alert could not be formatted.", uncertain=False, per_alert=True) from None

        if self.settings.ntfy_token:
            headers["Authorization"] = f"Bearer {self.settings.ntfy_token}"

        post_attempted = False
        try:
            with AlertState(self.settings.state_path) as state:
                try:
                    attempt = self._reserve_ntfy_attempt(state, self.settings.ntfy_url)
                except NtfyLimitError as error:
                    raise DeliveryDeferred(str(error), uncertain=False) from None
                try:
                    post_attempted = True
                    response = self._post(
                        "ntfy",
                        self.settings.ntfy_url,
                        retry_429=True,
                        headers=headers,
                        data=body,
                    )
                except DeliveryError as error:
                    if not error.uncertain:
                        state.reject_ntfy_attempt(attempt)
                    raise
        except (sqlite3.Error, OSError):
            raise DeliveryError("ntfy safety state is unavailable.", uncertain=post_attempted) from None

        if response.get("event") != "message" or not response.get("id"):
            raise DeliveryError("ntfy returned an unconfirmed response.", uncertain=True)

    def check_whatsapp_sender(self) -> None:
        try:
            self.settings.validate_whatsapp()
        except ConfigurationError as error:
            raise DeliveryError(str(error), uncertain=False) from None
        settings = self.settings
        url = f"https://graph.facebook.com/{settings.whatsapp_graph_api_version}/{settings.whatsapp_test_waba_id}/phone_numbers"
        sender_id = settings.whatsapp_phone_number_id
        sandbox_ids, _ = self._whatsapp_mode_ids(url, "SANDBOX")
        if sender_id not in sandbox_ids:
            raise DeliveryError("Meta did not confirm the sender in the sandbox account.", uncertain=False)
        live_ids, live_has_more = self._whatsapp_mode_ids(url, "LIVE")
        if sender_id in live_ids or live_has_more:
            raise DeliveryError("Meta did not rule out a live WhatsApp sender. Sending is blocked.", uncertain=False)

    def _whatsapp_mode_ids(self, url: str, mode: str) -> tuple[set[str], bool]:
        invalid = "Meta returned an incomplete sandbox verification response."
        try:
            response = requests.get(
                url,
                params={"fields": "id", "filtering": json.dumps([
                    {"field": "account_mode", "operator": "EQUAL", "value": mode}
                ])},
                headers={"Authorization": f"Bearer {self.settings.whatsapp_access_token}"},
                timeout=self.settings.http_timeout,
                allow_redirects=False,
            )
            if response.status_code != 200:
                raise DeliveryError(
                    f"Meta sandbox verification failed (HTTP {response.status_code}). "
                    "The token needs access to the test WhatsApp Business Account and its sender filter.",
                    uncertain=False,
                )
            data = response.json()
        except (requests.exceptions.RequestException, ValueError):
            raise DeliveryError("Meta sandbox verification could not be completed.", uncertain=False) from None
        if not isinstance(data, dict) or "error" in data or not isinstance(data.get("data"), list):
            raise DeliveryError(invalid, uncertain=False)
        entries = data["data"]
        paging = data.get("paging", {})
        if not isinstance(paging, dict) or any(
            not isinstance(entry, dict) or not isinstance(entry.get("id"), str)
            for entry in entries
        ):
            raise DeliveryError(invalid, uncertain=False)
        return {entry["id"] for entry in entries}, bool(paging.get("next"))

    def _whatsapp(self, alert: Alert) -> None:
        settings = self.settings
        try:
            settings.validate_whatsapp()
        except ConfigurationError as error:
            raise DeliveryError(str(error), uncertain=False) from None

        body = f"{_whatsapp_line(_heading(alert), 180)}\n{_whatsapp_line(alert.title, 300)}"
        url = _whatsapp_source_url(alert.url)
        if url and len(body) + len(url) + 1 <= 4096:
            body += f"\n{url}"

        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": settings.whatsapp_allowed_to,
            "type": "text",
            "text": {"body": body, "preview_url": False},
        }
        post_attempted = False
        try:
            with AlertState(settings.state_path) as state:
                attempt = state.reserve_whatsapp_attempt(settings.whatsapp_phone_number_id, time())
                try:
                    self.check_whatsapp_sender()
                    post_attempted = True
                    response = self._post(
                        "WhatsApp",
                        f"https://graph.facebook.com/{settings.whatsapp_graph_api_version}/{settings.whatsapp_phone_number_id}/messages",
                        headers={"Authorization": f"Bearer {settings.whatsapp_access_token}"},
                        json=payload,
                    )
                except DeliveryError as error:
                    if not error.uncertain:
                        state.reject_whatsapp_attempt(attempt)
                    raise
        except WhatsAppLimitError as error:
            raise DeliveryDeferred(str(error), uncertain=False) from None
        except (sqlite3.Error, OSError):
            raise DeliveryError("WhatsApp safety state is unavailable.", uncertain=post_attempted) from None

        messages = response.get("messages")
        if (
            not isinstance(messages, list)
            or len(messages) != 1
            or not isinstance(messages[0], dict)
            or not isinstance(messages[0].get("id"), str)
            or not messages[0]["id"]
        ):
            raise DeliveryError("WhatsApp returned an unconfirmed response.", uncertain=True)

    def _post(self, service: str, url: str, *, retry_429: bool = False, **kwargs) -> dict:
        attempts = 2 if retry_429 else 1
        for attempt in range(attempts):
            try:
                response = requests.post(
                    url, timeout=self.settings.http_timeout, allow_redirects=False, **kwargs
                )
            except requests.exceptions.ConnectTimeout:
                raise DeliveryError(f"{service} did not connect before the timeout.", uncertain=False) from None
            except (
                requests.exceptions.InvalidHeader,
                requests.exceptions.InvalidSchema,
                requests.exceptions.InvalidURL,
                requests.exceptions.MissingSchema,
                UnicodeEncodeError,
            ):
                raise DeliveryError(f"{service} request configuration is invalid.", uncertain=False) from None
            except requests.exceptions.RequestException:
                raise DeliveryError(f"{service} request ended without confirmation.", uncertain=True) from None

            status = response.status_code
            if status == 429 and retry_429 and attempt + 1 < attempts:
                raw_retry = getattr(response, "headers", None)
                retry_header = raw_retry.get("Retry-After") if hasattr(raw_retry, "get") else None
                delay = 2.0
                if retry_header is not None:
                    try:
                        parsed_delay = float(str(retry_header).strip())
                        if parsed_delay >= 0:
                            delay = min(10.0, parsed_delay)
                    except ValueError:
                        pass
                sleep(delay)
                continue

            if not 200 <= status < 300:
                uncertain = not ((400 <= status < 500 and status != 408) or status in {502, 503, 504})
                if service == "WhatsApp" and not uncertain:
                    try:
                        payload = response.json()
                    except ValueError:
                        payload = None
                    error = payload.get("error") if isinstance(payload, dict) else None
                    code = error.get("code") if isinstance(error, dict) else None
                    if isinstance(code, int) and code in WHATSAPP_ERRORS:
                        raise DeliveryError(WHATSAPP_ERRORS[code], uncertain=False)
                raise DeliveryError(f"{service} returned HTTP {status}.", uncertain=uncertain)

            try:
                body = response.json()
            except ValueError:
                raise DeliveryError(f"{service} returned an unreadable response.", uncertain=True) from None
            if not isinstance(body, dict):
                raise DeliveryError(f"{service} returned an unexpected response.", uncertain=True)
            return body
        raise DeliveryError(f"{service} returned HTTP 429.", uncertain=False)
