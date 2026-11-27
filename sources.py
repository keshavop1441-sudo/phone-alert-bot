"""Read-only news, filings, posts, and earnings sources."""

import calendar
import json
import logging
import random
import re
import threading
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from functools import partial
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import feedparser
import requests

from config import MAJOR_NEWS_MAX_AGE_MINUTES, SOCIAL_ACCOUNTS, WATCHLIST, Settings
from macro import macro_candidates
from models import Candidate, EarningsEvent

LOG = logging.getLogger(__name__)
Source = tuple[str, Callable[[datetime], list[Candidate | EarningsEvent]]]

# Published by the SEC at https://www.sec.gov/files/company_tickers.json.
SEC_CIKS = {
    1045810: "NVDA", 1018724: "AMZN", 1652044: "GOOGL", 789019: "MSFT", 1326801: "META",
    2488: "AMD", 50863: "INTC", 723125: "MU", 2023554: "SNDK",
    106040: "WDC", 1046179: "TSM", 1730168: "AVGO", 1577552: "BABA", 2130357: "ANT",
}
CURRENT_FILINGS = "https://www.sec.gov/cgi-bin/browse-edgar"
REGULATOR_FEEDS = (
    ("SEC Litigation Releases", "https://www.sec.gov/enforcement-litigation/litigation-releases/rss"),
    ("SEC Administrative Proceedings", "https://www.sec.gov/enforcement-litigation/administrative-proceedings/rss"),
    ("SEC Press Releases", "https://www.sec.gov/news/pressreleases.rss"),
)
OFFICIAL_FEEDS = (
    ("OpenAI News", "https://openai.com/news/rss.xml", "OpenAI"),
    ("Google DeepMind Blog", "https://deepmind.google/blog/rss.xml", "Alphabet / Google"),
    ("Google AI Blog", "https://blog.google/innovation-and-ai/technology/ai/rss/", "Alphabet / Google"),
    ("Google Gemini Blog", "https://blog.google/products/gemini/rss/", "Alphabet / Google"),
    ("Anthropic Release Notes", "https://platform.claude.com/docs/en/release-notes/feed.xml", "Anthropic"),
    ("Amazon News", "https://www.aboutamazon.com/news.rss", "Amazon"),
    ("AWS News", "https://www.aboutamazon.com/news/aws.rss", "Amazon"),
    ("Nvidia Press Releases", "https://nvidianews.nvidia.com/cats/press_release.xml", "Nvidia"),
    ("Nvidia Blog", "https://blogs.nvidia.com/feed/", "Nvidia"),
    ("Nvidia Investor Press Releases", "https://investor.nvidia.com/rss/pressrelease.aspx", "Nvidia"),
    ("Meta Newsroom", "https://about.fb.com/news/feed/", "Meta"),
    ("Meta Investor Press Releases", "https://investor.atmeta.com/rss/pressrelease.aspx", "Meta"),
    ("Microsoft Blog", "https://blogs.microsoft.com/feed/", "Microsoft"),
    ("AMD Press Releases", "https://ir.amd.com/news-events/press-releases/rss", "AMD"),
    ("Intel Press Releases", "https://www.intc.com/news-events/press-releases/rss", "Intel"),
    ("Micron Press Releases", "https://investors.micron.com/rss/pressrelease.aspx", "Micron"),
    ("SK Hynix Newsroom", "https://news.skhynix.com/feed/", "SK Hynix"),
    ("Samsung Newsroom", "https://news.samsung.com/global/feed", "Samsung"),
    ("OpenAI gpt-oss Releases", "https://github.com/openai/gpt-oss/releases.atom", "OpenAI"),
    ("DeepSeek-V3 Releases", "https://github.com/deepseek-ai/DeepSeek-V3/releases.atom", "DeepSeek"),
)
OFFICIAL_MACRO_FEEDS = (
    ("Federal Reserve Monetary Policy", "https://www.federalreserve.gov/feeds/press_monetary.xml", "Fed Rate"),
    ("BLS Consumer Price Index", "https://www.bls.gov/feed/cpi.rss", "US Inflation"),
    ("BEA Personal Income and Outlays", "https://apps.bea.gov/rss/rss.xml", "US Inflation"),
)
OFFICIAL_MACRO_HOSTS = frozenset({
    "www.federalreserve.gov", "federalreserve.gov", "www.bls.gov", "bls.gov",
    "www.bea.gov", "bea.gov", "apps.bea.gov",
})
STATUS_FEEDS = (
    ("OpenAI Status", "https://status.openai.com/api/v2/incidents.json", "OpenAI"),
    ("Claude Status", "https://status.claude.com/api/v2/incidents.json", "Anthropic"),
)
OFFICIAL_MIRROR_FEEDS = (
    ("Anthropic News", "https://raw.githubusercontent.com/Olshansk/rss-feeds/main/feeds/feed_anthropic_news.xml", "Anthropic"),
    ("Anthropic Research", "https://raw.githubusercontent.com/Olshansk/rss-feeds/main/feeds/feed_anthropic_research.xml", "Anthropic"),
    ("Anthropic Engineering", "https://raw.githubusercontent.com/Olshansk/rss-feeds/main/feeds/feed_anthropic_engineering.xml", "Anthropic"),
)
ISSUER_EVENT_FEEDS = {
    "NVDA": "https://investor.nvidia.com/rss/event.aspx",
    "META": "https://investor.atmeta.com/rss/event.aspx",
}
HF_ORGS = {
    "deepseek-ai": "DeepSeek", "Qwen": "Alibaba", "moonshotai": "Moonshot AI",
    "zai-org": "Zhipu AI", "nvidia": "Nvidia", "google": "Alphabet / Google", "meta-llama": "Meta",
}
NEWS_GROUP_QUERIES = {
    "Nvidia": (("Nvidia", '"Nvidia" OR "NVDA"'),),
    "Amazon": (("Amazon", '"Amazon" OR "AMZN" OR "AWS" OR "Amazon Web Services"'),),
    "Alphabet and DeepMind": (("Alphabet / Google", '"Google" OR "Alphabet" OR "DeepMind" OR "GOOGL"'),),
    "Microsoft": (("Microsoft", '"Microsoft" OR "MSFT" OR "Azure"'),),
    "Meta": (("Meta", '"Meta Platforms" OR "Meta AI" OR "Llama"'),),
    "AMD": (("AMD", '"AMD" OR "Advanced Micro Devices"'),),
    "Intel": (("Intel", '"Intel" OR "INTC"'),),
    "Micron and Broadcom": (
        ("Micron", '"Micron"'),
        ("Broadcom", '"Broadcom" OR "AVGO"'),
    ),
    "SanDisk and Western Digital": (
        ("SanDisk", '"SanDisk" OR "SNDK"'),
        ("Western Digital", '"Western Digital" OR "WDC"'),
    ),
    "SK Hynix": (("SK Hynix", '"SK Hynix"'),),
    "Samsung and TSMC": (
        ("Samsung", '"Samsung Electronics" OR "Samsung Semiconductor" OR "Samsung Foundry"'),
        ("TSMC", '"TSMC" OR "Taiwan Semiconductor"'),
    ),
    "OpenAI": (("OpenAI", '"OpenAI"'),),
    "US AI labs": (
        ("Anthropic", '"Anthropic"'),
        ("Thinking Machines Lab", '"Thinking Machines Lab" OR "Mira Murati"'),
        ("xAI", '"xAI"'),
    ),
    "DeepSeek and Alibaba": (
        ("DeepSeek", '"DeepSeek"'),
        ("Alibaba", '"Alibaba" OR "Qwen"'),
    ),
    "Moonshot and Zhipu": (
        ("Moonshot AI", '"Moonshot AI" OR "Kimi"'),
        ("Zhipu AI", '"Zhipu AI" OR "Z.ai"'),
        ("ByteDance", '"ByteDance"'),
    ),
}
NEWS_GROUPS = {
    group: " OR ".join(fragment for _, fragment in entries)
    for group, entries in NEWS_GROUP_QUERIES.items()
}
NEWS_TRIGGER_TERMS = (
    'acquires OR acquisition OR merger OR "billion" OR partnership OR contract OR deal OR '
    'invests OR investment OR funding OR valuation OR IPO OR '
    'earnings OR guidance OR buyback OR dividend OR CEO OR '
    'layoffs OR outage OR disruption OR breach OR ransomware OR lawsuit OR '
    'tariff OR sanctions OR "export controls" OR antitrust'
)
CHIP_INFRA_TRIGGER_TERMS = (
    'Blackwell OR Rubin OR HBM OR HBM4 OR foundry OR 2nm OR 18A OR "data center" OR '
    '"AI chip" OR GPU OR TPU OR Trainium OR MI350 OR MI400 OR NAND OR DRAM OR '
    '"mass production" OR capex OR "export controls" OR "chip ban" OR "halts shipments" OR "server shipments"'
)
AI_PRODUCT_TRIGGER_TERMS = (
    'launches OR unveils OR introduces OR releases OR "new model" OR "model release" OR '
    '"open weights" OR benchmark OR Claude OR Gemini OR GPT OR Codex OR Llama OR Qwen OR '
    'DeepSeek OR Kimi OR GLM OR Inkling OR "API pricing" OR "price cut" OR outage'
)
AI_USAGE_TRIGGER_TERMS = (
    '"quota reset" OR "resets quota" OR "resetting Gemini quota" OR "usage allowance" OR '
    '"usage limits" OR "rate limits" OR "banked reset" OR "billing mistake" OR "free tier"'
)
COMPANY_CATALYST_NEWS_GROUPS = (
    (
        "AI Tool Usage",
        (
            ("Alphabet / Google", '"Antigravity" OR "Gemini CLI" OR "Gemini API"'),
            ("OpenAI", '"OpenAI" OR "ChatGPT" OR "Codex"'),
            ("Anthropic", '"Claude Code" OR "Anthropic"'),
        ),
        AI_USAGE_TRIGGER_TERMS,
    ),
    (
        "Semiconductors & AI Chips",
        (
            ("Nvidia", '"Nvidia" OR "NVDA"'),
            ("AMD", '"AMD" OR "Advanced Micro Devices"'),
            ("Intel", '"Intel" OR "INTC"'),
        ),
        CHIP_INFRA_TRIGGER_TERMS,
    ),
    (
        "Memory & Foundry",
        (
            ("Micron", '"Micron"'),
            ("SanDisk", '"SanDisk" OR "SNDK"'),
            ("SK Hynix", '"SK Hynix"'),
            ("Samsung", '"Samsung Electronics" OR "Samsung Foundry"'),
        ),
        CHIP_INFRA_TRIGGER_TERMS,
    ),
    (
        "Cloud & AI Products",
        (
            ("Amazon", '"Amazon" OR "AWS"'),
            ("Alphabet / Google", '"Google" OR "DeepMind"'),
            ("Microsoft", '"Microsoft" OR "Azure"'),
            ("Meta", '"Meta AI" OR "Meta Platforms"'),
        ),
        AI_PRODUCT_TRIGGER_TERMS,
    ),
    (
        "AI Labs Releases & Funding",
        (
            ("OpenAI", '"OpenAI"'),
            ("Anthropic", '"Anthropic"'),
            ("Thinking Machines Lab", '"Thinking Machines Lab" OR "Mira Murati"'),
            ("DeepSeek", '"DeepSeek"'),
            ("Alibaba", '"Qwen"'),
            ("Moonshot AI", '"Moonshot AI" OR "Kimi"'),
            ("Zhipu AI", '"Zhipu AI" OR "Z.ai"'),
        ),
        AI_PRODUCT_TRIGGER_TERMS,
    ),
)
CRAMER_TRIGGER_TERMS = 'buy OR sell OR short OR warns OR crash OR recession OR bubble OR Nvidia OR Amazon OR Google OR Microsoft OR Meta OR AMD OR Intel OR Micron OR OpenAI OR Anthropic OR Samsung'
BURRY_TRIGGER_TERMS = '13F OR "Form 13F" OR short OR shorts OR shorting OR puts OR "put options" OR "new position" OR "new stake" OR discloses OR filing OR Scion'
TRUMP_TRIGGER_TERMS = 'tariff OR tariffs OR sanctions OR "export controls" OR "chip ban" OR "trade deal" OR "trade war" OR semiconductor OR chips OR "Federal Reserve" OR Powell OR Fed'
INFLATION_TRIGGER_TERMS = 'rises OR rose OR falls OR fell OR cools OR accelerates OR "comes in" OR percent OR YoY OR MoM OR BLS OR BEA OR report'
FED_TRIGGER_TERMS = '"rate cut" OR "rate hike" OR "cuts rates" OR "raises rates" OR "holds rates" OR "keeps rates" OR "basis points" OR bps OR "FOMC statement" OR "FOMC decision" OR "FOMC minutes" OR "Powell says" OR "Powell warns" OR "dot plot"'
AI_POLICY_QUERY = (
    '"artificial intelligence" OR "AI models" OR "AI chatbots" OR "data centers" OR "data centres" OR '
    '"AI chips" OR "AI accelerators" OR "advanced computing chips" OR "semiconductor supply"'
)
AI_POLICY_TRIGGER_TERMS = (
    'moratorium OR "executive order" OR "nationwide ban" OR bans OR "signed into law" OR '
    '"export controls" OR "new restrictions" OR "license requirements" OR embargo OR '
    '"grid connection" OR "large load" OR "halts production"'
)
MACRO_AND_VOICE_NEWS_GROUPS = (
    ("AI Policy", "AI Policy", AI_POLICY_QUERY, AI_POLICY_TRIGGER_TERMS),
    ("Jim Cramer", "Jim Cramer", '"Jim Cramer"', CRAMER_TRIGGER_TERMS),
    ("Michael Burry", "Michael Burry", '"Michael Burry" OR "Scion Asset Management"', BURRY_TRIGGER_TERMS),
    ("Donald Trump", "Donald Trump", '"Donald Trump" OR "Trump"', TRUMP_TRIGGER_TERMS),
    ("US Inflation", "US Inflation", '"US inflation" OR "U.S. inflation" OR "CPI" OR "Consumer Price Index" OR "PCE inflation" OR "Core PCE" OR "PPI"', INFLATION_TRIGGER_TERMS),
    ("Fed Rate", "Fed Rate", '"Federal Reserve" OR "FOMC" OR "Fed rate" OR "Jerome Powell" OR "Fed Chair"', FED_TRIGGER_TERMS),
)
SOCIAL_NEWS_GROUPS = (
    ("Google DeepMind & AI Studio", "Alphabet / Google", "x", ("googledeepmind", "googleaistudio", "geminiapp", "officiallogank", "_mohansolo")),
    ("Google AI Leaders", "Alphabet / Google", "x", ("demishassabis", "jeffdean", "joshwoodward", "tulseedoshi", "barret_zoph")),
    ("OpenAI", "OpenAI", "x", ("openai", "openaidevs", "sama", "gdb", "thsottiaux", "markchen90", "_catwu", "trq212")),
    ("Thinking Machines Lab", "Thinking Machines Lab", "x", ("thinkymachines", "miramurati", "johnschulman2")),
    ("Anthropic & Claude Code", "Anthropic", "x", ("anthropicai", "claudeai", "bcherny", "alexalbert__", "mikeyk")),
    ("Nvidia", "Nvidia", "x", ("nvidia", "nvidiaai")),
    ("DeepSeek", "DeepSeek", "x", ("deepseek_ai",)),
    ("Alibaba / Qwen", "Alibaba", "x", ("alibaba_qwen",)),
    ("Moonshot AI", "Moonshot AI", "x", ("kimi_moonshot",)),
    ("Zhipu AI", "Zhipu AI", "x", ("zai_org",)),
    ("Meta AI", "Meta", "x", ("aiatmeta",)),
    ("Microsoft", "Microsoft", "x", ("microsoft", "msftresearch")),
    ("Jim Cramer", "Jim Cramer", "x", ("jimcramer",)),
    ("Michael Burry", "Michael Burry", "x", ("michaeljburry",)),
    ("Donald Trump", "Donald Trump", "truth", ("realDonaldTrump",)),
)
USAGE_ANNOUNCEMENT_FEEDS = (
    ("Antigravity usage notices", "https://nextreset.org/api/v1/antigravity/events.json", "_mohansolo"),
    ("Codex usage notices", "https://nextreset.org/api/v1/events.json", "thsottiaux"),
)
USAGE_TRACKER_CACHE_SECONDS = 5 * 60
_usage_tracker_cache: dict[str, tuple[float, list]] = {}
WEIGHT_TAGS = {"safetensors", "pytorch", "gguf", "mlx", "onnx", "diffusers", "tensorflow", "flax", "jax"}
ACCESSION = re.compile(r"\b(\d{10}-\d{2}-\d{6})\b")
FILING_FORM = re.compile(r"^\s*(8-K(?:/A)?)\s+-", re.I)
X_POST = re.compile(r"/([a-z0-9_]{1,15})/status/(\d+)/?", re.I)
TRUTH_POST = re.compile(r"/@([a-z0-9_.-]+)/posts/(\d+)/?", re.I)
X_HOSTS = {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
TRUTH_HOSTS = {"truthsocial.com", "www.truthsocial.com"}
EARNINGS_EVENT_TITLE = re.compile(r"\b(?:earnings (?:call|conference|webcast|results)|financial results)\b", re.I)
ICAL_LINK = re.compile(r'href=["\x27](/DownloadICal\.aspx\?id=\d+)', re.I)
FOREIGN_ISSUERS = {"TSM", "BABA"}
FOREIGN_EVENTS = (
    (r"\bannouncement of the (?:\w+ )?quarter(?: \d{4})? results\b|"
     r"\b(?:first|second|third|fourth) quarter earnings conference presentation material\b|"
     r"\b(?:reports|announces) (?:quarterly |fiscal )?financial results\b",
     "reports quarterly results"),
    (r"\b(?:approved|declared)\b.{0,65}\b(?:cash )?dividends?\b",
     "announces a dividend"),
    (r"\b(?:approved|authorized)\b.{0,65}\b(?:share|stock) repurchase(?: program| plan)\b",
     "announces a buyback"),
)
SEC_GAP_SECONDS = 0.25
_sec_lock = threading.Lock()
_sec_next = 0.0
GOOGLE_NEWS_GAP_SECONDS = 0.65
GOOGLE_NEWS_RETRY_STATUSES = frozenset({429, 502, 503, 504})
GOOGLE_NEWS_MAX_RETRIES = 3
GOOGLE_NEWS_429_COOLDOWN_SECONDS = 3.0
_gnews_lock = threading.Lock()
_gnews_next = 0.0
ANTHROPIC_RELEASE_NOTES_PREFIX = re.compile(r"^claude\s+platform\s+release\s+notes\b", re.I)
RELEASE_NOTE_DATE_ONLY = re.compile(
    r"^(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{1,2},?\s+20\d{2}\.?$",
    re.I,
)


def _pace_sec() -> None:
    global _sec_next
    with _sec_lock:
        time.sleep(max(0.0, _sec_next - time.monotonic()))
        _sec_next = time.monotonic() + SEC_GAP_SECONDS


def _pace_gnews() -> None:
    global _gnews_next
    with _gnews_lock:
        time.sleep(max(0.0, _gnews_next - time.monotonic()))
        _gnews_next = time.monotonic() + GOOGLE_NEWS_GAP_SECONDS


def _cooldown_gnews(seconds: float = GOOGLE_NEWS_429_COOLDOWN_SECONDS) -> None:
    global _gnews_next
    with _gnews_lock:
        _gnews_next = max(_gnews_next, time.monotonic()) + seconds


def _get(
    url: str,
    timeout: float,
    *,
    headers: dict | None = None,
    params: dict | None = None,
    sec: bool = False,
) -> requests.Response:
    if sec:
        _pace_sec()
    request_headers = {"User-Agent": "PhoneAlertBot/1.0", **(headers or {})}
    authenticated = bool(headers and {"Authorization", "X-Finnhub-Token"}.intersection(headers))
    response = requests.get(
        url, timeout=timeout, headers=request_headers, params=params, allow_redirects=not authenticated,
    )
    response.raise_for_status()
    if authenticated and response.is_redirect:
        raise ValueError("Authenticated feed redirected")
    return response


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in {"br", "p", "li", "div", "tr"}:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _plain(value: str) -> str:
    parser = _TextParser()
    # Company-specific EDGAR Atom encodes markup inside an HTML summary.
    parser.feed(unescape(value))
    return " ".join("".join(parser.parts).split())


def _http_url(raw: str) -> bool:
    try:
        parsed = urlsplit(raw)
        return parsed.scheme in {"http", "https"} and bool(parsed.hostname) and not parsed.username
    except ValueError:
        return False


def _feeds_entries(response: requests.Response) -> list:
    parsed = feedparser.parse(
        response.content,
        response_headers={
            "content-type": response.headers.get("content-type", "application/xml"),
            "content-location": response.url,
        },
    )
    if not parsed.version or (parsed.bozo and not parsed.entries):
        raise ValueError("The response was an invalid RSS or Atom feed")
    return parsed.entries


def _entry_time(entry) -> datetime | None:
    for field in ("published_parsed", "updated_parsed", "created_parsed"):
        stamp = entry.get(field)
        if stamp:
            try:
                return datetime.fromtimestamp(calendar.timegm(stamp), UTC)
            except (ValueError, OverflowError, OSError):
                continue
    return None


def _iso_datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def _promote_release_note_title(title: str, summary: str) -> str:
    if not summary:
        return title
    for raw_sentence in re.split(r"(?<=[.!?])\s+", summary):
        sentence = raw_sentence.strip(" •·-*—–")
        if len(sentence) < 15:
            continue
        if RELEASE_NOTE_DATE_ONLY.fullmatch(sentence) or ANTHROPIC_RELEASE_NOTES_PREFIX.match(sentence):
            continue
        if not re.search(r"\b(?:claude|anthropic)\b", sentence, re.I):
            return f"Claude Platform: {sentence}"
        return sentence
    return title


def _rss_candidates(response: requests.Response, source: str, *, kind="news", entity="",
                    verified=False, limit=100) -> list[Candidate]:
    items = []
    for entry in _feeds_entries(response)[:limit]:
        title, url = _plain(entry.get("title", "")), entry.get("link", "")
        if not title or not _http_url(url):
            continue
        provider = _plain(entry.get("source", {}).get("title", "")) if source.startswith("Google News") else ""
        if provider and title.endswith(f" - {provider}"):
            title = title[: -(len(provider) + 3)]
        summary = _plain(entry.get("summary", ""))
        if source.startswith("Google News"):
            # Google commonly repeats the headline in the description and supplies
            # the publication's home page, not a direct article URL.
            summary = "" if summary.startswith(title) else summary
        elif source == "Anthropic Release Notes" and ANTHROPIC_RELEASE_NOTES_PREFIX.match(title):
            title = _promote_release_note_title(title, summary)
        items.append(Candidate(
            title=title, url=url, source=provider or source, kind=kind,
            published_at=_entry_time(entry), summary=summary[:3000],
            entity=entity, external_id=entry.get("id", ""), verified=verified,
        ))
    return items


def fetch_official_rss(_now: datetime, *, name: str, url: str, entity: str,
                       timeout: float, verified: bool = True) -> list[Candidate]:
    response = _get(url, timeout)
    return _rss_candidates(response, name, entity=entity, verified=verified)


def fetch_official_macro(
    now: datetime, *, name: str, url: str, entity: str, timeout: float, max_age_minutes: int,
) -> list[Candidate]:
    records = fetch_official_rss(now, name=name, url=url, entity=entity, timeout=timeout)

    def load_text(release_url: str) -> str:
        parsed = urlsplit(release_url)
        if parsed.scheme != "https" or parsed.hostname not in OFFICIAL_MACRO_HOSTS or parsed.username is not None:
            raise ValueError("Macro release did not link to a supported public agency")
        response = _get(release_url, min(timeout, 5))
        if response.url and urlsplit(response.url).hostname not in OFFICIAL_MACRO_HOSTS:
            raise ValueError("Macro release redirected outside the supported public agencies")
        return _plain(response.content.decode("utf-8", errors="replace"))

    return macro_candidates(records, now, max_age_minutes=max_age_minutes, load_text=load_text)


def fetch_major_incidents(now: datetime, *, name: str, url: str, entity: str, timeout: float) -> list[Candidate]:
    payload = _get(url, min(timeout, 5)).json()
    incidents = payload.get("incidents") if isinstance(payload, dict) else None
    if not isinstance(incidents, list):
        raise ValueError("Status response did not contain incidents")
    origin = urlsplit(url)
    items = []
    for incident in incidents[:25]:
        if not isinstance(incident, dict):
            continue
        impact = incident.get("impact")
        if impact not in ("major", "critical") or incident.get("status") not in ("investigating", "identified", "monitoring"):
            continue
        identity = incident.get("id")
        title = incident.get("name")
        published = _iso_datetime(incident.get("created_at"))
        if (
            not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", identity)
            or not isinstance(title, str) or not title.strip()
            or published is None or published > now + timedelta(minutes=5)
        ):
            continue
        items.append(Candidate(
            title=_plain(title), url=f"https://{origin.hostname}/incidents/{identity}", source=name,
            kind="status", entity=entity, verified=True, published_at=published, summary=impact,
            external_id=f"{origin.hostname}:{identity}",
        ))
    return items


def _gnews_get(timeout: float, params: dict) -> requests.Response:
    url = "https://news.google.com/rss/search"
    for attempt in range(GOOGLE_NEWS_MAX_RETRIES + 1):
        _pace_gnews()
        try:
            return _get(url, timeout, params=params)
        except requests.Timeout:
            if attempt >= GOOGLE_NEWS_MAX_RETRIES:
                raise
            time.sleep((1.5 * (2 ** attempt)) + random.uniform(0.0, 0.5))
        except requests.HTTPError as error:
            status = getattr(getattr(error, "response", None), "status_code", None)
            if status not in GOOGLE_NEWS_RETRY_STATUSES or attempt >= GOOGLE_NEWS_MAX_RETRIES:
                raise
            if status == 429:
                _cooldown_gnews()
            time.sleep((1.5 * (2 ** attempt)) + random.uniform(0.0, 0.5))
    raise AssertionError("Unreachable Google News retry state")


def fetch_google_news(
    _now: datetime,
    *,
    group: str,
    query: str,
    timeout: float,
    trigger_terms: str = NEWS_TRIGGER_TERMS,
) -> list[Candidate]:
    params = {
        "q": f"({query}) ({trigger_terms}) when:1d",
        "hl": "en-US", "gl": "US", "ceid": "US:en",
    }
    response = _gnews_get(timeout, params)
    return _rss_candidates(response, f"Google News: {group}")


def fetch_google_news_social(
    _now: datetime,
    *,
    group: str,
    entity: str,
    platform: str,
    accounts: tuple[str, ...],
    timeout: float,
) -> list[Candidate]:
    if platform == "truth":
        clauses = [f"site:truthsocial.com/@{handle}/posts" for handle in accounts]
        source_name = f"Truth Social @{accounts[0]}"
    elif platform == "x":
        clauses = [f"site:x.com/{handle}/status" for handle in accounts]
        source_name = f"X: {group}"
    else:
        raise ValueError("Invalid social platform")
    if not clauses:
        return []
    site_query = f"({' OR '.join(clauses)})" if len(clauses) > 1 else clauses[0]
    params = {
        "q": f"{site_query} when:1d",
        "hl": "en-US", "gl": "US", "ceid": "US:en",
    }
    response = _gnews_get(timeout, params)
    single_account = accounts[0].lower() if len(accounts) == 1 else ""
    items = []
    for entry in _feeds_entries(response)[:100]:
        title, url = _plain(entry.get("title", "")), entry.get("link", "")
        if not title or not _http_url(url):
            continue
        provider = _plain(entry.get("source", {}).get("title", ""))
        if provider and title.endswith(f" - {provider}"):
            title = title[: -(len(provider) + 3)].strip()
        for suffix in (" - X", " - Truth Social"):
            if title.endswith(suffix):
                title = title[: -len(suffix)].strip()
        if not title or title.lstrip().startswith("@") or re.match(r"^(?:RT\s+@|reposted\b|retweet(?:ed)?\b)", title, re.I):
            continue
        summary = _plain(entry.get("summary", ""))
        if summary.startswith(title):
            summary = ""
        items.append(Candidate(
            title=title, url=url, source=source_name, kind="social",
            published_at=_entry_time(entry), summary=summary[:3000],
            entity=entity, external_id=entry.get("id", ""),
            account=single_account, verified=True,
        ))
    return items


def fetch_sec_regulator(_now: datetime, *, name: str, url: str, timeout: float,
                        user_agent: str) -> list[Candidate]:
    response = _get(url, timeout, headers={"User-Agent": user_agent}, sec=True)
    return _rss_candidates(response, name, kind="regulator", verified=True)


def _sec_filing(ticker: str, form: str, accession: str, url: str,
                timing: datetime | None, summary: str) -> Candidate:
    entity = WATCHLIST[ticker]
    return Candidate(
        title=f"{entity} files Form {form}", url=url, source="SEC EDGAR", kind="filing",
        published_at=timing, summary=summary, entity=entity,
        external_id=f"sec:{accession}", verified=True,
    )


def _sec_foreign_event(stamp: datetime, *, ticker: str, form: str, accession: str,
                       document_url: str, timeout: float, user_agent: str) -> Candidate | None:
    response = _get(document_url, timeout, headers={"User-Agent": user_agent}, sec=True)
    document = _plain(response.text[:300_000])
    for pattern, event in FOREIGN_EVENTS:
        match = re.search(pattern, document, re.I)
        if match:
            entity = WATCHLIST[ticker]
            return Candidate(
                title=f"{entity} {event} (Form {form})", url=document_url,
                source="SEC EDGAR", kind="filing", published_at=stamp, entity=entity,
                external_id=f"sec:{accession}", verified=True,
            )
    return None


def fetch_sec_atom(_now: datetime, *, timeout: float, user_agent: str) -> list[Candidate]:
    response = _get(
        CURRENT_FILINGS, timeout, headers={"User-Agent": user_agent}, sec=True,
        params={"action": "getcurrent", "type": "8-K", "owner": "exclude", "count": 100, "output": "atom"},
    )
    items = []
    for entry in _feeds_entries(response):
        title, url = entry.get("title", ""), entry.get("link", "")
        form = FILING_FORM.match(title)
        accession = ACCESSION.search(entry.get("id", "") + " " + url)
        if not _http_url(url) or urlsplit(url).hostname != "www.sec.gov" or not form or not accession:
            continue
        cik = re.match(r"/Archives/edgar/data/(\d+)/", urlsplit(url).path, re.I)
        ticker = SEC_CIKS.get(int(cik.group(1))) if cik else None
        if ticker:
            items.append(_sec_filing(
                ticker, form.group(1).upper(), accession.group(1), url,
                _entry_time(entry), _plain(entry.get("summary", "")),
            ))
    return items


def fetch_sec_company(now: datetime, *, ticker: str, cik: int, timeout: float,
                      user_agent: str) -> list[Candidate]:
    response = _get(
        f"https://data.sec.gov/submissions/CIK{cik:010d}.json", timeout,
        headers={"User-Agent": user_agent}, sec=True,
    )
    recent = response.json().get("filings", {}).get("recent", {})
    if not isinstance(recent, dict) or not isinstance(recent.get("form"), list):
        raise ValueError("SEC submissions did not contain a recent filings table")
    items = []
    filenames = recent.get("primaryDocument") or []
    foreign_checked = 0
    for index, form in enumerate(recent["form"]):
        foreign = ticker in FOREIGN_ISSUERS and form in {"6-K", "6-K/A"}
        if form not in {"8-K", "8-K/A"} and not foreign:
            continue
        try:
            accession = recent["accessionNumber"][index]
            time_value = recent["acceptanceDateTime"][index]
            codes = recent["items"][index]
        except (IndexError, KeyError, TypeError):
            continue
        if not isinstance(accession, str) or not ACCESSION.fullmatch(accession):
            continue
        directory = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}"
        stamp = _iso_datetime(time_value)
        if foreign:
            if (not stamp or not now - timedelta(days=1) <= stamp <= now + timedelta(minutes=5)
                    or foreign_checked >= 3 or index >= len(filenames)):
                continue
            filename = filenames[index]
            if isinstance(filename, str) and re.fullmatch(r"[A-Za-z0-9_.-]+\.html?", filename, re.I):
                foreign_checked += 1
                candidate = _sec_foreign_event(
                    stamp, ticker=ticker, form=form, accession=accession,
                    document_url=f"{directory}/{filename}", timeout=timeout, user_agent=user_agent,
                )
                if candidate:
                    items.append(candidate)
            continue
        url = f"{directory}/{accession}-index.htm"
        summary = ", ".join(f"Item {code.strip()}" for code in (codes or "").split(",") if code.strip())
        items.append(_sec_filing(ticker, form, accession, url, stamp, summary))
        if len(items) == 30:
            break
    return items


def fetch_hugging_face(_now: datetime, *, org: str, entity: str, timeout: float) -> list[Candidate]:
    response = _get(
        "https://huggingface.co/api/models", timeout,
        params={
            "author": org, "sort": "createdAt", "direction": -1, "limit": 20,
            "expand[]": ["createdAt", "disabled", "gated", "private", "tags", "pipeline_tag"],
        },
    )
    models = response.json()
    if not isinstance(models, list):
        raise ValueError("Hugging Face did not return a model list")
    items = []
    for model in models:
        repo = model.get("id", "")
        tags = model.get("tags") or []
        stamp = _iso_datetime(model.get("createdAt"))
        if (
            not repo.lower().startswith(f"{org.lower()}/")
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
            or stamp is None or model.get("disabled") or model.get("private")
            or not WEIGHT_TAGS.intersection(tags)
        ):
            continue
        name = repo.split("/", 1)[1]
        description = f"Official model repository {repo}"
        if model.get("gated"):
            description += " (weights require Hugging Face access)"
        items.append(Candidate(
            title=f"{entity} publishes {name}", url=f"https://huggingface.co/{quote(repo)}",
            source="Hugging Face", kind="model", summary=description,
            published_at=stamp, entity=entity, external_id=f"hf:{repo.lower()}", verified=True,
        ))
    return items


def _original_post(link: str, platform: str, account: str, bridge_url: str) -> tuple[str, str] | None:
    if not _http_url(link):
        return None
    parsed = urlsplit(link)
    if platform == "truth":
        match = TRUTH_POST.fullmatch(parsed.path) if parsed.hostname in TRUTH_HOSTS else None
        canonical = "https://truthsocial.com/@{}/posts/{}"
    else:
        # Nitter links can use the configured bridge hostname. The post must
        # still carry the right account and its original numerical status ID.
        trusted_hosts = X_HOSTS | {urlsplit(bridge_url).hostname}
        match = X_POST.fullmatch(parsed.path) if parsed.hostname in trusted_hosts else None
        canonical = "https://x.com/{}/status/{}"
    if match is None or match.group(1).lower() != account:
        return None
    return canonical.format(*match.groups()), match.group(2)


def _recent_usage_posts(
    events: list, account: str, cutoff: datetime, latest: datetime,
) -> list[tuple[str, str, datetime]]:
    posts: dict[str, tuple[str, str, datetime]] = {}
    for event in events:
        if not isinstance(event, dict) or event.get("lifecycle") not in ("announced", "rolling_out", "confirmed"):
            continue
        evidence = event.get("evidence")
        if not isinstance(evidence, list):
            continue
        for item in evidence:
            if not isinstance(item, dict):
                continue
            link = item.get("sourceUrl")
            if not isinstance(link, str):
                continue
            original = _original_post(link, "x", account, "https://x.com")
            if original is None:
                continue
            stamp = _iso_datetime(item.get("publishedAt"))
            if stamp is None:
                continue
            if cutoff <= stamp <= latest:
                url, post_id = original
                posts.setdefault(post_id, (url, post_id, stamp))
            # A later confirmation of the same event can omit the quota change.
            break
    return sorted(posts.values(), key=lambda post: post[2], reverse=True)


def _usage_tracker_events(url: str, timeout: float) -> list:
    cached = _usage_tracker_cache.get(url)
    if cached is not None and time.monotonic() < cached[0]:
        return cached[1]
    payload = _get(url, timeout).json()
    events = payload.get("events") if isinstance(payload, dict) else None
    if not isinstance(events, list):
        raise ValueError("Usage tracker did not return an events list")
    _usage_tracker_cache[url] = (time.monotonic() + USAGE_TRACKER_CACHE_SECONDS, events)
    return events


def fetch_usage_announcements(
    now: datetime, *, name: str, url: str, account: str, timeout: float, window_minutes: int,
) -> list[Candidate]:
    # The public tracker discovers post IDs. Fetch the full attributed post instead
    # of turning the tracker's reset metadata into a claim about usage or pricing.
    timeout = min(timeout, 4)
    events = _usage_tracker_events(url, timeout)
    cutoff = now - timedelta(minutes=window_minutes)
    posts = _recent_usage_posts(events, account, cutoff, now + timedelta(minutes=5))
    items = []
    last_error = None
    for post_url, post_id, stamp in posts[:2]:
        try:
            result = _get(f"https://api.fxtwitter.com/{account}/status/{post_id}", timeout).json()
            post = result.get("tweet") if isinstance(result, dict) else None
            if not isinstance(post, dict):
                raise ValueError("Post mirror did not return a post")
            author = post.get("author")
            link = post.get("url")
            body = post.get("text")
            if (
                str(post.get("id")) != post_id
                or not isinstance(author, dict)
                or str(author.get("screen_name", "")).lower() != account
                or not isinstance(link, str)
                or _original_post(link, "x", account, "https://x.com") != (post_url, post_id)
                or not isinstance(body, str)
                or not body.strip()
            ):
                raise ValueError("Post mirror did not match the announced post")
        except (requests.RequestException, ValueError) as error:
            last_error = error
            LOG.warning("Public post lookup failed for @%s (%s).", account, type(error).__name__)
            continue
        items.append(Candidate(
            title=body[:230], url=post_url, source=f"{name}: X @{account} via NextReset", kind="social",
            published_at=stamp, summary=body[:3000], entity=SOCIAL_ACCOUNTS[account],
            external_id=f"x:{post_id}", account=account, verified=True,
        ))
    if last_error is not None and not items:
        raise last_error
    return items


def fetch_rss_bridge(_now: datetime, *, platform: str, account: str, url: str,
                     timeout: float) -> list[Candidate]:
    if platform not in {"x", "truth"} or account not in SOCIAL_ACCOUNTS:
        raise ValueError("Invalid RSS bridge platform or account")
    response = _get(url, timeout)
    items = []
    entries = _feeds_entries(response)
    attributed = 0
    for entry in entries[:75]:
        original = _original_post(entry.get("link", ""), platform, account, url)
        if original is None:
            continue
        attributed += 1
        title = _plain(entry.get("title", ""))
        summary = _plain(entry.get("summary", ""))
        social_text = summary if len(summary) > len(title) else title
        if re.match(r"^(?:RT\s+@|reposted\b|retweet(?:ed)?\b)", social_text, re.I) or not social_text:
            continue
        post_url, post_id = original
        items.append(Candidate(
            title=title or summary[:230], url=post_url,
            source=f"{'X' if platform == 'x' else 'Truth Social'} @{account}", kind="social",
            published_at=_entry_time(entry), summary=summary[:3000], entity=SOCIAL_ACCOUNTS[account],
            external_id=f"{platform}:{post_id}", account=account, verified=True,
        ))
    if entries and not attributed:
        raise ValueError("RSS bridge entries lack matching original post URLs")
    return items


def _chunk_x_accounts(accounts: tuple[str, ...], max_query_len: int = 512) -> list[tuple[str, ...]]:
    suffix = ") -is:retweet"
    overhead = 1 + len(suffix)
    batches: list[tuple[str, ...]] = []
    current: list[str] = []
    current_len = overhead
    for handle in accounts:
        clause = f"from:{handle}"
        added = len(clause) + (4 if current else 0)
        if current and current_len + added > max_query_len:
            batches.append(tuple(current))
            current = [handle]
            current_len = overhead + len(clause)
        else:
            current.append(handle)
            current_len += added
    if current:
        batches.append(tuple(current))
    return batches


def fetch_x_api(now: datetime, *, token: str, accounts: tuple[str, ...],
                timeout: float, window_minutes: int = 90) -> list[Candidate]:
    accounts = tuple(handle for handle in accounts if handle in SOCIAL_ACCOUNTS)
    if not accounts:
        return []
    start_time = (now - timedelta(minutes=window_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    items = []
    for batch in _chunk_x_accounts(accounts):
        query = " OR ".join(f"from:{handle}" for handle in batch)
        response = _get(
            "https://api.x.com/2/tweets/search/recent", timeout,
            headers={"Authorization": f"Bearer {token}"},
            params={
                "query": f"({query}) -is:retweet", "max_results": 100,
                "start_time": start_time,
                "tweet.fields": "created_at,author_id,note_tweet", "expansions": "author_id",
            },
        )
        data = response.json()
        users = {str(user["id"]): user["username"].lower() for user in data.get("includes", {}).get("users", [])}
        batch_set = set(batch)
        for post in data.get("data", []):
            account = users.get(str(post.get("author_id", "")))
            post_id = str(post.get("id", ""))
            stamp = _iso_datetime(post.get("created_at"))
            body = (post.get("note_tweet") or {}).get("text") or post.get("text", "")
            if account not in batch_set or not post_id.isdigit() or not body or stamp is None:
                continue
            items.append(Candidate(
                title=body[:230], url=f"https://x.com/{account}/status/{post_id}",
                source=f"X @{account}", kind="social", published_at=stamp, summary=body[:3000],
                entity=SOCIAL_ACCOUNTS[account], external_id=f"x:{post_id}",
                account=account, verified=True,
            ))
    return items


def fetch_finnhub_earnings(now: datetime, *, key: str, timeout: float) -> list[EarningsEvent]:
    response = _get(
        "https://finnhub.io/api/v1/calendar/earnings", timeout,
        headers={"X-Finnhub-Token": key},
        params={"from": (now.date() - timedelta(days=1)).isoformat(),
                "to": (now.date() + timedelta(days=7)).isoformat()},
    )
    rows = response.json().get("earningsCalendar")
    if not isinstance(rows, list):
        raise ValueError("Finnhub did not return an earnings calendar")
    events = []
    for row in rows:
        ticker = str(row.get("symbol", "")).upper()
        # Both Alphabet share classes refer to one company's results.
        if ticker == "GOOG":
            ticker = "GOOGL"
        if ticker not in WATCHLIST:
            continue
        try:
            day = date.fromisoformat(row.get("date", ""))
        except (TypeError, ValueError):
            continue
        year, quarter = row.get("year"), row.get("quarter")
        period = f"FY{year} Q{quarter}" if year and quarter else ""
        events.append(EarningsEvent(
            ticker=ticker, entity=WATCHLIST[ticker], date=day, period=period,
            timing=str(row.get("hour") or "").lower(), starts_at=None,
            source="Finnhub", url="https://finnhub.io/calendar/earnings",
        ))
    return events


def _calendar_start(ical: str) -> datetime | None:
    event = re.search(r"BEGIN:VEVENT\s+(.*?)\s+END:VEVENT", ical, re.S)
    if not event:
        return None
    start = re.search(r'^DTSTART(?:;TZID="?([A-Za-z0-9_+/-]+)"?)?:(\d{8}T\d{6})(Z?)\s*$',
                      event.group(1), re.M)
    if not start or not (start.group(1) or start.group(3)):
        return None
    try:
        tz = UTC if start.group(3) else ZoneInfo(start.group(1))
        return datetime.strptime(start.group(2), "%Y%m%dT%H%M%S").replace(tzinfo=tz)
    except (ValueError, ZoneInfoNotFoundError):
        return None


def fetch_issuer_calls(now: datetime, *, ticker: str, feed_url: str,
                       timeout: float) -> list[EarningsEvent]:
    """Read publisher iCal metadata for earnings calls on supported IR sites."""
    entries = _feeds_entries(_get(feed_url, timeout))
    issuer_host = urlsplit(feed_url).hostname
    events = []
    for entry in entries[:20]:
        title, page_url = _plain(entry.get("title", "")), entry.get("link", "")
        if (not EARNINGS_EVENT_TITLE.search(title) or not _http_url(page_url)
                or urlsplit(page_url).hostname != issuer_host):
            continue
        day = re.match(r"^(\d{1,2}/\d{1,2}/\d{4})\s*:", title)
        if day:
            try:
                if datetime.strptime(day.group(1), "%m/%d/%Y").date() < now.date() - timedelta(days=1):
                    continue
            except ValueError:
                pass
        page = _get(page_url, timeout)
        calendar_link = ICAL_LINK.search(page.text)
        if not calendar_link:
            continue
        stamp = _calendar_start(_get(urljoin(feed_url, calendar_link.group(1)), timeout).text)
        if stamp is None or stamp <= now:
            continue
        events.append(EarningsEvent(
            ticker=ticker, entity=WATCHLIST[ticker], date=stamp.date(), timing="call",
            starts_at=stamp, url=page_url, source="Issuer event calendar",
        ))
    return events


def fetch_earnings_schedule(_now: datetime, *, path: Path) -> list[EarningsEvent]:
    if not path.exists():
        return []
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
        raise ValueError("Earnings schedule must contain an events array")
    events = []
    for index, row in enumerate(payload["events"], start=1):
        if not isinstance(row, dict):
            LOG.warning("Earnings schedule row %d must be a JSON object", index)
            continue
        ticker = str(row.get("ticker", "")).upper()
        if ticker == "GOOG":
            ticker = "GOOGL"
        stamp = _iso_datetime(row.get("starts_at"))
        url = str(row.get("url", ""))
        event_type = str(row.get("event_type", "release")).lower()
        if ticker not in WATCHLIST or not stamp or not _http_url(url) or event_type not in {"release", "call"}:
            LOG.warning("Earnings schedule row %d needs a watchlist ticker, an offset-aware time, a link and a valid event type", index)
            continue
        events.append(EarningsEvent(
            ticker=ticker, entity=WATCHLIST[ticker], date=stamp.date(),
            starts_at=stamp, url=url, timing=event_type, period=str(row.get("period") or ""),
            source="Issuer schedule",
        ))
    return events


def get_sources(settings: Settings) -> list[Source]:
    """Return independently callable adapters so slow and failed feeds are isolated."""
    timeout = settings.http_timeout
    enabled = frozenset(settings.enabled_entities)
    sources = [
        (name, partial(fetch_official_rss, name=name, url=url, entity=entity, timeout=timeout))
        for name, url, entity in OFFICIAL_FEEDS
        if entity in enabled
    ]
    sources.extend(
        (
            name, partial(fetch_official_macro, name=name, url=url, entity=entity,
                          timeout=timeout, max_age_minutes=max(settings.news_max_age_minutes, MAJOR_NEWS_MAX_AGE_MINUTES)),
        )
        for name, url, entity in OFFICIAL_MACRO_FEEDS
        if entity in enabled
    )
    sources.extend(
        (name, partial(fetch_major_incidents, name=name, url=url, entity=entity, timeout=timeout))
        for name, url, entity in STATUS_FEEDS
        if entity in enabled
    )
    sources.extend(
        (name, partial(fetch_official_rss, name=name, url=url, entity=entity, timeout=timeout, verified=False))
        for name, url, entity in OFFICIAL_MIRROR_FEEDS
        if entity in enabled
    )
    sources.extend(
        (
            name,
            partial(
                fetch_usage_announcements, name=name, url=url, account=account,
                timeout=timeout, window_minutes=settings.news_max_age_minutes,
            ),
        )
        for name, url, account in USAGE_ANNOUNCEMENT_FEEDS
        if SOCIAL_ACCOUNTS[account] in enabled
    )
    for group, entries in NEWS_GROUP_QUERIES.items():
        fragments = [fragment for entity, fragment in entries if entity in enabled]
        if fragments:
            sources.append((
                f"Google News: {group}",
                partial(fetch_google_news, group=group, query=" OR ".join(fragments), timeout=timeout),
            ))
    for group, entries, trigger_terms in COMPANY_CATALYST_NEWS_GROUPS:
        fragments = [fragment for entity, fragment in entries if entity in enabled]
        if fragments:
            sources.append((
                f"Google News: {group}",
                partial(
                    fetch_google_news,
                    group=group,
                    query=" OR ".join(fragments),
                    trigger_terms=trigger_terms,
                    timeout=timeout,
                ),
            ))
    for group, entity, query, trigger_terms in MACRO_AND_VOICE_NEWS_GROUPS:
        if entity in enabled:
            sources.append((
                f"Google News: {group}",
                partial(fetch_google_news, group=group, query=query, trigger_terms=trigger_terms, timeout=timeout),
            ))
    for group, entity, platform, accounts in SOCIAL_NEWS_GROUPS:
        if entity in enabled:
            source_name = f"Truth Social @{accounts[0]}" if platform == "truth" else f"X: {group}"
            sources.append((
                source_name,
                partial(
                    fetch_google_news_social,
                    group=group, entity=entity, platform=platform, accounts=accounts, timeout=timeout,
                ),
            ))
    sources.extend(
        (f"Hugging Face: {org}", partial(fetch_hugging_face, org=org, entity=entity, timeout=timeout))
        for org, entity in HF_ORGS.items()
        if entity in enabled
    )
    sources.extend(
        (f"Issuer event calendar: {ticker}", partial(fetch_issuer_calls, ticker=ticker, feed_url=url, timeout=timeout))
        for ticker, url in ISSUER_EVENT_FEEDS.items()
        if WATCHLIST[ticker] in enabled
    )
    if settings.sec_user_agent:
        sec = {"timeout": timeout, "user_agent": settings.sec_user_agent}
        sources.append(("SEC Current 8-K Filings", partial(fetch_sec_atom, **sec)))
        sources.extend(
            (f"SEC Submissions: {ticker}", partial(fetch_sec_company, ticker=ticker, cik=cik, **sec))
            for cik, ticker in SEC_CIKS.items()
            if WATCHLIST[ticker] in enabled
        )
        sources.extend(
            (name, partial(fetch_sec_regulator, name=name, url=url, **sec))
            for name, url in REGULATOR_FEEDS
        )
    if settings.finnhub_api_key:
        sources.append(("Finnhub earnings", partial(fetch_finnhub_earnings, key=settings.finnhub_api_key, timeout=timeout)))
    if settings.earnings_schedule_path.is_file():
        sources.append(("Exact earnings schedule", partial(fetch_earnings_schedule, path=settings.earnings_schedule_path)))
    for index, bridge in enumerate(settings.bridges, start=1):
        platform = bridge["platform"].lower()
        account = bridge["account"].lstrip("@").lower()
        sources.append((
            f"RSS bridge {index}: {platform} @{account}",
            partial(fetch_rss_bridge, platform=platform, account=account, url=bridge["url"], timeout=timeout),
        ))
    if settings.x_bearer_token and settings.x_accounts:
        sources.append((
            "X API",
            partial(
                fetch_x_api,
                token=settings.x_bearer_token,
                accounts=settings.x_accounts,
                timeout=timeout,
                window_minutes=min(settings.news_max_age_minutes, 120),
            ),
        ))
    return sources
