from __future__ import annotations

from email.header import Header
from hashlib import sha256
from datetime import datetime, timezone
from decimal import Decimal
from ipaddress import ip_address
import json
import logging
import re
import sqlite3
from time import monotonic, sleep, time
from typing import TYPE_CHECKING
from unicodedata import category
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import requests
from urllib3.exceptions import NewConnectionError

from config import (
    AI_TRACKER_ACCOUNTS,
    BRAND_SOCIAL_ACCOUNTS,
    CHANNELS,
    ConfigurationError,
    SPEAKER_LABELS,
)
from state import AlertState, NtfyLimitError, TelegramLimitError, WhatsAppLimitError
from filters import INLINE_URL, plain_event_text

if TYPE_CHECKING:
    from config import Settings
    from models import Alert


LOG = logging.getLogger("phone-alerts")
NTFY_HEADLINE_MAX_CHARS = 180
NTFY_BODY_MAX_CHARS = 320
NTFY_SH_DAILY_LIMIT = 250
TELEGRAM_DONE_CALLBACK = "done"
TELEGRAM_DONE_KEYBOARD = {"inline_keyboard": [[{"text": "\u2713 Done", "callback_data": TELEGRAM_DONE_CALLBACK}]]}
# Bots may delete their own messages only for 48 hours.
TELEGRAM_DELETE_WINDOW_SECONDS = 48 * 3600
TELEGRAM_CLEANUP_MAX_DELETES = 60
TELEGRAM_CLEANUP_TIMEOUT = 8
TELEGRAM_MAX_RETRY_AFTER_SECONDS = 90
_BIDIRECTIONAL_OVERLAP_THRESHOLD = 0.55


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
    # News editor categories
    "AI": "robot",
    "CHIPS": "computer",
    "MEMORY": "computer",
    "BIG TECH": "office",
    "DEAL": "moneybag",
    "MACRO": "bank",
    "MARKETS": "chart_with_upwards_trend",
    "REGULATION": "scales",
    "SECURITY": "lock",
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


_RAW_AT_HANDLE_PREFIX_RE = re.compile(r"^@([A-Za-z0-9_]{1,15}):\s*")
_SPEAKER_LABEL_ALT = "|".join(
    re.escape(label) for label in sorted(set(SPEAKER_LABELS.values()), key=len, reverse=True)
)
_KNOWN_SPEAKER_LABEL_RE = re.compile(
    rf"^({_SPEAKER_LABEL_ALT})(?:\s*\([^)]{{1,30}}\))?:\s*",
    re.I,
)
_NTFY_SPEAKER_PREFIX_RE = re.compile(
    rf"^(?:@[A-Za-z0-9_]{{1,15}}:\s*|"
    rf"(?:{_SPEAKER_LABEL_ALT})(?:\s*\([^)]{{1,30}}\))?:\s*|"
    rf"(?:{_SPEAKER_LABEL_ALT})(?:\s*\([^)]{{1,30}}\))?\s+"
    rf"(?:clarified|said|announced|confirmed|noted|added|warned|stated)(?:\s+that)?\s+)",
    re.I,
)
_NTFY_HN_PREFIX_RE = re.compile(r"(?i)^hacker\s+news(?:\s*\(\d+\s+points?\))?\.?\s*")
_NTFY_WP_TAIL_RE = re.compile(r"(?i)\bthe\s+post\b.*?\bappeared\s+first\s+on\b.*$")
_NTFY_TRAILING_NOISE_RE = re.compile(
    r"(?i)(?:\s*(?:\[\.{3}\]|\[…\]|\b(?:read\s+more|continue\s+reading|more)\s*(?:\.{3}|…)))+\s*$"
)
_MD_LINE_QUOTE_RE = re.compile(r"(?m)^\s*(?:>\s*)+(?=[A-Za-z\"'“‘(\[])|^\s*>\s*$")
_MD_INLINE_QUOTE_RE = re.compile(r'(?<=[.!?:"”’)\]])\s+(?:>\s*)+(?=[A-Za-z"\'“‘(\[])')
_CONVERSATIONAL_CLARIFY_LEAD_IN_RE = re.compile(
    r"^(?:"
    r"just\s+to\s+make\s+clear\s+what\s+happened(?:\s+here)?\s*[:,\-–—]\s*|"
    r"just\s+to\s+be\s+clear(?:\s+here)?\s*[:,\-–—]\s*|"
    r"just\s+to\s+clarify(?:\s+what\s+happened(?:\s+here)?)?\s*[:,\-–—]\s*|"
    r"to\s+clarify(?:\s+what\s+happened(?:\s+here)?)?\s*[:,\-–—]\s*"
    r")",
    re.I,
)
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
_RE_QUOTE_PARENS_RE = re.compile(r"\s*\(Re(?:\s+[^:()]{1,40})?:\s*[^)]*\)", re.I)
_RE_QUOTE_START_RE = re.compile(r"^\s*\(Re(?:\s+[^:()]{1,40})?:\s*", re.I)
_OUTLET_ACCORDING_PREFIX_RE = re.compile(
    r"^according\s+to\s+(?:the\s+)?(?:bloomberg|reuters|cnbc|techcrunch|the\s+verge|verge|"
    r"the\s+information|information|financial\s+times|ft|wsj|wall\s+street\s+journal|"
    r"nyt|new\s+york\s+times|the\s+decoder|axios|semafor|politico|wired|reports?|a\s+report|sources?)"
    r"(?:\s+reports?)?,\s*",
    re.I,
)
_OUTLET_TELLS_RE = re.compile(
    r",?\s*\btells?\s+(?:the\s+)?(?:FT|Financial\s+Times|Reuters|Bloomberg|CNBC|WSJ|Wall\s+Street\s+Journal)\b",
    re.I,
)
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
    r"\bdid(?:n['’]?t|\s+not)\s+expect\s+(?:so\s+many|this\s+many|this\s+to)\b|"
    r"\bdesigned\s+to\s+transform\s+how\s+teams\b|"
    r"\b(?:this allows us to simplify the options|new innovations build on|left many spooked)\b|"
    r"\benhance\b.{0,80}\bcompliance programs\b.{0,90}\benabling deep integration\b|"
    r"\bwhen\b.{0,50}\b(?:launched|founded|started)\s+in\s+(?:19|20)\d{2}\b|"
    r"(?:^|\s)\bplus\s*:|"
    r"\b(?:pwc|mckinsey|gartner|idc|deloitte)\b.{0,60}\b(?:predict(?:s|ing|ed)?|forecast(?:s|ing|ed)?|estimat\w*)|"
    r"\bunlike an annual report\b.{0,80}\baudited\b"
    r")",
    re.I,
)
_DETAIL_COPYPASTE_REJECT_RE = re.compile(
    r"(?:"
    r"^\s*\(Re(?:\s+[^:()]{1,40})?:\s*|"
    r"^\s*(?:for\s+example|for\s+instance|as\s+an\s+example),?\b|"
    r"^\s*according\s+to\s+|"
    r"\((?:globe newswire|business wire|pr newswire)\)|"
    r"^\s*(?:this|that|it)\s+(?:is\s+despite|was\s+despite|comes|follows|marks)\b|"
    r"\bfollows?\s+(?:a\s+)?similar\s+(?:filing|lawsuit|suit|case|complaint)\b|"
    r"\bsimilar\s+filing\s+brought\b|"
    r"\braises\s+broader\s+questions\b|"
    r"\bshows\s+europe['’]?s\s+dependence\b|"
    r"\bunderscores\s+(?:broader|growing)\s+(?:concerns|dependence)\b|"
    r"\btells?\s+(?:the\s+)?(?:FT|Financial\s+Times)\b|"
    r"\bon-again,?\s*off-again\b|"
    r"\bappear(?:s|ed)?\s+to\s+cover\b|"
    r"\bI\s+(?:am\s+back\s+in\s+action|didn['’]?t\s+use|did\s+not\s+(?:use|expect)|want\s+to\s+be\s+careful)\b|"
    r"\bthis\s+account\s+has\s+since\s+been\s+unbanned\b|"
    r"\b(?:our|my)\s+team\s+has\s+been\s+waiting\b|"
    r"[“\"]by\s+unlawfully\b"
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
    r"doubles?|triples?|halves?|cuts?|cutting|reduces?|increases?|raises?|raised|lowers?|"
    r"expands?|blocks?|bans?|unbanned|restored|fixes?|resolves?|breaks?|consumes?|charges?|drains?|billed|billing|counts?|"
    r"instead\s+of|rather\s+than|after|before|while|unlike|targeting|targets?|affecting|impacting|"
    r"requires?|limits?|resets?|shifts?|switches?|pairs?|uses?|runs?|delivers?|"
    r"beats?|outperforms?|urged|accuses?|accused|accusing|filed|alleged|alleging|denies?|denied|confirmed|disclosed|reported|shows?|reveals?|flags?|"
    r"sues?|sued|acquires?|acquired|installed|linked\s+to|"
    r"criticized|criticised|testif(?:y|ies|ied|ying)|appear(?:s|ed)?\s+in|challenges?|challenging|"
    r"releases?|released|launches?|launched|unveils?|unveiled|shipped|added|introduces?|introduced|announces?|announced|supports?|sharing|in\s+the\s+works|gives?|strengthens?|builds?|develops?|makes?"
    r")\b",
    re.I,
)
_DETAIL_IMPACT_NOUN_RE = re.compile(
    r"\b(?:"
    r"users|developers|customers|teams|sessions|accounts?|enterprises|plans|subscribers|"
    r"models?|chips?|servers?|clusters?|benchmarks?|guardrails?|quotas?|pricing|limits?|"
    r"revenue|profit|margin|valuation|shares|tariffs?|exports?|safety|bug|regression|outage|"
    r"lawsuit|complaint|filing|study|audit|evaluation|research|non-commercial|license|access|"
    r"evidence|hearing|congress|senate|house|committee|counsel|"
    r"alternatives?|word\s+processor|spreadsheets?|presentations?|microsoft|word|excel|powerpoint|productivity|workspace|office|"
    r"data\s+center|spy|memory|bandwidth|throughput|speed|inference|quantum|software|distributor|"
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
_FILING_METADATA_RE = re.compile(
    r"\b(?:acc(?:ession)?\s*no\.?|accno)\b|\bsize\s*:\s*\d|\bitem\s+\d+\.\d+\s*:",
    re.I,
)
_DISCOURSE_OPENER_RE = re.compile(
    r"^(?:instead|rather|meanwhile|however|but|also|additionally|furthermore|moreover)\b",
    re.I,
)
_NOVEL_CLAUSE_SPLIT_RE = re.compile(
    r"\s*(?:;\s+|\s+[—–]\s+|,\s+(?:as|after|because|while|which|including)\s+)",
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
    "inc", "corp", "ltd", "llc", "plc", "platforms",
})
_NTFY_STEM_MAP = {
    "makes": "make",
    "making": "make",
    "made": "make",
    "avoids": "avoid",
    "avoided": "avoid",
    "avoiding": "avoid",
    "acquires": "acquire",
    "acquired": "acquire",
    "acquiring": "acquire",
    "acquisition": "acquire",
    "acquisitions": "acquire",
    "buys": "buy",
    "buying": "buy",
    "bought": "buy",
    "testifies": "testify",
    "testified": "testify",
    "testifying": "testify",
    "testimony": "testify",
    "scheduled": "schedule",
    "scheduling": "schedule",
    "schedules": "schedule",
    "accuses": "accuse",
    "accused": "accuse",
    "accusing": "accuse",
    "accusation": "accuse",
    "accusations": "accuse",
    "reports": "report",
    "reported": "report",
    "reporting": "report",
    "launches": "launch",
    "launched": "launch",
    "launching": "launch",
    "releases": "release",
    "released": "release",
    "releasing": "release",
    "flags": "flag",
    "flagged": "flag",
    "flagging": "flag",
    "omits": "omit",
    "omitted": "omit",
    "omitting": "omit",
    "files": "file",
    "filed": "file",
    "filing": "file",
    "sues": "sue",
    "sued": "sue",
    "suing": "sue",
    "lawsuit": "sue",
    "lawsuits": "sue",
    "bans": "ban",
    "banned": "ban",
    "banning": "ban",
    "blocks": "block",
    "blocked": "block",
    "blocking": "block",
    "denies": "deny",
    "denied": "deny",
    "denying": "deny",
    "pledges": "pledge",
    "pledged": "pledge",
    "pledging": "pledge",
    "seeded": "seed",
    "seeding": "seed",
    "seeds": "seed",
    "pirated": "pirate",
    "piracy": "pirate",
    "consumes": "consume",
    "consumed": "consume",
    "consuming": "consume",
    "european": "europe",
}
_WELL_KNOWN_ENTITIES = frozenset({
    "nvidia", "amazon", "aws", "alphabet", "google", "deepmind", "microsoft", "azure",
    "meta", "meta platforms", "amd", "intel", "micron", "sk hynix", "samsung", "sandisk",
    "western digital", "tsmc", "broadcom", "alibaba", "qwen", "openai", "chatgpt",
    "anthropic", "claude", "thinking machines", "thinking machines lab", "xai", "deepseek",
    "moonshot", "moonshot ai", "kimi", "zhipu", "zhipu ai", "bytedance", "tiktok",
    "apple", "tesla", "spacex", "oracle", "salesforce", "adobe", "ibm", "qualcomm",
    "arm", "asml", "softbank", "sony", "netflix", "uber", "stripe", "databricks",
    "snowflake", "palantir", "hugging face", "github", "reddit", "youtube", "instagram",
    "whatsapp", "congress", "senate", "house", "sec", "ftc", "doj", "eu", "european union",
    "europe", "china", "taiwan", "us", "uk", "india", "japan", "korea", "south korea",
    "malaysia", "california", "new york", "washington", "beijing", "shanghai",
    "federal reserve", "fed", "white house", "pentagon", "nasa", "bloomberg", "reuters",
    "cnbc", "techcrunch", "verge", "the verge", "financial times", "wall street journal",
    "gemini", "codex", "antigravity", "blackwell", "rubin", "trainium", "ironwood",
    "opus", "sonnet", "haiku", "nemotron", "llama", "gpt", "hbm4", "genie", "hermes",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december",
    "jensen huang", "sam altman", "sundar pichai", "satya nadella", "mark zuckerberg",
    "andy jassy", "dario amodei", "elon musk", "lisa su", "tim cook", "donald trump",
    "jim cramer", "michael burry", "mira murati", "fei-fei li", "chief", "ceo", "cfo", "cto",
    "ai", "gpu", "cpu", "api", "acp", "mcp", "cli", "sdk", "ipo", "llm", "pro", "max", "ultra",
    *(label.casefold() for label in SPEAKER_LABELS.values()),
})
_BUILTIN_ORG_GLOSSES: dict[str, str] = {
    "metr": "an independent AI safety evaluator",
    "gigabyte": "a Taiwanese server maker",
    "aws quick": "Amazon's AI productivity suite",
}
_GLOSS_VERB_PREFIX_RE = re.compile(
    r"^(?:builds?|develops?|makes?|creates?|provides?|offers?|runs?|operates?|"
    r"specializes?|focuses?|designs?|produces?|trains?|evaluates?|tracks?|tests?|"
    r"sells?|manufactures?|powers?|supplies?)\b",
    re.I,
)
_TARGET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:acquires?|acquired|acquiring|buys?|bought|buying|to\s+buy|to\s+acquire|"
        r"acquisition\s+of|takeover\s+of|buyout\s+of|merges?\s+with|"
        r"invests?(?:\s+\$[\d.,]+\s*(?:[bmkBMK]|billion|million)?)?\s+in|"
        r"backs?|backed|funds?)\s+"
        r"(?:(?:[a-z0-9'-]+\s+){0,4}?)"
        r"(?:(?:start-?up|firm|maker|developer|lab|company|platform|provider|rival|biotech)\s+)?"
        r"(?:[A-Z][A-Za-z.-]+(?:\s+[A-Z][A-Za-z.-]+)?['’]s\s+)?"
        r"(?P<target>[A-Z][A-Za-z0-9:.-]+(?:\s+[A-Z][A-Za-z0-9:.-]+){0,2})"
    ),
    re.compile(
        r"\b(?:start-?up|chipmaker|server\s+maker|biotech|research\s+lab|safety\s+evaluator)\s+"
        r"(?P<target>[A-Z][A-Za-z0-9:.-]+(?:\s+[A-Z][A-Za-z0-9:.-]+){0,2})"
    ),
    re.compile(r"\b(?P<target>AWS\s+Quick)\b"),
    re.compile(r"\badds?\s+tools?\s+to\s+(?:its\s+)?(?P<target>[A-Z][A-Za-z0-9.-]+(?:\s+[A-Z][A-Za-z0-9.-]+)?)\b"),
    re.compile(r"\b(?P<target>METR)\b"),
    re.compile(
        r"\b(?:Taiwan['’]s|Japan['’]s|South\s+Korea['’]s|China['’]s|UK['’]s|British|French|German|Israeli)\s+"
        r"(?P<target>[A-Z][A-Za-z0-9.-]+(?:\s+[A-Z][A-Za-z0-9.-]+)?)\b"
    ),
)
_LOWERCASE_AFTER_SAID_WORDS = frozenset({
    "the", "a", "an", "this", "that", "these", "those", "it", "there", "some",
    "many", "most", "no", "not", "our", "usage", "account", "users", "developers",
    "customers", "accounts", "new", "comparing", "starting",
})
_NEW_PROPER_LOCATIONS = frozenset({
    "york", "jersey", "mexico", "zealand", "delhi", "england", "orleans", "hampshire",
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


def _lower_clause_start(text: str) -> str:
    if not text or not text[0].isupper():
        return text
    parts = text.split(None, 2)
    first_clean = parts[0].rstrip(",:;.!?")
    if first_clean.casefold() not in _LOWERCASE_AFTER_SAID_WORDS:
        return text
    if first_clean.casefold() == "new" and len(parts) >= 2:
        second_clean = parts[1].rstrip(",:;.!?").casefold()
        if second_clean in _NEW_PROPER_LOCATIONS:
            return text
    return text[0].lower() + text[1:]


def _format_speaker_heading(speaker: str, body: str, *, lead_in_kind: str = "") -> str:
    """Convert raw speaker-colon / first-person social text into crisp third-person news prose."""
    clean_speaker = speaker.strip().rstrip(":").strip()
    text = " ".join((body or "").split()).strip()
    if not clean_speaker:
        return text
    if not text:
        return clean_speaker
    if text.casefold().startswith(clean_speaker.casefold()):
        return text

    # Polish conversational "and not <X>" contrast into crisper news phrasing ", not <X>".
    text = re.sub(r"\s+and\s+not\s+(?=[A-Za-z0-9\"'“])", ", not ", text)

    # First-person "We made a <mistake> that <did X>" -> "<Speaker> said a <mistake> <did X>"
    made_that = re.match(
        r"^(?:today\s+)?we\s+made\s+(a\s+(?:[^.!?]|(?<=\d)\.(?=\d))+?)\s+that\s+(.+)$",
        text,
        re.I,
    )
    if made_that:
        return f"{clean_speaker} said {made_that.group(1)} {made_that.group(2)}"

    # First-person shipping / launching / releasing announcements.
    shipped = re.match(
        r"^(?:today\s+)?we(?:'ve|’ve|\s+have)?\s+(?:just\s+)?"
        r"(shipped|launched|released|unveiled|introduced|announced|added|rolled\s+out|opened|enabled)\s+(.+)$",
        text,
        re.I,
    )
    if shipped:
        verb = shipped.group(1).lower()
        rest = shipped.group(2).strip()
        if verb == "shipped":
            return f"{clean_speaker} announced {rest}"
        return f"{clean_speaker} {verb} {rest}"

    shipping = re.match(
        r"^(?:today\s+)?we(?:'re|’re|\s+are)\s+"
        r"(?:shipping|launching|releasing|unveiling|introducing|announcing|rolling\s+out|sharing|opening|enabling)\s+(.+)$",
        text,
        re.I,
    )
    if shipping:
        return f"{clean_speaker} announced {shipping.group(1).strip()}"

    generic_we = re.match(r"^we\s+(?!are\b|were\b)(.+)$", text, re.I)
    if generic_we:
        return f"{clean_speaker} said they {generic_we.group(1).strip()}"

    generic_we_are = re.match(r"^we(?:'re|’re|\s+are)\s+(.+)$", text, re.I)
    if generic_we_are:
        return f"{clean_speaker} said they are {generic_we_are.group(1).strip()}"

    if re.match(
        r"^(?:a\s+|an\s+)?(?:new|large|big|major|huge)\s+.+\b(?:release|launch|update|model|feature|version)\b",
        text,
        re.I,
    ):
        announced = _lower_clause_start(text)
        if not re.match(r"^(?:a|an)\b", announced, re.I):
            announced = f"a {announced}"
        return f"{clean_speaker} announced {announced}"

    lowered = _lower_clause_start(text)
    if lead_in_kind == "clarify":
        return f"{clean_speaker} clarified that {lowered}"
    return f"{clean_speaker} said {lowered}"


def _rewrite_first_person_detail(text: str) -> str:
    """Turn first-person social detail sentences into neutral third-person news prose."""
    cleaned = " ".join((text or "").split()).strip()
    if not cleaned:
        return ""
    made_that = re.match(
        r"^(?:today\s+)?we\s+made\s+(a\s+(?:[^.!?]|(?<=\d)\.(?=\d))+?)\s+that\s+(.+)$",
        cleaned,
        re.I,
    )
    if made_that:
        rebuilt = f"{made_that.group(1)} {made_that.group(2)}"
        return _capitalize_sentence_start(rebuilt)
    sharing = re.match(r"^today\s+we(?:'re|’re|\s+are)\s+sharing\s+(?:our\s+)?(.+)$", cleaned, re.I)
    if sharing:
        rest = sharing.group(1).strip().rstrip(".")
        return _capitalize_sentence_start(f"The release opens {rest}.")
    expanding = re.match(
        r"^(?:today,?\s+)?we(?:'re|’re|\s+are)\s+"
        r"(expanding|launching|releasing|introducing|announcing|opening|shipping)\s+(.+)$",
        cleaned,
        re.I,
    )
    if expanding:
        rest = re.sub(r"\b(?:our|we)\b", "its", expanding.group(2), count=1, flags=re.I)
        return _capitalize_sentence_start(f"The company is {expanding.group(1).lower()} {rest.strip()}")
    return cleaned


def _detach_speaker_prefix(text: str) -> tuple[str, str]:
    raw_match = _RAW_AT_HANDLE_PREFIX_RE.match(text)
    if raw_match:
        handle_key = raw_match.group(1).casefold()
        rest = text[raw_match.end():].strip()
        if handle_key in SPEAKER_LABELS:
            label = SPEAKER_LABELS[handle_key]
            if rest.casefold().startswith(label.casefold()):
                return "", rest
            return label, rest
        if handle_key in BRAND_SOCIAL_ACCOUNTS or handle_key in AI_TRACKER_ACCOUNTS:
            return "", rest
        return "", rest
    known_match = _KNOWN_SPEAKER_LABEL_RE.match(text)
    if known_match:
        label = known_match.group(0).rstrip(": ").strip()
        return label, text[known_match.end():].strip()
    return "", text


def _replace_bps(match: re.Match[str]) -> str:
    full = match.string
    start = match.start()
    before = full[max(0, start - 10):start]
    if re.search(r"%\s*\(\s*$", before):
        return match.group(0)
    if re.match(r"\s*\(\s*[\d.,]+\s*%", full[match.end():]):
        return match.group(0)
    raw = match.group(1)
    value = Decimal(raw.replace(",", "")) / 100
    percent = format(value.normalize(), "f") if "." in raw else f"{value:.2f}"
    return f"{percent}% ({raw} bps)"


def _replace_13f(match: re.Match[str]) -> str:
    full = match.string
    before = full[max(0, match.start() - 25):match.start()]
    after = full[match.end():min(len(full), match.end() + 20)]
    if re.search(r"\bfilings?\s*\(?\s*$", before, re.I) or re.match(r"^\s*\)?\s*\bfilings?\b", after, re.I):
        return match.group(0)
    return _capitalize_at_boundary("quarterly portfolio filing (13F)", full, match.start())


def _plain_english(text: str) -> str:
    """Translate insider jargon, rewrite dialogue prefixes to third-person news, and remove quote clutter."""
    if not isinstance(text, str) or not text.strip():
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _MD_LINE_QUOTE_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split())
    cleaned = _MD_INLINE_QUOTE_RE.sub(" ", cleaned)
    if not cleaned:
        return ""

    speaker_label, body = _detach_speaker_prefix(cleaned)
    body = re.sub(r"^(?:>\s*)+(?=[A-Za-z\"'“‘(\[])", "", body).strip()

    # Strip any embedded raw "(Re: ...)" dialogue parentheticals completely.
    body = _RE_QUOTE_PARENS_RE.sub("", body).strip()
    if _RE_QUOTE_START_RE.match(body):
        return ""

    # Strip secondary-attribution clutter like "According to Bloomberg," and ", tells the FT".
    body = _OUTLET_ACCORDING_PREFIX_RE.sub("", body).strip()
    body = _OUTLET_TELLS_RE.sub("", body).strip()

    lead_in_kind = ""
    for _ in range(2):
        clarify_match = _CONVERSATIONAL_CLARIFY_LEAD_IN_RE.match(body)
        lead_match = clarify_match or _CONVERSATIONAL_LEAD_IN_RE.match(body)
        if not lead_match:
            break
        remainder = body[lead_match.end():].strip()
        if len(remainder) >= 15:
            if clarify_match and not lead_in_kind:
                lead_in_kind = "clarify"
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
    body = re.sub(r"(?<![\d.,])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*-?\s*bps\b", _replace_bps, body, flags=re.I)
    body = re.sub(
        r"(?<!\d)(?<!\d\s)\bbps\b",
        lambda m: _capitalize_at_boundary("basis points", m.string, m.start()),
        body,
        flags=re.I,
    )
    body = re.sub(r"\b(?:Form\s+)?13F\b(?!-)", _replace_13f, body, flags=re.I)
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
    for ticker, spoken in (
        ("GOOGL", "Alphabet"),
        ("GOOG", "Alphabet"),
        ("NVDA", "Nvidia"),
        ("AMZN", "Amazon"),
        ("MSFT", "Microsoft"),
        ("INTC", "Intel"),
        ("SNDK", "SanDisk"),
        ("AVGO", "Broadcom"),
        ("BABA", "Alibaba"),
        ("WDC", "Western Digital"),
        ("META", "Meta"),
        ("TSM", "TSMC"),
        ("MU", "Micron"),
    ):
        body = re.sub(
            rf"(?<![A-Za-z$-])\$?{ticker}(?![A-Za-z-])",
            lambda m, spoken=spoken: (
                m.group(0)
                if re.search(rf"\b{re.escape(spoken)}\s*\(\s*$", m.string[:m.start()], re.I)
                else spoken
            ),
            body,
        )
    body = re.sub(
        r"\bco-packaged optics(?:\s*\(\s*CPO\s*\))?",
        "optical links built into the chip package",
        body,
        flags=re.I,
    )
    body = re.sub(r"\bEMIB\b", "side-by-side chip links", body)
    body = re.sub(r"\bFoveros\b", "stacked-chip packages", body)

    body = _capitalize_sentence_start(body)
    body = " ".join(body.split()).strip()
    if not body:
        return speaker_label
    if speaker_label:
        return _format_speaker_heading(speaker_label, body, lead_in_kind=lead_in_kind)
    return body


def _clean_editorial_heading(value: str) -> str:
    """Clean whitespace/URLs from an LLM-written editorial heading without mangling prose."""
    cleaned = INLINE_URL.sub("", value or "")
    cleaned = cleaned.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return " ".join(cleaned.split()).strip()


def _clean_ntfy_headline(value: str) -> str:
    cleaned = INLINE_URL.sub("", value or "")
    cleaned = _NTFY_TRAILING_NOISE_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split())
    cleaned = re.sub(r"\s+and\s+[A-Za-z0-9]+-like\b[^—.]*$", "", cleaned).rstrip(" ,;")
    if cleaned.endswith(("...", "…")):
        trimmed = re.sub(r"\s*(?:,|;)\s*[^,;]{0,90}(?:\.\.\.|…)\s*$", "", cleaned).strip()
        if len(trimmed) >= 40:
            cleaned = trimmed
    return _plain_english(cleaned)


def _clean_ntfy_summary(value: str) -> str:
    cleaned = (value or "").replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _MD_LINE_QUOTE_RE.sub("", cleaned)
    cleaned = INLINE_URL.sub("", cleaned)
    cleaned = _NTFY_WP_TAIL_RE.sub("", cleaned)
    cleaned = _NTFY_HN_PREFIX_RE.sub("", cleaned)
    cleaned = _NTFY_TRAILING_NOISE_RE.sub("", cleaned)
    cleaned = _MD_INLINE_QUOTE_RE.sub(" ", cleaned)
    return " ".join(cleaned.split()).strip(" -–—|")


def _ends_sentence(text: str) -> bool:
    return bool(re.search(r"""[.!?]["'”’)\]]*$""", (text or "").strip()))


_DANGLING_DETAIL_END = re.compile(
    r"(?:[,:;–—-]|\b(?:a|an|the|and|or|but|nor|of|to|for|with|from|in|on|at|by|as|into|over|"
    r"under|its|their|our|new|including|across|other|more|additional|various|several|such|"
    r"shared|using|via|per|than|about|between|within|without|after|before|while|which|that|"
    r"who|whom|whose|this|these|those|some|any))\s*$",
    re.I,
)


def _detail_is_complete(text: str) -> bool:
    """Keep a finished clause. Drop a feed excerpt that stops mid-phrase."""
    cleaned = (text or "").strip()
    if _ends_sentence(cleaned):
        return True
    if len(cleaned) < 25 or _DANGLING_DETAIL_END.search(cleaned):
        return False
    return True


def _social_alert_source(alert: Alert) -> bool:
    source = (getattr(alert, "source", "") or "").casefold()
    if source.startswith(("x @", "x:", "truth social")) or " via nextreset" in source:
        return True
    host = (urlsplit(getattr(alert, "url", "") or "").hostname or "").lower()
    return host in {
        "x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com",
        "truthsocial.com", "www.truthsocial.com",
    }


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
            max_content = max(1, limit - 2)
            if len(prefix) > max_content:
                trimmed = text[:max_content]
                if not text[max_content].isspace():
                    trimmed = trimmed.rpartition(" ")[0] or trimmed
                prefix = trimmed.rstrip(" ,;:-–—")
            return (prefix + "…)") if prefix.count("(") > prefix.count(")") else (prefix + "…")
    return prefix + "…"


def _trim_clean_clause(sentence: str, limit: int) -> str:
    """Shorten an overlong sentence at a clean grammatical clause boundary without mid-sentence cutoff."""
    if len(sentence) <= limit:
        return sentence
    if limit < 45:
        return ""
    # Try natural clause split points from rightmost fitting candidate.
    best = ""
    for match in re.finditer(r"(?:;\s+|,\s+(?:which|while|where|after|before|including|although|though|and|but)\b|\s+[—–-]\s+)", sentence, re.I):
        cut = sentence[:match.start()].rstrip(" ,;:-–—")
        if 40 <= len(cut) <= limit - 1:
            if cut.count("(") == cut.count(")"):
                best = cut
    if best:
        return best if best[-1] in ".!?" else f"{best}."
    return ""


def _ntfy_content_words(text: str) -> set[str]:
    stripped = _NTFY_SPEAKER_PREFIX_RE.sub("", text or "").casefold()
    words: set[str] = set()
    for token in re.findall(r"\d+(?:\.\d+)+[a-z]?|\d+(?:\.\d+)?[x%bmk]|[a-z0-9]{3,}", stripped):
        if token in _NTFY_STOPWORDS:
            continue
        token = _NTFY_STEM_MAP.get(token, token)
        if token not in _NTFY_STEM_MAP:
            if len(token) > 5 and token.endswith("ies") and token != "series":
                token = token[:-3] + "y"
            elif len(token) > 4 and token.endswith("s") and not token.endswith(("ss", "us", "is")):
                token = token[:-1]
        if token not in _NTFY_STOPWORDS:
            words.add(token)
    return words


def _novel_clause(headline: str, sentence: str) -> str:
    """Keep the part of a lede that adds a fact the headline does not already state."""
    headline_words = _ntfy_content_words(headline)
    best = ""
    for part in _NOVEL_CLAUSE_SPLIT_RE.split(sentence or ""):
        clause = part.strip(" ,;:-–—")
        if len(clause) < 40:
            continue
        novel = _ntfy_content_words(clause) - headline_words
        if len(novel) < 4 or _detail_overlap(headline_words, clause) >= _BIDIRECTIONAL_OVERLAP_THRESHOLD:
            continue
        if len(clause) > len(best):
            best = clause
    if not best:
        return ""
    if best[0].isalpha() and best[0].islower():
        best = f"{best[0].upper()}{best[1:]}"
    if best[-1] not in ".!?":
        best = f"{best}."
    return best


def _detail_overlap(headline_words: set[str], detail: str) -> float:
    """Bidirectional overlap: rejects both short echoes and padded headline paraphrases."""
    detail_words = _ntfy_content_words(detail)
    if not detail_words:
        return 1.0
    if not headline_words:
        return 0.0
    shared = len(headline_words & detail_words)
    detail_ratio = shared / len(detail_words)
    if shared < 3 and len(headline_words) <= 4:
        return detail_ratio
    if detail_ratio <= 0.20 and (len(detail_words) - shared) >= 10:
        return detail_ratio
    headline_ratio = shared / len(headline_words)
    return max(headline_ratio, detail_ratio)


def _strip_repeated_headline_prefix(headline: str, detail: str) -> str:
    base_headline = _NTFY_SPEAKER_PREFIX_RE.sub("", headline).strip().rstrip(".…!?:;—–- ")
    if not base_headline:
        return detail
    if detail.casefold().startswith(base_headline.casefold()):
        remainder = detail[len(base_headline):].lstrip(" .,:;—–-!?")
        return remainder
    return detail


def _extract_unfamiliar_targets(headline: str, entity: str = "") -> list[str]:
    """Identify unfamiliar startups, products, or specialist orgs in a headline that need plain-English context."""
    if not headline:
        return []
    entity_words = {w.casefold() for w in re.findall(r"[A-Za-z0-9]{2,}", entity or "")}
    seen: set[str] = set()
    targets: list[str] = []
    for pattern in _TARGET_PATTERNS:
        for match in pattern.finditer(headline):
            raw_target = match.group("target").strip(" ,.;:!?\"'“”‘’()")
            if not raw_target:
                continue
            # Trim trailing common non-name words accidentally captured in multi-word spans.
            words = raw_target.split()
            while len(words) > 1 and words[-1].casefold() in {
                "ai", "to", "in", "on", "for", "at", "by", "as", "with", "from", "of",
                "is", "are", "was", "valued", "raises", "raised", "productivity", "software",
                "safety", "report", "traces", "chips",
            }:
                words.pop()
            target = " ".join(words).strip()
            if not target or len(target) < 2:
                continue
            key = target.casefold()
            if key in seen or key in _WELL_KNOWN_ENTITIES or key in entity_words:
                continue
            if len(words) == 1 and key in _NTFY_STOPWORDS:
                continue
            # Skip pure numbers or dollar amounts.
            if re.fullmatch(r"[\d$.,%bmk]+", key):
                continue
            seen.add(key)
            targets.append(target)
    return targets


_BIO_GLOSS_REJECT_RE = re.compile(
    r"\b(?:born\s+\d{4}|computer\s+scientist|businessperson|businesswoman|businessman|"
    r"entrepreneur|politician|actor|actress|singer|musician|professor|billionaire|journalist)\b",
    re.I,
)


def _clean_gloss_phrase(raw_gloss: str) -> str:
    gloss = " ".join((raw_gloss or "").split()).strip(" ,.;:!?\"'“”‘’()-–—")
    gloss = INLINE_URL.sub("", gloss).strip()
    if _BIO_GLOSS_REJECT_RE.search(gloss):
        return ""
    if gloss.count("(") > gloss.count(")"):
        gloss = gloss[:gloss.rfind("(")].rstrip(" ,;:-–—")
    if len(gloss) > 88:
        trimmed = _trim_clean_clause(gloss, 85).rstrip(".")
        gloss = trimmed if trimmed else gloss[:85].rsplit(" ", 1)[0].rstrip(" ,;:-–—")
    if gloss.count("(") > gloss.count(")"):
        gloss = gloss[:gloss.rfind("(")].rstrip(" ,;:-–—")
    return gloss


def _extract_appositive_from_summary(target: str, summary: str) -> str:
    """Scan fused article summary text for a crisp plain-English description of an unfamiliar entity."""
    if not target or not summary:
        return ""
    candidates = [target]
    if target.casefold().startswith("aws "):
        candidates.append(target[4:].strip())
    for name in candidates:
        escaped = re.escape(name)
        # 1. Appositive: "<Target>, a/an/the <what it does>,"
        m = re.search(
            rf"\b{escaped}\s*,\s*((?:a|an|the)\s+[^,.;:()\[\]]{{8,90}}?)(?:[,.;:]|\s+(?:that|which|has|had|is|was|will|confirmed|announced|said)\b|$)",
            summary,
            re.I,
        )
        if m:
            gloss = _clean_gloss_phrase(m.group(1))
            if len(gloss) >= 8:
                return gloss
        # 2. Copula / verb definition: "<Target> builds/develops/makes/is ..."
        m = re.search(
            rf"\b{escaped}\s+((?:is\s+(?:a|an|the)\s+|(?:builds?|develops?|makes?|creates?|provides?|offers?|operates?|designs?|supplies?)\s+)[^.;:()\[\]]{{8,90}}?)(?:[.;:]|$)",
            summary,
            re.I,
        )
        if m:
            gloss = _clean_gloss_phrase(m.group(1))
            if len(gloss) >= 8:
                return gloss
        # 3. Pre-modifier role: "Server maker Gigabyte confirmed..." / "independent AI safety evaluator METR"
        m = re.search(
            rf"\b((?:(?:an?|the)\s+)?(?:Taiwanese\s+|UK\s+|British\s+|US\s+)?(?:independent\s+AI\s+safety|quantum(?:\s+computing)?|AI|server|chip|hardware|software|cloud|biotech|robotics)\s+"
            rf"(?:maker|manufacturer|supplier|evaluator|startup|start-up|lab|company|platform|developer|suite))\s+{escaped}\b",
            summary,
            re.I,
        )
        if m:
            gloss = _clean_gloss_phrase(m.group(1))
            if len(gloss) >= 8:
                return gloss
    return ""


def _target_already_explained(headline: str, summary: str, target: str) -> bool:
    """Return True if the headline or summary already explains what *target* does."""
    if not target:
        return True
    escaped = re.escape(target)
    if re.search(rf"\b{escaped}\s*\([^)]{{6,}}\)", headline, re.I):
        return True
    if re.search(rf"\b{escaped}\s*,\s*(?:a|an|the|which)\s+", headline, re.I):
        return True
    if re.search(
        rf"\b{escaped}\s+(?:(?:productivity|office|workplace)\s+){{1,2}}(?:software|suite|apps?)\b",
        headline, re.I,
    ):
        return True
    if target.casefold() in _BUILTIN_ORG_GLOSSES:
        return True
    return bool(_extract_appositive_from_summary(target, summary))


def _format_gloss_sentence(target: str, gloss: str) -> str:
    """Format a fetched entity gloss into a clean definitional sentence for the summary pool."""
    cleaned = _clean_gloss_phrase(gloss)
    if not target or not cleaned:
        return ""
    first_word = cleaned.split(None, 1)[0]
    if first_word[0].isupper() and first_word.casefold() in {
        "server", "chip", "hardware", "software", "cloud", "quantum", "biotech",
        "robotics", "independent", "startup", "start-up", "research", "safety",
        "enterprise", "developer", "open-source", "autonomous", "clinical",
    }:
        cleaned = cleaned[0].lower() + cleaned[1:]

    if re.match(r"^(?:which|that)\s+", cleaned, re.I):
        cleaned = re.sub(r"^(?:which|that)\s+", "", cleaned, flags=re.I).strip()
    if _GLOSS_VERB_PREFIX_RE.match(cleaned) or re.match(r"^(?:is|are)\s+", cleaned, re.I):
        return f"{target} {cleaned}."
    if re.match(r"^(?:a|an|the)\s+", cleaned, re.I):
        return f"{target} is {cleaned}."
    article = "an" if re.match(r"^[aeiou](?!ni|s\b|k\b)", cleaned, re.I) else "a"
    return f"{target} is {article} {cleaned}."


_COUNTRY_NATIONALITY_PAIRS: tuple[tuple[str, str], ...] = (
    (r"\btaiwan(?:ese|['’]s)?\b", r"\btaiwanese\b|\bfrom\s+taiwan\b|,\s*taiwan\b"),
    (r"\b(?:u\.?k\.?|britain|british|united\s+kingdom)\b", r"\bbritish\b|,\s*(?:the\s+)?u\.?k\.?\b|\bin\s+(?:the\s+)?u\.?k\.?\b|\bu\.?k\.?\s+"),
    (r"\b(?:u\.?s\.?|america|american|united\s+states)\b", r"\bamerican\b|,\s*(?:the\s+)?u\.?s\.?\b|\bu\.?s\.?\s+"),
    (r"\b(?:china|chinese)\b", r"\bchinese\b|,\s*china\b"),
    (r"\b(?:japan|japanese)\b", r"\bjapanese\b|,\s*japan\b"),
    (r"\b(?:korea|korean|south\s+korea)\b", r"\b(?:south\s+)?korean\b|,\s*(?:south\s+)?korea\b"),
    (r"\b(?:france|french)\b", r"\bfrench\b|,\s*france\b"),
    (r"\b(?:germany|german)\b", r"\bgerman\b|,\s*germany\b"),
    (r"\b(?:israel|israeli)\b", r"\bisraeli\b|,\s*israel\b"),
    (r"\b(?:india|indian)\b", r"\bindian\b|,\s*india\b"),
)
_GENERIC_GLOSS_ROLE_WORDS = frozenset({
    "company", "firm", "startup", "computing", "tech", "technology", "maker",
    "developer", "provider", "platform", "business", "enterprise", "organization",
})


def _fix_indefinite_article(phrase: str) -> str:
    m = re.match(r"^(a|an)\s+(.+)$", phrase, re.I)
    if not m:
        return phrase
    rest = m.group(2).strip()
    if not rest:
        return ""
    article = "an" if re.match(r"^[aeiou](?!ni|s\b|k\b)", rest, re.I) else "a"
    return f"{article} {rest}"


def _strip_redundant_gloss_geo(headline: str, gloss: str) -> str:
    """Remove nationality/country adjectives from *gloss* when *headline* already states that country."""
    result = gloss
    for headline_pat, gloss_pat in _COUNTRY_NATIONALITY_PAIRS:
        if re.search(headline_pat, headline, re.I):
            result = re.sub(gloss_pat, "", result, flags=re.I)
    result = " ".join(result.split()).strip(" ,;:-–—")
    result = re.sub(r"\s+,", ",", result)
    return _fix_indefinite_article(result)


def _weave_entity_gloss(headline: str, target: str, gloss: str) -> str:
    """Weave a concise parenthetical plain-English explanation right after *target* in *headline*."""
    cleaned = _clean_gloss_phrase(gloss)
    if not headline or not target or not cleaned:
        return headline
    escaped = re.escape(target)
    # Never double-gloss if target already has a parenthetical or appositive right after it.
    if re.search(rf"\b{escaped}\s*(?:\(|,\s*(?:a|an|the|which)\b)", headline, re.I):
        return headline

    cleaned = _strip_redundant_gloss_geo(headline, cleaned)
    if len(cleaned) < 6:
        return headline

    # Skip gloss if >= 70% of its meaningful words are already in the headline.
    h_words = _ntfy_content_words(headline)
    g_words = _ntfy_content_words(cleaned)
    if not g_words or (h_words and len(h_words & g_words) / len(g_words) >= 0.70):
        return headline

    # If the headline already has an inline descriptor immediately before the target
    # (e.g. "UK quantum start-up Riverlane"), skip weaving generic "<same-domain> company based in <Place>"
    # glosses that add no concrete product/what-it-does detail.
    if (
        not _GLOSS_VERB_PREFIX_RE.match(cleaned)
        and re.search(
            rf"\b[A-Za-z0-9-]+\s+(?:start-?up|startup|maker|firm|company|lab)\s+{escaped}\b",
            headline,
            re.I,
        )
    ):
        without_loc = re.sub(
            r"\b(?:based|headquartered|located)\s+in\s+[A-Z][A-Za-z.\s-]{1,40}$",
            "",
            cleaned,
        ).strip(" ,;:-–—")
        substance_words = _ntfy_content_words(without_loc) - h_words - _GENERIC_GLOSS_ROLE_WORDS
        if not substance_words:
            return headline

    first_word = cleaned.split(None, 1)[0]
    if first_word[0].isupper() and first_word.casefold() in {
        "server", "chip", "hardware", "software", "cloud", "quantum", "biotech",
        "robotics", "independent", "startup", "start-up", "research", "safety",
        "enterprise", "developer", "open-source", "autonomous", "clinical",
    }:
        cleaned = cleaned[0].lower() + cleaned[1:]

    if re.match(r"^(?:which|that)\s+", cleaned, re.I):
        paren = f"({cleaned})"
    elif _GLOSS_VERB_PREFIX_RE.match(cleaned):
        paren = f"(which {cleaned})"
    elif re.match(r"^is\s+(?:a|an|the)\s+", cleaned, re.I):
        paren = f"({_fix_indefinite_article(re.sub(r'^is\s+', '', cleaned, flags=re.I))})"
    elif re.match(r"^(?:is|are)\s+", cleaned, re.I):
        paren = f"(which {cleaned})"
    elif re.match(r"^(?:a|an|the)\s+", cleaned, re.I):
        paren = f"({_fix_indefinite_article(cleaned)})"
    else:
        article = "an" if re.match(r"^[aeiou](?!ni|s\b|k\b)", cleaned, re.I) else "a"
        paren = f"({article} {cleaned})"

    match = re.search(rf"\b{escaped}\b", headline, re.I)
    if not match:
        return headline
    # Never split possessive "AWS Quick's" awkwardly as "AWS Quick (a ...)'s".
    after = headline[match.end():]
    if after.startswith(("'s", "’s")):
        return headline
    return f"{headline[:match.end()]} {paren}{after}"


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


def _has_broken_quotes(sentence: str) -> bool:
    if sentence.count('"') % 2 == 1:
        return True
    if sentence.count("“") != sentence.count("”"):
        return True
    return False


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
        words = re.findall(r"[A-Za-z]{3,}", sentence)
        if len(sentence) < 50 or len(words) < 8:
            return 0.0
        # A plain factual sentence is still the explanation when the feed has no number.
        score = 1.0
    hype_hits = len(_DETAIL_HYPE_RE.findall(sentence))
    score -= hype_hits * 2.0
    is_vague_lede = bool(_DETAIL_VAGUE_LEDE_RE.search(sentence)) and num_hits == 0
    if is_vague_lede:
        return 0.0
    if position >= 1 and _DETAIL_DANGLING_VERB_REF_RE.search(sentence[:55]):
        score -= 3.0
    if position >= 1 and _DETAIL_DANGLING_PRONOUN_START_RE.match(sentence):
        score -= 3.0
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
        score += 1.5
    elif position == 1:
        score += 1.0
    elif position == 2:
        score += 0.5
    elif position == 4:
        score -= 1.2
    elif position >= 5:
        score -= 2.5
    if _DISCOURSE_OPENER_RE.match(sentence):
        score -= 2.5
    return score


def _select_best_detail(
    headline: str,
    raw_summary: str,
    *,
    max_chars: int = NTFY_BODY_MAX_CHARS,
    max_sentences: int = 1,
    require_complete: bool = False,
) -> str:
    """Pick the highest-substance factual clause, rejecting PR fluff, anecdotes, and headline echoes."""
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
        if _DETAIL_COPYPASTE_REJECT_RE.search(raw_sentence):
            continue
        if _has_broken_quotes(raw_sentence):
            continue
        sentence = _rewrite_first_person_detail(_plain_english(raw_sentence))
        if len(sentence) < 20:
            continue
        if sentence.rstrip(' "\'”’').endswith(":"):
            continue
        if _NTFY_FLUFF_RE.search(sentence) or _DETAIL_COPYPASTE_REJECT_RE.search(sentence):
            continue
        if _FILING_METADATA_RE.search(sentence):
            continue
        if sentence.rstrip(' "\'”’)]').endswith(("...", "…")) or sentence.lstrip(' "\'“‘([').startswith(("...", "…")):
            continue
        if _detail_overlap(headline_words, sentence) >= _BIDIRECTIONAL_OVERLAP_THRESHOLD:
            sentence = _novel_clause(headline, sentence)
            if (
                not sentence
                or _detail_overlap(headline_words, sentence) >= _BIDIRECTIONAL_OVERLAP_THRESHOLD
                or _NTFY_FLUFF_RE.search(sentence)
            ):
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

    if require_complete:
        # Prefer a complete sentence that fits entirely inside max_chars without mid-sentence cutoff.
        fitting = [
            item for item in deduped
            if len(item[2]) <= max_chars and _detail_is_complete(item[2])
        ]
        if fitting:
            chosen = [fitting[0]]
            if max_sentences >= 2 and len(fitting) >= 2:
                best = fitting[0]
                for runner_up in fitting[1:]:
                    pair = sorted([best, runner_up], key=lambda item: item[1])
                    combined = _join_detail_sentences([pair[0][2], pair[1][2]])
                    if len(combined) <= max_chars:
                        chosen = pair
                        break
            detail = _join_detail_sentences([item[2] for item in chosen])
            if len(detail) >= 25 and _detail_overlap(headline_words, detail) < _BIDIRECTIONAL_OVERLAP_THRESHOLD:
                return detail
            return ""
        # Fallback: trim top-scoring sentence at a clean grammatical clause boundary.
        for item in deduped:
            if len(item[2]) <= max_chars and not _detail_is_complete(item[2]):
                continue
            clause = _trim_clean_clause(item[2], max_chars)
            if clause and len(clause) >= 25 and _detail_overlap(headline_words, clause) < _BIDIRECTIONAL_OVERLAP_THRESHOLD:
                return clause
        return ""

    chosen = [deduped[0]]
    if max_sentences >= 2 and len(deduped) >= 2:
        best = deduped[0]
        for runner_up in deduped[1:]:
            pair = sorted([best, runner_up], key=lambda item: item[1])
            combined = _join_detail_sentences([pair[0][2], pair[1][2]])
            if len(combined) <= max_chars:
                chosen = pair
                break

    detail = _join_detail_sentences([item[2] for item in chosen])
    if len(detail) < 25 or _detail_overlap(headline_words, detail) >= _BIDIRECTIONAL_OVERLAP_THRESHOLD:
        return ""
    trimmed = _trim_at_boundary(detail, max_chars)
    return trimmed if len(trimmed) >= 25 else ""


_CHEAP_PHONE_LINE = re.compile(
    r"\bmajor corporate event\b|"
    r"\baggregate principal amount\b|"
    r"\bprivate unregistered\b|\bunregistered offering\b|"
    r"\btone at the top\b|"
    r"\bfaults its own bosses\b|"
    r"\bmaterial weakness(?:es)?\b|"
    r"^why\b|"
    r"\bplays down\b|"
    r"\bpackaging push\b|"
    r"\baccelerat(?:e|es|ing) development\b|"
    r"\bEMIB\b|\bFoveros\b|"
    r"\breportedly\b.{0,80}\b(?:consider|considering)\b",
    re.I,
)


def phone_line_is_cheap(text: str) -> bool:
    """A phone line that still names a vibe, a lecture, or a filing cover is not ready to send."""
    cleaned = " ".join((text or "").split())
    if not cleaned:
        return True
    if re.search(r"\b(?:to|of|for|with|into|about|against|over)\s+\w+(?:\.\.\.|…)\s*$", cleaned):
        return True
    return _CHEAP_PHONE_LINE.search(cleaned) is not None


def _synthesize_elaborate_heading(alert: Alert) -> str:
    """Build ONE single cohesive, elaborate, plain-English heading (<= 320 chars, zero newlines)."""
    plain = plain_event_text(getattr(alert, "entity", ""), f"{alert.title} {getattr(alert, 'summary', '') or ''}")
    if plain:
        return _trim_at_boundary(plain, NTFY_BODY_MAX_CHARS)
    headline = _clean_ntfy_headline(alert.title) or f"{alert.entity} {alert.category} update"
    if re.search(r"\bmajor corporate event\b", headline, re.I):
        return ""
    if re.match(r"^(?:today\s+)?we\b", headline, re.I) and _social_alert_source(alert):
        speaker = "Google" if alert.entity == "Alphabet / Google" else (alert.entity or "").strip()
        if speaker:
            rewritten = _format_speaker_heading(speaker, headline)
            if rewritten:
                headline = rewritten
    raw_summary = getattr(alert, "summary", "") or ""

    # 1. Weave at most one concise inline plain-English gloss for an unfamiliar startup/org/product.
    detail_summary = raw_summary
    targets = _extract_unfamiliar_targets(headline, getattr(alert, "entity", ""))
    for target in targets:
        extracted_gloss = _extract_appositive_from_summary(target, raw_summary)
        gloss = extracted_gloss or _BUILTIN_ORG_GLOSSES.get(target.casefold(), "")
        if not gloss:
            continue
        # Remove bare definitional gloss lines ("<Target> is a/an ...") from the detail pool so a skipped
        # or already-woven entity gloss never leaks awkwardly onto the " — " elaboration tail.
        if extracted_gloss:
            bare_gloss_re = re.compile(
                rf"^{re.escape(target)}\s+(?:is\s+(?:a|an|the)\s+|(?:builds?|develops?|makes?|creates?|provides?|offers?)\s+)[^.!?]+\.?$",
                re.I,
            )
            detail_summary = "\n".join(
                line for line in detail_summary.splitlines()
                if not bare_gloss_re.match(line.strip())
            )
        candidate = _weave_entity_gloss(headline, target, gloss)
        if candidate != headline and len(candidate) <= NTFY_BODY_MAX_CHARS:
            headline = candidate
            break

    if len(headline) > NTFY_BODY_MAX_CHARS:
        return _trim_at_boundary(headline, NTFY_BODY_MAX_CHARS)

    if not detail_summary.strip():
        return _trim_at_boundary(headline, NTFY_HEADLINE_MAX_CHARS) if len(headline) > NTFY_HEADLINE_MAX_CHARS and not targets else headline

    # 2. Append at most ONE genuinely additive, concrete factual clause cleanly with " — ".
    headline_base = headline.rstrip()
    last_word = headline_base.rsplit(None, 1)[-1].casefold() if headline_base else ""
    if headline_base.endswith(".") and last_word not in _NTFY_ABBREVIATIONS:
        headline_join = headline_base[:-1].rstrip()
    else:
        headline_join = headline_base

    remaining = NTFY_BODY_MAX_CHARS - len(headline_join) - 3
    if remaining < 35:
        return headline

    detail = _select_best_detail(
        headline,
        detail_summary,
        max_chars=remaining,
        max_sentences=1,
        require_complete=True,
    )
    if not detail:
        return headline
    detail = re.sub(
        r"\s*(?:[—–]|,|\.\s+)\s*(?:and\s+)?(?:it['’]s|we['’]re|we are) "
        r"(?:only |just )+getting started[.!]?\s*$", ".", detail, flags=re.I,
    )
    detail = re.sub(r"\s+[—–]\s+", ": ", detail)
    return f"{headline_join} — {detail}"


NTFY_EDITORIAL_BODY_MAX_CHARS = 500


def _ntfy_body(alert: Alert) -> str:
    if getattr(alert, "editorial", False):
        editorial = _clean_editorial_heading(alert.title)
        if editorial:
            return _trim_at_boundary(editorial, NTFY_EDITORIAL_BODY_MAX_CHARS)
    return _synthesize_elaborate_heading(alert)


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


NTFY_SEQUENCE_ID = re.compile(r"^[-_A-Za-z0-9]{1,64}$")
NTFY_DELETE_TIMEOUT_SECONDS = 5.0


def _new_ntfy_sequence_id() -> str:
    """A fresh ID per alert; reusing a deleted ID would bring that alert back on the phone."""
    return "a" + uuid4().hex[:20]


# Old-alert deletes share the send spacing; cap their wall time so a run never nears the job timeout.
NTFY_CLEANUP_BUDGET_SECONDS = 20


def _ntfy_message_url(topic_url: str, seq_id: str) -> str:
    parts = urlsplit(topic_url)
    return urlunsplit(parts._replace(path=parts.path.rstrip("/") + "/" + seq_id, fragment=""))


def _ntfy_actions(delete_url: str, token: str = "") -> str:
    """One "Done" button: the phone itself sends DELETE for this alert, removing it from the drawer and the app."""
    action = f"http, Done, {delete_url}, method=DELETE, clear=true"
    if token and not re.search(r'[,;"\'\s]', token):
        action += f", headers.Authorization=Bearer {token}"
    return action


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
        # Every chunk of one alert shares a group so a single "Done" tap removes all of them.
        group_key = "alert:" + sha256(repr(alert.keys).encode("utf-8")).hexdigest()[:32]
        post_attempted = False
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
                                    notice_id = self._telegram_post("Alert limit reached. Further alerts will be retried later.")
                                except DeliveryError as notice_error:
                                    if not notice_error.uncertain:
                                        state.reject_telegram_cap_notice(claim)
                                else:
                                    self._record_telegram_message(state, notice_id, "notice:" + claim)
                        raise DeliveryDeferred(str(error), uncertain=False) from None
                    try:
                        post_attempted = True
                        message_id = self._telegram_post(chunk)
                    except DeliveryError as error:
                        if not error.uncertain:
                            state.reject_telegram_attempt(attempt)
                        raise
                    self._record_telegram_message(state, message_id, group_key)
                    if len(chunks) > 1:
                        part_claim = state.claim("telegram-part", part_key, now)
                        if part_claim:
                            state.complete(part_claim)
        except (sqlite3.Error, OSError):
            raise DeliveryError("Telegram safety state is unavailable.", uncertain=post_attempted) from None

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

    def _record_telegram_message(self, state: AlertState, message_id: int, group_key: str) -> None:
        try:
            state.record_telegram_message(
                self.settings.telegram_chat_id, message_id, group_key, datetime.now(timezone.utc).timestamp()
            )
        except sqlite3.Error:
            LOG.warning("Telegram message ID could not be recorded for later cleanup.")

    def _telegram_post(self, text: str) -> int:
        endpoint = f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/sendMessage"
        for attempt in range(3):
            try:
                response = requests.post(
                    endpoint,
                    json={"chat_id": self.settings.telegram_chat_id, "text": text,
                          "link_preview_options": {"is_disabled": True},
                          "reply_markup": TELEGRAM_DONE_KEYBOARD},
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
                # Long flood waits are left to the next poll instead of stalling the run.
                if type(retry_after) is int and 0 <= retry_after <= TELEGRAM_MAX_RETRY_AFTER_SECONDS and attempt < 2:
                    sleep(retry_after)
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
                return result["message_id"]
            raise DeliveryError("Telegram returned an unconfirmed response.", uncertain=True)

    def cleanup_telegram(self) -> dict[str, int] | None:
        """Delete Telegram alerts the user marked Done, then alerts past TELEGRAM_DELETE_AFTER_HOURS.

        Bots cannot see read receipts, so a tap on the inline "Done" button is the read signal.
        Best effort: never raises, bounded by a per-run delete cap and short timeouts.
        """
        try:
            self.settings.validate_telegram()
        except ConfigurationError:
            return None
        summary = {"taps": 0, "deleted": 0, "expired": 0, "failed": 0, "ignored": 0}
        try:
            with AlertState(self.settings.state_path) as state:
                budget = [TELEGRAM_CLEANUP_MAX_DELETES]
                if self._telegram_process_taps(state, summary, budget):
                    hours = min(max(int(self.settings.telegram_delete_after_hours), 0), 47)
                    if hours:
                        self._telegram_delete_old(state, summary, budget, hours)
        except (sqlite3.Error, OSError):
            LOG.warning("Telegram cleanup skipped: safety state is unavailable.")
            return None
        except Exception as error:  # Cleanup must never break the alert run.
            LOG.warning("Telegram cleanup stopped (%s).", type(error).__name__)
            return None
        LOG.info(
            "Telegram cleanup | done taps %d | deleted %d | past delete window %d | failed %d | ignored updates %d.",
            summary["taps"], summary["deleted"], summary["expired"], summary["failed"], summary["ignored"],
        )
        return summary

    def _telegram_call(self, method: str, payload: dict) -> tuple[int, dict] | None:
        endpoint = f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/{method}"
        try:
            response = requests.post(
                endpoint, json=payload, allow_redirects=False,
                timeout=min(float(self.settings.http_timeout), TELEGRAM_CLEANUP_TIMEOUT),
            )
        except requests.exceptions.RequestException:
            return None
        try:
            body = response.json()
        except ValueError:
            body = {}
        return response.status_code, body if isinstance(body, dict) else {}

    def _telegram_delete(self, message_id: int) -> bool | None:
        """True when the message is gone, False to retry on a later run, None to stop this run."""
        reply = self._telegram_call(
            "deleteMessage", {"chat_id": self.settings.telegram_chat_id, "message_id": int(message_id)}
        )
        if reply is None:
            return None
        status, body = reply
        if 200 <= status < 300 and body.get("ok") is True:
            return True
        if status == 429:
            return None
        description = str(body.get("description") or "").lower()
        # Already removed by hand, or past the 48-hour window: nothing left to do.
        if status == 400 and ("not found" in description or "can't be deleted" in description):
            return True
        return False

    def _telegram_delete_ids(self, state: AlertState, message_ids, summary, budget, now: float) -> bool:
        removed = []
        keep_going = True
        for message_id in message_ids:
            if budget[0] <= 0:
                keep_going = False
                break
            budget[0] -= 1
            result = self._telegram_delete(message_id)
            if result is None:
                summary["failed"] += 1
                keep_going = False
                break
            if result:
                removed.append(message_id)
            else:
                summary["failed"] += 1
        if removed:
            state.mark_telegram_deleted(self.settings.telegram_chat_id, removed, now)
            summary["deleted"] += len(removed)
        return keep_going

    def _telegram_process_taps(self, state: AlertState, summary, budget) -> bool:
        offset = state.telegram_update_offset()
        payload = {"limit": 100, "timeout": 0, "allowed_updates": ["callback_query"]}
        if offset > 0:
            payload["offset"] = offset
        reply = self._telegram_call("getUpdates", payload)
        if reply is None:
            LOG.warning("Telegram cleanup could not read button taps.")
            return False
        status, body = reply
        if status == 409:
            LOG.warning("Telegram button taps are unavailable while a webhook or another listener is active.")
            return True
        updates = body.get("result")
        if not (200 <= status < 300 and body.get("ok") is True and isinstance(updates, list)):
            LOG.warning("Telegram getUpdates failed (HTTP %d).", status)
            return True
        allowed = self.settings.telegram_allowed_chat_id
        next_offset = offset
        keep_going = True
        for update in sorted((u for u in updates if isinstance(u, dict) and type(u.get("update_id")) is int),
                             key=lambda u: u["update_id"]):
            query = update.get("callback_query")
            message = query.get("message") if isinstance(query, dict) else None
            chat = message.get("chat") if isinstance(message, dict) else None
            sender = query.get("from") if isinstance(query, dict) else None
            if not (
                isinstance(chat, dict) and isinstance(sender, dict)
                and str(chat.get("id")) == allowed and str(sender.get("id")) == allowed
                and query.get("data") == TELEGRAM_DONE_CALLBACK and type(message.get("message_id")) is int
            ):
                summary["ignored"] += 1
                next_offset = max(next_offset, update["update_id"] + 1)
                continue
            summary["taps"] += 1
            group = state.telegram_group_messages(self.settings.telegram_chat_id, message["message_id"])
            if not self._telegram_delete_ids(state, group, summary, budget, time()):
                # Leave this tap unconfirmed so the next run finishes it.
                keep_going = False
                break
            next_offset = max(next_offset, update["update_id"] + 1)
            if isinstance(query.get("id"), str):
                self._telegram_call("answerCallbackQuery", {"callback_query_id": query["id"]})
        if next_offset != offset:
            state.set_telegram_update_offset(next_offset)
        return keep_going

    def _telegram_delete_old(self, state: AlertState, summary, budget, hours: int) -> None:
        now = time()
        rows = state.telegram_messages_due(
            self.settings.telegram_chat_id, now - hours * 3600, budget[0] + 200
        )
        # Past the 48-hour window Telegram refuses the delete, so stop tracking those.
        stale = [mid for mid, sent in rows if sent <= now - TELEGRAM_DELETE_WINDOW_SECONDS + 60]
        if stale:
            state.mark_telegram_deleted(self.settings.telegram_chat_id, stale, now)
            summary["expired"] += len(stale)
        fresh = [mid for mid, sent in rows if sent > now - TELEGRAM_DELETE_WINDOW_SECONDS + 60]
        self._telegram_delete_ids(state, fresh, summary, budget, now)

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
            seq_id = _new_ntfy_sequence_id()
            delete_url = _ntfy_message_url(self.settings.ntfy_url, seq_id)
            delete_url.encode("ascii")
            headers["X-Sequence-ID"] = seq_id
            headers["X-Actions"] = _ntfy_actions(delete_url, self.settings.ntfy_token)
            fallback_limit = NTFY_EDITORIAL_BODY_MAX_CHARS if getattr(alert, "editorial", False) else NTFY_BODY_MAX_CHARS
            body_text = _ntfy_body(alert).strip() or _one_line(alert.title, fallback_limit)
            body = body_text.encode("utf-8")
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
                state.record_ntfy_sent(seq_id, self.settings.ntfy_url, time())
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
                        state.forget_ntfy_sent(seq_id)
                    raise
        except (sqlite3.Error, OSError):
            raise DeliveryError("ntfy safety state is unavailable.", uncertain=post_attempted) from None

        if response.get("event") != "message" or not response.get("id"):
            raise DeliveryError("ntfy returned an unconfirmed response.", uncertain=True)

    def cleanup_ntfy(self, *, dry_run: bool = False, now: float | None = None) -> tuple[int, int, int]:
        """Delete this bot's ntfy alerts older than NTFY_DELETE_AFTER_HOURS from the phone.

        Returns (deleted, failed, due). Never raises; a dry run only counts what is due.
        """
        settings = self.settings
        hours = getattr(settings, "ntfy_delete_after_hours", 0)
        cap = getattr(settings, "ntfy_delete_max_per_run", 0)
        if "ntfy" not in settings.notification_channels or not settings.ntfy_url or hours <= 0 or cap <= 0:
            return 0, 0, 0
        if dry_run and not settings.state_path.exists():
            return 0, 0, 0
        clock = time() if now is None else now
        deleted = failed = 0
        due: list[str] = []
        headers = {"Authorization": f"Bearer {settings.ntfy_token}"} if settings.ntfy_token else {}
        timeout = min(float(settings.http_timeout), NTFY_DELETE_TIMEOUT_SECONDS)
        try:
            with AlertState(settings.state_path) as state:
                due = state.ntfy_due_for_delete(settings.ntfy_url, clock - hours * 3600, cap)
                if dry_run:
                    if due:
                        LOG.info("Dry run: %d old ntfy alert(s) would be removed from the phone.", len(due))
                    return 0, 0, len(due)
                deadline = monotonic() + NTFY_CLEANUP_BUDGET_SECONDS
                for seq_id in due:
                    if monotonic() > deadline:
                        LOG.info("ntfy cleanup time budget used; remaining old alerts will be removed next run.")
                        break
                    if not NTFY_SEQUENCE_ID.match(seq_id):
                        state.mark_ntfy_deleted(seq_id, clock)
                        continue
                    try:
                        attempt = self._reserve_ntfy_attempt(state, settings.ntfy_url)
                    except NtfyLimitError:
                        LOG.info("ntfy rate budget reached; remaining old alerts will be removed next run.")
                        break
                    try:
                        response = requests.delete(
                            _ntfy_message_url(settings.ntfy_url, seq_id),
                            headers=headers,
                            timeout=timeout,
                            allow_redirects=False,
                        )
                    except requests.exceptions.ConnectTimeout:
                        state.reject_ntfy_attempt(attempt)
                        failed += 1
                        break
                    except requests.exceptions.ConnectionError as err:
                        if "NewConnectionError" in repr(err):
                            state.reject_ntfy_attempt(attempt)
                            failed += 1
                            break
                        failed += 1
                        continue
                    except requests.exceptions.RequestException:
                        failed += 1
                        continue
                    status = response.status_code
                    if 200 <= status < 300 or status in {404, 410}:
                        state.mark_ntfy_deleted(seq_id, clock)
                        deleted += 1
                        continue
                    failed += 1
                    if status in {401, 403, 429}:
                        if status in {401, 403}:
                            state.reject_ntfy_attempt(attempt)
                        break
                    if 400 <= status < 500:
                        state.reject_ntfy_attempt(attempt)
        except Exception as error:  # cleanup must never break a poll
            LOG.warning("ntfy cleanup stopped early (%s).", type(error).__name__)
        if due:
            LOG.info(
                "ntfy cleanup: removed %d old alert(s) from the phone, %d failed, %d due (older than %dh).",
                deleted, failed, len(due), hours,
            )
        return deleted, failed, len(due)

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
            except requests.exceptions.ConnectionError as error:
                # DNS failure or refused connection: nothing reached the server, so retry next poll.
                reason = getattr(error.args[0] if error.args else None, "reason", None)
                if isinstance(reason, NewConnectionError):
                    raise DeliveryError(f"{service} could not be reached.", uncertain=False) from None
                raise DeliveryError(f"{service} request ended without confirmation.", uncertain=True) from None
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
