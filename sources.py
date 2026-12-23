"""Read-only news, filings, posts, and earnings sources."""

import calendar
from collections import OrderedDict
import json
import logging
import random
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime
from functools import partial
from hashlib import sha256
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import feedparser
import requests
from requests.adapters import HTTPAdapter

from config import (
    AI_TRACKER_ACCOUNTS, BLUESKY_BACKUPS, DEFAULT_ENABLED_ENTITIES, MAJOR_NEWS_MAX_AGE_MINUTES, SOCIAL_ACCOUNTS, WATCHLIST,
    X_TIMELINES, Settings,
)
from macro import fresh_unparsed_release, macro_candidates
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
    ("Google Gemini Blog", "https://blog.google/products/gemini/rss/", "Alphabet / Google"),
    ("Anthropic Release Notes", "https://platform.claude.com/docs/en/release-notes/feed.xml", "Anthropic"),
    ("Claude Changelog", "https://claude.com/changelog/rss.xml", "Anthropic"),
    ("Codex Changelog", "https://developers.openai.com/codex/changelog/rss.xml", "OpenAI"),
    ("AWS News", "https://www.aboutamazon.com/news/aws.rss", "Amazon"),
    ("Nvidia Press Releases", "https://nvidianews.nvidia.com/releases.xml", "Nvidia"),
    ("Meta Investor Press Releases", "https://investor.atmeta.com/rss/pressrelease.aspx", "Meta"),
    ("Microsoft Blog", "https://blogs.microsoft.com/feed/", "Microsoft"),
    ("AMD Press Releases", "https://ir.amd.com/news-events/press-releases/rss", "AMD"),
    ("Intel Press Releases", "https://www.intc.com/news-events/press-releases/rss", "Intel"),
    ("Micron Press Releases", "https://investors.micron.com/rss/pressrelease.aspx", "Micron"),
    ("SK Hynix Newsroom", "https://news.skhynix.com/feed/", "SK Hynix"),
    # Category feeds instead of the all-news global feed, which is mostly consumer
    # lifestyle posts; these keep chips, results, leadership and M&A releases.
    ("Samsung Newsroom: Semiconductors", "https://news.samsung.com/global/category/products/semiconductors/feed", "Samsung"),
    ("Samsung Newsroom: Corporate", "https://news.samsung.com/global/category/corporate/feed", "Samsung"),
    ("OpenAI gpt-oss Releases", "https://github.com/openai/gpt-oss/releases.atom", "OpenAI"),
    ("DeepSeek-V3 Releases", "https://github.com/deepseek-ai/DeepSeek-V3/releases.atom", "DeepSeek"),
    ("BLS Producer Price Index", "https://www.bls.gov/feed/ppi.rss", "US Inflation"),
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
# Outages here stop developers everywhere, so they are read whatever is on the watchlist.
WEB_STATUS_FEEDS = (
    ("GitHub Status", "https://www.githubstatus.com/api/v2/incidents.json"),
    ("Cloudflare Status", "https://www.cloudflarestatus.com/api/v2/incidents.json"),
)
AWS_EVENTS_URL = "https://health.aws.amazon.com/public/currentevents"
AZURE_STATUS_URL = "https://azure.status.microsoft/en-us/status/feed/"
XAI_STATUS_URL = "https://status.x.ai/feed.xml"
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
BIS_RULES_URL = (
    "https://www.federalregister.gov/api/v1/documents.json"
    "?conditions[agencies][]=industry-and-security-bureau&order=newest&per_page=10"
)
# Labs whose appearance in OpenRouter's public catalogue is news. "openrouter" itself lists unnamed test models.
OPENROUTER_LABS = {
    "openai": "OpenAI", "anthropic": "Anthropic", "google": "Alphabet / Google", "x-ai": "xAI", "deepseek": "DeepSeek",
    "qwen": "Alibaba", "moonshotai": "Moonshot AI", "z-ai": "Zhipu AI", "meta": "Meta", "meta-llama": "Meta",
    "mistralai": "Mistral AI", "minimax": "MiniMax", "nvidia": "Nvidia", "microsoft": "Microsoft",
    "thinkingmachines": "Thinking Machines Lab", "openrouter": "",
}
GCP_STATUS_FEED = (
    "Google Cloud Status",
    "https://status.cloud.google.com/en/feed.atom",
    "Alphabet / Google",
)
GEMINI_CHANGELOG_URL = "https://ai.google.dev/gemini-api/docs/changelog.md"
HACKER_NEWS_URL = "https://hn.algolia.com/api/v1/search_by_date"
TIER1_DIRECT_FEEDS = (
    # CNBC fast CDN feeds
    ("CNBC Tech", "https://www.cnbc.com/id/19854910/device/rss/rss.html", "CNBC"),
    ("CNBC Finance", "https://www.cnbc.com/id/10000664/device/rss/rss.html", "CNBC"),
    ("CNBC Economy", "https://www.cnbc.com/id/20910258/device/rss/rss.html", "CNBC"),
    ("CNBC Earnings", "https://www.cnbc.com/id/15839135/device/rss/rss.html", "CNBC"),
    # Wall Street Journal (active Dow Jones endpoints)
    ("WSJ Tech", "https://feeds.content.dowjones.io/public/rss/RSSWSJD", "Wall Street Journal"),
    ("WSJ Markets", "https://feeds.content.dowjones.io/public/rss/RSSMarketsMain", "Wall Street Journal"),
    # Financial Times
    ("FT Tech", "https://www.ft.com/technology?format=rss", "Financial Times"),
    ("FT Markets", "https://www.ft.com/markets?format=rss", "Financial Times"),
    # Bloomberg
    ("Bloomberg Tech", "https://feeds.bloomberg.com/technology/news.rss", "Bloomberg"),
    ("Bloomberg Markets", "https://feeds.bloomberg.com/markets/news.rss", "Bloomberg"),
    ("Bloomberg Economics", "https://feeds.bloomberg.com/economics/news.rss", "Bloomberg"),
    # South China Morning Post
    ("SCMP Tech", "https://www.scmp.com/rss/36/feed", "South China Morning Post"),
    # Specialist Tech / AI / Hardware / Leaks
    ("TestingCatalog", "https://www.testingcatalog.com/rss/", "TestingCatalog"),
    ("TechCrunch AI", "https://techcrunch.com/category/artificial-intelligence/feed/", "TechCrunch"),
    ("The Verge AI", "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml", "The Verge"),
    ("Ars Technica", "https://feeds.arstechnica.com/arstechnica/index", "Ars Technica"),
    ("Tom's Hardware", "https://www.tomshardware.com/feeds/all", "Tom's Hardware"),
    ("SemiAnalysis", "https://newsletter.semianalysis.com/feed", "SemiAnalysis"),
    ("The Decoder", "https://the-decoder.com/feed/", "The Decoder"),
)
# People who already filter tech news by hand.
CURATED_FEEDS = (
    ("Techmeme", "https://www.techmeme.com/feed.xml", "Techmeme"),
    ("Simon Willison", "https://simonwillison.net/atom/everything/", "Simon Willison"),
    # Independent evaluators: a few posts a month, nearly all of them results.
    ("METR", "https://metr.org/feed.xml", "METR"),
    ("ARC Prize", "https://arcprize.org/feed.xml", "ARC Prize"),
    # Added December 2026: they carried chip-bill and AI-safety stories the wire missed or got hours late.
    ("The Information", "https://www.theinformation.com/feed", "The Information"),
    ("Axios", "https://api.axios.com/feed/", "Axios"),
    ("Semafor", "https://www.semafor.com/rss.xml", "Semafor"),
    ("DigiTimes", "https://www.digitimes.com/rss/daily.xml", "DigiTimes"),
)
# Labs that are not on the watchlist by name but whose own news is always wanted.
EXTRA_LAB_FEEDS = (("Mistral News", "https://mistral.ai/rss.xml", "Mistral AI"),)
EXTRA_HF_ORGS = {"mistralai": "Mistral AI", "openai": "OpenAI", "MiniMaxAI": "MiniMax", "xai-org": "xAI"}
OFFICIAL_MIRROR_FEEDS = (
    ("Anthropic News", "https://raw.githubusercontent.com/Olshansk/rss-feeds/main/feeds/feed_anthropic_news.xml", "Anthropic"),
    ("Anthropic Research", "https://raw.githubusercontent.com/Olshansk/rss-feeds/main/feeds/feed_anthropic_research.xml", "Anthropic"),
)
ISSUER_EVENT_FEEDS = {
    "NVDA": "https://investor.nvidia.com/rss/event.aspx",
    "META": "https://investor.atmeta.com/rss/event.aspx",
}
HF_ORGS = {
    "deepseek-ai": "DeepSeek", "Qwen": "Alibaba", "moonshotai": "Moonshot AI",
    "zai-org": "Zhipu AI", "google": "Alphabet / Google", "meta-llama": "Meta",
}
REUTERS_NEWS_GROUPS = (
    (
        "Reuters: Tech, AI & Chips",
        (
            ("Nvidia", '"Nvidia" OR "NVDA"'),
            ("AMD", '"AMD"'),
            ("Intel", '"Intel"'),
            ("TSMC", '"TSMC" OR "Taiwan Semiconductor"'),
            ("Broadcom", '"Broadcom"'),
            ("ASML", '"ASML"'),
            ("Micron", '"Micron"'),
            ("SK Hynix", '"SK Hynix"'),
            ("Samsung", '"Samsung"'),
            ("SanDisk", '"SanDisk"'),
            ("Amazon", '"Amazon" OR "AWS"'),
            ("Alphabet / Google", '"Google" OR "Alphabet" OR "DeepMind"'),
            ("Microsoft", '"Microsoft"'),
            ("Meta", '"Meta"'),
            ("OpenAI", '"OpenAI"'),
            ("Anthropic", '"Anthropic"'),
            ("xAI", '"xAI" OR "Grok"'),
            ("ByteDance", '"ByteDance" OR "TikTok"'),
            ("Thinking Machines Lab", '"Thinking Machines" OR "Mira Murati"'),
            ("DeepSeek", '"DeepSeek"'),
            ("Alibaba", '"Alibaba" OR "Qwen"'),
        ),
    ),
    (
        "Reuters: Macro, Trump & Policy",
        (
            ("Fed Rate", '"Federal Reserve" OR "FOMC" OR "Jerome Powell" OR "Reserve Bank of India" OR "RBI" OR "ECB" OR "Bank of Japan"'),
            ("US Inflation", '"inflation" OR "CPI" OR "PCE" OR "PPI" OR "nonfarm payrolls" OR "India GDP"'),
            ("Marksans Pharma", '"Marksans Pharma"'),
            ("Donald Trump", '"Trump"'),
            ("AI Policy", '"export controls" OR "chip ban" OR "AI regulation" OR "data centers"'),
            ("Michael Burry", '"Michael Burry"'),
            ("Jim Cramer", '"Jim Cramer"'),
        ),
    ),
)
NEWS_GROUP_QUERIES = {
    "Chips & Semiconductors": (
        ("Nvidia", '"Nvidia" OR "NVDA"'),
        ("AMD", '"AMD" OR "Advanced Micro Devices"'),
        ("Intel", '"Intel" OR "INTC"'),
        ("Broadcom", '"Broadcom" OR "AVGO"'),
    ),
    "Memory & Foundry": (
        ("Micron", '"Micron"'),
        ("SK Hynix", '"SK Hynix"'),
        ("Samsung", '"Samsung Electronics" OR "Samsung Semiconductor" OR "Samsung Foundry"'),
        ("SanDisk", '"SanDisk" OR "SNDK"'),
        ("Western Digital", '"Western Digital" OR "WDC"'),
        ("TSMC", '"TSMC" OR "Taiwan Semiconductor"'),
    ),
    "Hyperscalers & Cloud": (
        ("Amazon", '"Amazon" OR "AMZN" OR "AWS"'),
        ("Alphabet / Google", '"Google" OR "Alphabet" OR "DeepMind" OR "GOOGL"'),
        ("Microsoft", '"Microsoft" OR "MSFT" OR "Azure"'),
        ("Meta", '"Meta Platforms" OR "Meta AI" OR "Llama"'),
    ),
    "US AI Labs": (
        ("OpenAI", '"OpenAI"'),
        ("Anthropic", '"Anthropic"'),
        ("Thinking Machines Lab", '"Thinking Machines Lab" OR "Mira Murati"'),
        ("xAI", '"xAI"'),
    ),
    "China AI Labs": (
        ("DeepSeek", '"DeepSeek"'),
        ("Alibaba", '"Alibaba" OR "Qwen"'),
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
    'tariff OR sanctions OR "export controls" OR antitrust OR '
    'leaked OR whistleblower OR scandal OR sabotage OR smuggled'
)
CHIP_INFRA_TRIGGER_TERMS = (
    'Blackwell OR Rubin OR HBM OR HBM4 OR foundry OR 2nm OR 18A OR "data center" OR '
    '"AI chip" OR GPU OR TPU OR Trainium OR MI350 OR MI400 OR NAND OR DRAM OR '
    '"mass production" OR capex OR "export controls" OR "chip ban" OR "halts shipments" OR '
    'smuggled OR leaked OR outage OR acquires OR earnings OR guidance'
)
AI_PRODUCT_TRIGGER_TERMS = (
    'launches OR unveils OR introduces OR releases OR "new model" OR "model release" OR '
    '"open weights" OR benchmark OR Claude OR Gemini OR GPT OR Codex OR Llama OR Qwen OR '
    'DeepSeek OR Kimi OR GLM OR Inkling OR "API pricing" OR "price cut" OR outage OR '
    'funding OR valuation OR leaked OR whistleblower OR backlash'
)
AI_USAGE_TRIGGER_TERMS = (
    '"quota reset" OR "resets quota" OR "resetting Gemini quota" OR "usage allowance" OR '
    '"usage limits" OR "rate limits" OR "extra usage" OR "bonus credits" OR "free credits" OR '
    '"2x usage" OR "banked reset" OR "billing mistake" OR "free tier" OR '
    'leaked OR unreleased OR codename OR "system prompt" OR whistleblower OR '
    'sabotage OR walkout OR smuggled OR scandal OR backlash'
)
NEWS_GROUP_TRIGGERS = {
    "Chips & Semiconductors": CHIP_INFRA_TRIGGER_TERMS,
    "Memory & Foundry": CHIP_INFRA_TRIGGER_TERMS,
    "Hyperscalers & Cloud": AI_PRODUCT_TRIGGER_TERMS,
    "US AI Labs": AI_PRODUCT_TRIGGER_TERMS,
    "China AI Labs": AI_PRODUCT_TRIGGER_TERMS,
}
# Short enough to fit beside the names in one Google News search (see GNEWS_MAX_WORDS).
AI_USAGE_FOCUS_TERMS = '"usage limits" OR "rate limits" OR leaked OR unreleased OR reset OR outage'
POLICY_FOCUS_TERMS = 'tariffs OR sanctions OR "export controls" OR "executive order" OR chips OR ban'
COMPANY_CATALYST_NEWS_GROUPS = (
    (
        "AI Leaks, Resets & Controversies",
        (
            ("Alphabet / Google", '"Antigravity" OR "Gemini CLI" OR "Gemini API" OR "Google DeepMind"'),
            ("OpenAI", '"OpenAI" OR "ChatGPT" OR "Codex"'),
            ("Anthropic", '"Claude Code" OR "Anthropic"'),
            ("Thinking Machines Lab", '"Thinking Machines Lab" OR "Mira Murati"'),
            ("Nvidia", '"Nvidia" OR "Blackwell"'),
            ("Meta", '"Meta AI" OR "Meta"'),
            ("DeepSeek", '"DeepSeek"'),
        ),
        AI_USAGE_FOCUS_TERMS,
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
    (
        "Burry & Cramer",
        (
            ("Michael Burry", '"Michael Burry" OR "Scion Asset Management"'),
            ("Jim Cramer", '"Jim Cramer"'),
        ),
        f"{BURRY_TRIGGER_TERMS} OR {CRAMER_TRIGGER_TERMS}",
    ),
    (
        "Trump & AI Policy",
        (
            ("Donald Trump", '"Donald Trump" OR "Trump"'),
            ("AI Policy", AI_POLICY_QUERY),
        ),
        POLICY_FOCUS_TERMS,
    ),
    (
        "Inflation & Fed",
        (
            ("US Inflation", '"US inflation" OR "U.S. inflation" OR "CPI" OR "Consumer Price Index" OR "PCE inflation" OR "Core PCE" OR "PPI" OR "nonfarm payrolls" OR "India CPI" OR "India GDP"'),
            ("Fed Rate", '"Federal Reserve" OR "FOMC" OR "Fed rate" OR "Jerome Powell" OR "Fed Chair" OR "Reserve Bank of India" OR "RBI" OR "SEBI" OR "ECB" OR "Bank of Japan" OR "Marksans Pharma"'),
        ),
        f"{INFLATION_TRIGGER_TERMS} OR {FED_TRIGGER_TERMS} OR approval OR USFDA OR repo OR payrolls OR SEBI",
    ),
)
SOCIAL_NEWS_GROUPS = (
    (
        "Google & DeepMind",
        "Alphabet / Google",
        "x",
        ("googledeepmind", "googleaistudio", "geminiapp", "officiallogank", "_mohansolo", "demishassabis", "jeffdean", "joshwoodward"),
    ),
    (
        "OpenAI",
        "OpenAI",
        "x",
        ("openai", "openaidevs", "sama", "gdb", "thsottiaux", "markchen90", "_catwu", "trq212"),
    ),
    (
        "Anthropic & Thinking Machines",
        "",
        "x",
        ("anthropicai", "claudeai", "bcherny", "alexalbert__", "mikeyk", "thinkymachines", "miramurati", "johnschulman2"),
    ),
    (
        "AI Leak & Release Trackers",
        "",
        "x",
        ("testingcatalog", "legit_api", "btibor91", "scaling01", "kimmonismus"),
    ),
    (
        "Chips, Asia AI & Voices",
        "",
        "x",
        ("nvidia", "nvidiaai", "deepseek_ai", "alibaba_qwen", "kimi_moonshot", "zai_org", "aiatmeta", "jimcramer", "michaeljburry"),
    ),
    (
        "Donald Trump",
        "Donald Trump",
        "truth",
        ("realDonaldTrump",),
    ),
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
X_POST = re.compile(r"/([a-z0-9_]{1,15})/status/(\d+)(?:/(?:photo|video)/\d+)?/?", re.I)
TRUTH_POST = re.compile(r"/@([a-z0-9_.-]+)/posts/(\d+)/?", re.I)
X_HOSTS = {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
TRUTH_HOSTS = {"truthsocial.com", "www.truthsocial.com"}
GNEWS_ARTICLE_PATH = re.compile(r"^/(?:rss/)?articles/([^/?#]+)")
GNEWS_SIGNATURE_RE = re.compile(r'data-n-a-sg="([^"]+)"')
GNEWS_TIMESTAMP_RE = re.compile(r'data-n-a-ts="(\d+)"')
GNEWS_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
REPOST_PREFIX = re.compile(r"^(?:RT\s+@|retweet(?:ed)?\b)", re.I)
REPOSTED_ANYWHERE = re.compile(r"\breposted\b", re.I)
OEMBED_PARAGRAPH = re.compile(r"<p\b[^>]*>(.*?)</p>", re.I | re.S)
CHANGELOG_DATE_HEADING = re.compile(
    r"^##\s+([A-Z][a-z]+\s+\d{1,2},\s+20\d{2})(?:\s+\{%\s*id=[\"']([^\"']+)[\"']\s*%\})?\s*$",
    re.M,
)
MARKDOWN_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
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
GOOGLE_NEWS_GAP_SECONDS = 0.45
GOOGLE_NEWS_RETRY_STATUSES = frozenset({429, 502, 503, 504})
GOOGLE_NEWS_MAX_RETRIES = 3
GOOGLE_NEWS_429_COOLDOWN_SECONDS = 3.0
_gnews_lock = threading.Lock()
_gnews_next = 0.0
_thread_local_session = threading.local()
_http_cache_lock = threading.Lock()
RUNTIME_CACHE_MAX_ENTRIES = 256
_CACHE_MISS = object()
_runtime_cache_lock = threading.Lock()
_decoded_url_cache: OrderedDict[str, str] = OrderedDict()
_enriched_x_cache: OrderedDict[str, dict] = OrderedDict()
_article_summary_cache: OrderedDict[str, str] = OrderedDict()
_sec_brief_cache: OrderedDict[str, str] = OrderedDict()
_entity_gloss_cache: OrderedDict[str, str] = OrderedDict()
ANTHROPIC_RELEASE_NOTES_PREFIX = re.compile(r"^claude\s+platform\s+release\s+notes\b", re.I)
RELEASE_NOTE_DATE_ONLY = re.compile(
    r"^(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{1,2},?\s+20\d{2}\.?$",
    re.I,
)


def _session() -> requests.Session:
    session = getattr(_thread_local_session, "session", None)
    if session is None:
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        _thread_local_session.session = session
    return session


def _cache_get(cache: OrderedDict, key: str):
    with _runtime_cache_lock:
        if key not in cache:
            return _CACHE_MISS
        cache.move_to_end(key)
        value = cache[key]
        return dict(value) if isinstance(value, dict) else value


def _cache_set(cache: OrderedDict, key: str, value) -> None:
    stored = dict(value) if isinstance(value, dict) else value
    with _runtime_cache_lock:
        cache[key] = stored
        cache.move_to_end(key)
        while len(cache) > RUNTIME_CACHE_MAX_ENTRIES:
            cache.popitem(last=False)


def clear_runtime_caches() -> None:
    """Clear thread-safe per-process decode, X enrichment, article summary, entity gloss, and usage tracker caches."""
    with _runtime_cache_lock:
        _decoded_url_cache.clear()
        _enriched_x_cache.clear()
        _article_summary_cache.clear()
        _entity_gloss_cache.clear()
        _sec_brief_cache.clear()
        _article_context_cache.clear()
        _usage_tracker_cache.clear()


def _read_http_cache(http_cache: object | None, cache_key: str) -> tuple[str, str]:
    if http_cache is None:
        return ("", "")
    getter = getattr(http_cache, "get_feed_cache", None)
    if not callable(getter):
        return ("", "")
    try:
        with _http_cache_lock:
            result = getter(cache_key)
        if isinstance(result, tuple) and len(result) == 2:
            return (str(result[0] or "").strip(), str(result[1] or "").strip())
    except Exception as error:
        LOG.debug("Feed HTTP cache read failed (%s).", type(error).__name__)
    return ("", "")


def _read_http_cache_entry(http_cache: object | None, cache_key: str, now: datetime) -> tuple[str, str, str, str]:
    if http_cache is None:
        return ("", "", "", "")
    entry_getter = getattr(http_cache, "get_feed_cache_entry", None)
    if callable(entry_getter):
        try:
            with _http_cache_lock:
                cached = entry_getter(cache_key, now)
            if isinstance(cached, tuple) and len(cached) == 4:
                return tuple(str(v or "").strip() if i != 2 else str(v or "") for i, v in enumerate(cached))  # type: ignore[return-value]
        except Exception as error:
            LOG.debug("Feed HTTP cache entry read failed (%s).", type(error).__name__)
            return ("", "", "", "")
    etag, lm = _read_http_cache(http_cache, cache_key)
    return (etag, lm, "", "")


def _write_http_cache(
    http_cache: object | None, cache_key: str, response: requests.Response, now: datetime,
) -> None:
    if http_cache is None:
        return
    setter = getattr(http_cache, "set_feed_cache", None)
    if not callable(setter):
        return
    etag = str(response.headers.get("ETag") or "").strip()
    last_modified = str(response.headers.get("Last-Modified") or "").strip()
    if not etag and not last_modified:
        return
    raw_content = getattr(response, "content", b"")
    body = ""
    if isinstance(raw_content, (bytes, bytearray)) and 0 < len(raw_content) <= 512 * 1024:
        body = raw_content.decode("utf-8", errors="replace")
    content_type = str(response.headers.get("Content-Type") or "").strip()
    try:
        with _http_cache_lock:
            try:
                setter(cache_key, etag, last_modified, now, body=body, content_type=content_type)
            except TypeError:
                setter(cache_key, etag, last_modified, now)
    except Exception as error:
        LOG.debug("Feed HTTP cache write failed (%s).", type(error).__name__)


def _cached_response(url: str, body: str, content_type: str) -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    response.url = url
    response._content = body.encode("utf-8")
    if content_type:
        response.headers["Content-Type"] = content_type
    return response


def _get_conditional(
    url: str,
    timeout: float,
    *,
    now: datetime,
    http_cache: object | None = None,
    cache_key: str | None = None,
    headers: dict | None = None,
    params: dict | None = None,
    sec: bool = False,
) -> requests.Response | None:
    request_headers = dict(headers) if headers else {}
    key = cache_key or url
    cached_body = ""
    cached_ct = ""
    if http_cache is not None:
        etag, last_modified, cached_body, cached_ct = _read_http_cache_entry(http_cache, key, now)
        if etag:
            request_headers["If-None-Match"] = etag
        if last_modified:
            request_headers["If-Modified-Since"] = last_modified
    kwargs: dict = {}
    if request_headers:
        kwargs["headers"] = request_headers
    if params is not None:
        kwargs["params"] = params
    if sec:
        kwargs["sec"] = True
    response = _get(url, timeout, **kwargs)
    if http_cache is not None:
        if response.status_code == 304:
            if cached_body:
                return _cached_response(url, cached_body, cached_ct)
            return None
        if response.status_code == 200:
            _write_http_cache(http_cache, key, response, now)
    return response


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


HTTP_MAX_RESPONSE_BYTES = 10_000_000
HTTP_BODY_DEADLINE_FACTOR = 3.0


def _read_bounded_body(response: requests.Response, timeout: float) -> None:
    """Load a streamed body with a size cap and a total wall-clock deadline.

    requests' timeout only bounds each socket read, so a server that drips bytes
    (or sends an endless body) could otherwise hold a fetch worker for the whole run.
    """
    try:
        budget = float(sum(timeout) if isinstance(timeout, tuple) else timeout)
    except (TypeError, ValueError):
        budget = 10.0
    if getattr(response, "raw", None) is None:
        # Already-buffered body (no live stream to bound); just enforce the size cap.
        if len(response.content or b"") > HTTP_MAX_RESPONSE_BYTES:
            raise ValueError("Response body exceeded the size cap")
        return
    deadline = time.monotonic() + max(budget, 1.0) * HTTP_BODY_DEADLINE_FACTOR
    chunks: list[bytes] = []
    total = 0
    try:
        for chunk in response.iter_content(chunk_size=65536):
            if chunk:
                total += len(chunk)
                if total > HTTP_MAX_RESPONSE_BYTES:
                    raise ValueError("Response body exceeded the size cap")
                chunks.append(chunk)
            if time.monotonic() > deadline:
                raise requests.Timeout("Response body exceeded the total read deadline")
    except BaseException:
        response.close()
        raise
    response._content = b"".join(chunks)
    response._content_consumed = True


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
    response = _session().get(
        url, timeout=timeout, headers=request_headers, params=params, allow_redirects=not authenticated,
        stream=True,
    )
    _read_bounded_body(response, timeout)
    response.raise_for_status()
    if authenticated and response.is_redirect:
        raise ValueError("Authenticated feed redirected")
    return response


def _post(
    url: str,
    timeout: float,
    *,
    headers: dict | None = None,
    data: dict | None = None,
    params: dict | None = None,
) -> requests.Response:
    request_headers = {"User-Agent": "PhoneAlertBot/1.0", **(headers or {})}
    response = _session().post(
        url, timeout=timeout, headers=request_headers, data=data, params=params, allow_redirects=True,
        stream=True,
    )
    _read_bounded_body(response, timeout)
    response.raise_for_status()
    return response


_ESCAPED_HTML_TAG_RE = re.compile(r"&lt;\s*/?(?:p|div|br|b|strong|em|i|a|ul|ol|li|table|tr|td|th|span|h[1-6])\b", re.I)


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in {"script", "style"}:
            self._skip_depth += 1
        elif not self._skip_depth and tag in {"br", "p", "li", "div", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self._skip_depth > 0:
            self._skip_depth -= 1
        elif not self._skip_depth and tag in {"p", "li", "div", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)


def _plain(value: str) -> str:
    parser = _TextParser()
    text = str(value or "")
    # Company-specific EDGAR Atom encodes markup inside an HTML summary; unescape only when escaped HTML tags exist.
    if _ESCAPED_HTML_TAG_RE.search(text):
        text = unescape(text)
    parser.feed(text)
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
    for field in ("published", "updated", "created"):
        raw = entry.get(field)
        if not isinstance(raw, str) or not raw.strip():
            continue
        iso = _iso_datetime(raw.strip())
        if iso is not None:
            return iso.astimezone(UTC)
        try:
            dt = parsedate_to_datetime(raw.strip())
            if dt.tzinfo is not None:
                return dt.astimezone(UTC)
        except (TypeError, ValueError, OverflowError):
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


def search_news(query: str, timeout: float = 8.0) -> list[Candidate]:
    """One plain Google News search, used to see when a story was first reported."""
    response = _gnews_get(timeout, {"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    return _rss_candidates(response, "Google News: search")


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
        content_blocks = entry.get("content")
        if isinstance(content_blocks, list):
            for block in content_blocks:
                if isinstance(block, dict) and block.get("value"):
                    content_text = _plain(block.get("value", ""))
                    if len(content_text) > len(summary):
                        summary = content_text
                    break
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


# These publish a date with no time, which reads as midnight. An evening launch then looks up to a day old
# and misses the 12-hour window, so such a post counts from the end of its day instead.
DATE_ONLY_FEEDS = frozenset({"Anthropic News", "Anthropic Research", "Anthropic Release Notes", "OpenAI News",
                             "Claude Changelog", "Codex Changelog"})


def _with_day_end(item: Candidate, now: datetime) -> Candidate:
    stamp = item.published_at
    if stamp is None or stamp > now or stamp.astimezone(UTC).time() != datetime.min.time():
        return item
    return replace(item, published_at=min(now, stamp + timedelta(days=1)))


def fetch_official_rss(now: datetime, *, name: str, url: str, entity: str,
                       timeout: float, verified: bool = True,
                       http_cache: object | None = None) -> list[Candidate]:
    response = _get_conditional(url, timeout, now=now, http_cache=http_cache)
    if response is None:
        return []
    items = _rss_candidates(response, name, entity=entity, verified=verified)
    if name in DATE_ONLY_FEEDS:
        items = [_with_day_end(item, now) for item in items]
    return items


def fetch_official_macro(
    now: datetime, *, name: str, url: str, entity: str, timeout: float, max_age_minutes: int,
    http_cache: object | None = None,
) -> list[Candidate]:
    records = fetch_official_rss(
        now, name=name, url=url, entity=entity, timeout=timeout, http_cache=http_cache,
    )
    if not records:
        return []

    def load_text(release_url: str) -> str:
        parsed = urlsplit(release_url)
        if parsed.scheme != "https" or parsed.hostname not in OFFICIAL_MACRO_HOSTS or parsed.username is not None:
            raise ValueError("Macro release did not link to a supported public agency")
        response = _get(release_url, min(timeout, 10))
        if response.url and urlsplit(response.url).hostname not in OFFICIAL_MACRO_HOSTS:
            raise ValueError("Macro release redirected outside the supported public agencies")
        return _plain(response.content.decode("utf-8", errors="replace"))

    alerts = macro_candidates(records, now, max_age_minutes=max_age_minutes, load_text=load_text)
    if (
        http_cache is not None
        and not alerts
        and fresh_unparsed_release(records, now, max_age_minutes=max_age_minutes)
    ):
        setter = getattr(http_cache, "set_feed_cache", None)
        if callable(setter):
            try:
                with _http_cache_lock:
                    setter(url, "", "", now)
            except Exception as error:
                LOG.debug("Could not clear macro feed cache (%s).", type(error).__name__)
            else:
                LOG.warning("Official %s release had no figures; the feed will be fetched again next poll.", name)
    return alerts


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
        site, title = name.removesuffix(" Status"), _plain(title)
        if site.lower() not in title.lower():
            title = f"{site} outage: {title}"  # "Incident with Pages" says nothing on its own
        items.append(Candidate(
            title=title, url=f"https://{origin.hostname}/incidents/{identity}", source=name,
            kind="status", entity=entity, verified=True, published_at=published,
            summary=" - ".join(part for part in (impact, _latest_status_note(incident)) if part),
            external_id=f"{origin.hostname}:{identity}",
        ))
    return items


def _latest_status_note(incident: dict) -> str:
    updates = incident.get("incident_updates")
    latest = updates[0] if isinstance(updates, list) and updates and isinstance(updates[0], dict) else {}
    return _plain(str(latest.get("body") or ""))[:400]


def _incident_url(page: str, identity: str) -> str:
    """A link of its own for an incident the site lists without one, so a later incident is not taken for a repeat."""
    return f"{page}?id={sha256(identity.encode('utf-8')).hexdigest()[:12]}"


def fetch_aws_events(now: datetime, *, url: str = AWS_EVENTS_URL, timeout: float = 10.0) -> list[Candidate]:
    """Open AWS incidents of at least "performance issues" (2) or "disruption" (3) that began in the last day."""
    response = _get(url, min(timeout, 8))
    raw = response.content
    events = json.loads(raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig"))
    if not isinstance(events, list):
        raise ValueError("AWS did not return an event list")
    items = []
    for event in events:
        if not isinstance(event, dict) or str(event.get("status")) not in {"2", "3"}:
            continue
        try:
            started = datetime.fromtimestamp(int(event["date"]), UTC)
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
        if not now - timedelta(hours=24) <= started <= now + timedelta(minutes=5):
            continue
        log = [row for row in event.get("event_log") or [] if isinstance(row, dict)]
        note = _plain(str(max(log, key=lambda row: str(row.get("timestamp") or ""))["message"] or "")) if log and all(
            "message" in row for row in log) else ""
        region, service = _plain(str(event.get("region_name") or "")), _plain(str(event.get("service_name") or ""))
        problem = _plain(str(event.get("summary") or "operational issue"))
        identity = str(event.get("arn") or f"{event['date']}:{region}:{service}")
        items.append(Candidate(
            title=f"AWS outage: {problem} for {service or 'several services'}{f' in {region}' if region else ''}",
            url=_incident_url("https://health.aws.amazon.com/health/status", identity), source="AWS Status", kind="status", entity="Amazon",
            verified=True, published_at=started, summary=note[:600],
            external_id=f"aws:{identity[-120:]}",
        ))
    return items


def fetch_status_rss(
    now: datetime, *, name: str, url: str, entity: str, timeout: float, http_cache: object | None = None,
) -> list[Candidate]:
    """Open incidents from a status page that only offers RSS. One incident listed per product counts once."""
    response = _get_conditional(url, min(timeout, 8), now=now, http_cache=http_cache)
    if response is None:
        return []
    items, seen = [], set()
    for entry in _feeds_entries(response)[:60]:
        published = _entry_time(entry)
        title, note = _plain(entry.get("title", "")), _plain(entry.get("summary", ""))
        if not title or published is None or not now - timedelta(hours=24) <= published <= now + timedelta(minutes=5):
            continue
        if re.search(r"status:\s*(?:resolved|completed|scheduled)|severity:\s*(?:info|maintenance|none)", note, re.I):
            continue
        problem = re.sub(r"^\[[^\]]*\]\s*", "", title)
        if problem.lower() in seen:
            continue
        seen.add(problem.lower())
        link = entry.get("link", "")
        identity = entry.get("id", "") or f"{name}:{problem}:{published:%Y-%m-%d}"
        items.append(Candidate(
            title=f"{name.removesuffix(' Status')} outage: {problem}",
            url=link if _http_url(link) else _incident_url(url, identity), source=name,
            kind="status", entity=entity, verified=True, published_at=published, summary=note[:600],
            external_id=identity,
        ))
    return items


def _per_million(value: object) -> str:
    try:
        price = float(value) * 1_000_000
    except (TypeError, ValueError):
        return ""
    return f"${price:.2f}".removesuffix(".00") if price > 0 else ""


def fetch_openrouter_models(now: datetime, *, url: str = OPENROUTER_MODELS_URL, timeout: float = 10.0) -> list[Candidate]:
    """Models that followed labs have just added to OpenRouter's public catalogue, sometimes before the announcement."""
    payload = _get(url, timeout).json()
    models = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        raise ValueError("OpenRouter did not return a model list")
    items = []
    for model in models:
        slug = str(model.get("id") or "") if isinstance(model, dict) else ""
        lab, _, short = slug.partition("/")
        # ":free" and ":batch" are cheaper routes to the same model, and "~" marks an alias that moves.
        if not short or ":" in slug or lab not in OPENROUTER_LABS or not re.fullmatch(r"[A-Za-z0-9._/-]+", slug):
            continue
        try:
            created = datetime.fromtimestamp(int(model["created"]), UTC)
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
        if not now - timedelta(hours=48) <= created <= now + timedelta(minutes=5):
            continue
        pricing = model.get("pricing") if isinstance(model.get("pricing"), dict) else {}
        cost = [_per_million(pricing.get("prompt")), _per_million(pricing.get("completion"))]
        size = model.get("context_length")
        facts = [f"{size:,}-token context" if isinstance(size, int) and size > 0 else "",
                 f"{cost[0]} per million input tokens and {cost[1]} per million output tokens" if all(cost) else ""]
        name = _plain(str(model.get("name") or short))
        items.append(Candidate(
            title=f"{name.replace(': ', ' ', 1)} is now available on OpenRouter", url=f"https://openrouter.ai/{slug}",
            source="OpenRouter", kind="model", entity=OPENROUTER_LABS[lab], verified=True, published_at=created,
            summary=" ".join(part for part in (
                f"Listed with a {', '.join(f for f in facts if f)}." if any(facts) else "",
                _plain(str(model.get("description") or ""))[:500]) if part),
            external_id=f"openrouter:{slug}",
        ))
    return items


def fetch_bis_rules(now: datetime, *, url: str = BIS_RULES_URL, timeout: float = 10.0) -> list[Candidate]:
    """US export-control rules as published: entity-list additions and chip rules, from the Federal Register."""
    payload = _get(url, timeout).json()
    rows = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("The Federal Register did not return a document list")
    items = []
    for row in rows:
        if not isinstance(row, dict) or row.get("type") not in {"Rule", "Proposed Rule"}:
            continue
        # The day's issue comes out at 8:45 in Washington.
        published = _iso_datetime(f"{row.get('publication_date')}T13:45:00+00:00")
        title, link = _plain(str(row.get("title") or "")), str(row.get("html_url") or "")
        if not title or not _http_url(link) or published is None or published > now + timedelta(minutes=5):
            continue
        items.append(Candidate(
            title=f"US Commerce Department {'proposes' if row['type'] == 'Proposed Rule' else 'publishes'} export rule: {title}",
            url=link, source="Federal Register", kind="regulator", entity="AI Policy", verified=True, published_at=published,
            summary=_plain(str(row.get("abstract") or ""))[:1500], external_id=f"fr:{row.get('document_number')}",
        ))
    return items


def fetch_gcp_status(
    now: datetime,
    *,
    name: str = GCP_STATUS_FEED[0],
    url: str = GCP_STATUS_FEED[1],
    entity: str = GCP_STATUS_FEED[2],
    timeout: float = 10.0,
    http_cache: object | None = None,
) -> list[Candidate]:
    response = _get_conditional(url, min(timeout, 5), now=now, http_cache=http_cache)
    if response is None:
        return []
    items = []
    for entry in _feeds_entries(response)[:25]:
        title = _plain(entry.get("title", ""))
        link = entry.get("link", "")
        published = _entry_time(entry)
        if not title or not _http_url(link) or published is None or published > now + timedelta(minutes=5):
            continue
        upper = title.upper()
        if any(marker in upper for marker in ("RESOLVED", "AVAILABLE", "POSTMORTEM", "INCIDENT REPORT", "MINOR")):
            continue
        if not any(marker in upper for marker in ("SERVICE OUTAGE", "SERVICE DISRUPTION", "OUTAGE", "DISRUPTION", "INVESTIGATING", "MAJOR", "CRITICAL")):
            continue
        impact = "critical" if any(marker in upper for marker in ("SERVICE OUTAGE", "CRITICAL")) else "major"
        items.append(Candidate(
            title=title,
            url=link,
            source=name,
            kind="status",
            entity=entity,
            verified=True,
            published_at=published,
            summary=impact,
            external_id=entry.get("id", "") or link,
        ))
    return items


def _clean_markdown(text: str) -> str:
    cleaned = MARKDOWN_LINK.sub(r"\1", text)
    cleaned = cleaned.replace("**", "").replace("`", "")
    return " ".join(cleaned.split())


def fetch_gemini_changelog(
    now: datetime,
    *,
    url: str = GEMINI_CHANGELOG_URL,
    timeout: float = 10.0,
    max_sections: int = 5,
) -> list[Candidate]:
    response = _get(url, timeout, headers={"Accept": "text/markdown, text/plain"})
    text = response.text
    matches = list(CHANGELOG_DATE_HEADING.finditer(text))
    if not matches:
        return []
    base_url = "https://ai.google.dev/gemini-api/docs/changelog"
    items: list[Candidate] = []
    for idx, match in enumerate(matches[:max_sections]):
        date_str = match.group(1)
        anchor = (match.group(2) or "").strip()
        try:
            section_date = datetime.strptime(date_str, "%B %d, %Y").date()
        except ValueError:
            continue
        if section_date > now.date():
            continue
        published = (
            now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
            if section_date == now.date()
            else datetime(section_date.year, section_date.month, section_date.day, 23, 59, tzinfo=UTC)
        )
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        section_body = text[start:end]
        raw_bullets = re.split(r"(?m)^\*\s+", section_body)
        slug_date = section_date.isoformat()
        section_url = f"{base_url}#{anchor or slug_date}"
        for raw_bullet in raw_bullets[1:]:
            cleaned = _clean_markdown(raw_bullet)
            if len(cleaned) < 15:
                continue
            headline, sep, rest = cleaned.partition(":")
            if sep and 8 <= len(headline) <= 140:
                title = headline.strip()
                summary = cleaned[:3000]
            else:
                title = cleaned[:200]
                summary = cleaned[:3000]
            if not re.search(r"\b(?:gemini|google|genie|veo|imagen)\b", title, re.I):
                title = f"Gemini API: {title}"
            items.append(Candidate(
                title=title,
                url=section_url,
                source="Gemini API Changelog",
                kind="news",
                published_at=published,
                summary=summary,
                entity="Alphabet / Google",
                external_id=f"gemini-changelog:{slug_date}:{sha256(cleaned.casefold().encode('utf-8')).hexdigest()}",
                verified=True,
            ))
    return items


def fetch_hacker_news(
    _now: datetime,
    *,
    url: str = HACKER_NEWS_URL,
    min_points: int = 120,
    limit: int = 50,
    timeout: float = 10.0,
) -> list[Candidate]:
    response = _get(
        url,
        timeout,
        params={
            "tags": "story",
            "numericFilters": f"points>{min_points}",
            "hitsPerPage": limit,
        },
    )
    payload = response.json()
    hits = payload.get("hits") if isinstance(payload, dict) else None
    if not isinstance(hits, list):
        raise ValueError("Hacker News Algolia response did not contain hits")
    items: list[Candidate] = []
    for hit in hits[:limit]:
        if not isinstance(hit, dict):
            continue
        object_id = str(hit.get("objectID") or "").strip()
        title = _plain(str(hit.get("title") or ""))
        stamp = _iso_datetime(hit.get("created_at"))
        if not object_id or not title or stamp is None:
            continue
        raw_url = str(hit.get("url") or "").strip()
        story_url = raw_url if _http_url(raw_url) else f"https://news.ycombinator.com/item?id={object_id}"
        points = hit.get("points")
        story_text = _plain(str(hit.get("story_text") or ""))
        prefix = f"Hacker News ({points} points)" if isinstance(points, int) else "Hacker News"
        summary = f"{prefix}. {story_text}" if story_text else prefix
        items.append(Candidate(
            title=title,
            url=story_url,
            source="Hacker News",
            kind="news",
            published_at=stamp,
            summary=summary[:3000],
            entity="",
            external_id=f"hn:{object_id}",
            verified=False,
        ))
    return items


def decode_google_news_url(url: str, timeout: float = 10.0) -> str:
    """Decode a news.google.com article wrapper URL to its canonical target URL."""
    if not isinstance(url, str) or not url:
        return url
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or (parsed.hostname or "").lower() != "news.google.com":
            return url
        match = GNEWS_ARTICLE_PATH.match(parsed.path)
        if not match:
            return url
        token = match.group(1)
        cached = _cache_get(_decoded_url_cache, token)
        if cached is not _CACHE_MISS:
            return cached
        page = _get(
            f"https://news.google.com/rss/articles/{token}",
            timeout,
            headers=GNEWS_BROWSER_HEADERS,
        )
        sg_match = GNEWS_SIGNATURE_RE.search(page.text)
        ts_match = GNEWS_TIMESTAMP_RE.search(page.text)
        if not sg_match or not ts_match:
            return url
        inner = json.dumps([
            "garturlreq",
            [
                ["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None, None, None, 0, 1],
                "X",
                "X",
                1,
                [1, 1, 1],
                1,
                1,
                None,
                0,
                0,
                None,
                0,
            ],
            token,
            int(ts_match.group(1)),
            sg_match.group(1),
        ])
        req_payload = [[["Fbv4je", inner, None, "generic"]]]
        batch = _post(
            "https://news.google.com/_/DotsSplashUi/data/batchexecute",
            timeout,
            headers={
                **GNEWS_BROWSER_HEADERS,
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "Referer": "https://news.google.com/",
            },
            data={"f.req": json.dumps(req_payload)},
        )
        body = batch.text.lstrip()
        if body.startswith(")]}'"):
            body = body.split("\n", 1)[1] if "\n" in body else ""
        for chunk in body.splitlines():
            line = chunk.strip()
            if not line.startswith("["):
                continue
            try:
                rows = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rows, list):
                continue
            for row in rows:
                if (
                    isinstance(row, list)
                    and len(row) >= 3
                    and row[0] == "wrb.fr"
                    and row[1] == "Fbv4je"
                    and isinstance(row[2], str)
                ):
                    decoded = json.loads(row[2])
                    if isinstance(decoded, list) and len(decoded) >= 2 and isinstance(decoded[1], str):
                        candidate_url = decoded[1].strip()
                        if _http_url(candidate_url) and (urlsplit(candidate_url).hostname or "").lower() != "news.google.com":
                            _cache_set(_decoded_url_cache, token, candidate_url)
                            return candidate_url
    except Exception:
        return url
    return url


def _parse_x_timestamp(tweet: dict) -> datetime | None:
    epoch = tweet.get("created_timestamp")
    if isinstance(epoch, (int, float)):
        try:
            return datetime.fromtimestamp(epoch, UTC)
        except (ValueError, OverflowError, OSError):
            pass
    raw = tweet.get("created_at")
    if not isinstance(raw, str) or not raw.strip():
        return None
    iso = _iso_datetime(raw)
    if iso is not None:
        return iso.astimezone(UTC)
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


ARTICLE_SUMMARY_SKIP_HOSTS = frozenset({
    "reuters.com",
    "wsj.com",
    "ft.com",
    "bloomberg.com",
    "scmp.com",
    "barrons.com",
    "x.com",
    "twitter.com",
    "truthsocial.com",
    "news.google.com",
    "sec.gov",
})
ARTICLE_SUMMARY_MAX_BYTES = 300_000
ARTICLE_SUMMARY_POOL_MAX_CHARS = 2000
ARTICLE_SUMMARY_MAX_PARAGRAPHS = 8
_ARTICLE_LD_TYPES = frozenset({"newsarticle", "article", "blogposting"})
_X_MARKDOWN_QUOTE_RE = re.compile(r"^\s*(?:>\s*)+(?=[A-Za-z\"'“‘(\[])|^\s*>\s*$")
_ARTICLE_SUMMARY_URL_RE = re.compile(r"(?i)\b(?:https?://|www\.)\S+")
_ARTICLE_SUMMARY_WP_TAIL_RE = re.compile(r"(?i)\bthe\s+post\b.*?\bappeared\s+first\s+on\b.*$")
_ARTICLE_SUMMARY_TRAILING_NOISE_RE = re.compile(
    r"(?i)(?:\s*(?:\[\.{3}\]|\[…\]|\b(?:read\s+more|continue\s+reading|more)\s*(?:\.{3}|…)))+\s*$"
)
_ARTICLE_SUMMARY_BOILERPLATE_RE = re.compile(
    r"^(?:"
    r"read\s+the\s+latest\b|"
    r"breaking\s+news\b|"
    r"get\s+the\s+latest\b|"
    r"latest\s+(?:news|tech\s+news|technology\s+news|updates)\b|"
    r"sign\s+up\s+(?:for|to)\b|"
    r"subscribe\s+to\b|"
    r"log\s*in\s+or\s+sign\s+up\b|"
    r"please\s+(?:enable\s+javascript|verify\s+you\s+are\s+a\s+human|sign\s+in|log\s+in)\b|"
    r"enable\s+javascript\b|"
    r"javascript\s+is\s+(?:disabled|required)\b|"
    r"we\s+use\s+cookies\b|"
    r"this\s+(?:site|website)\s+uses\s+cookies\b|"
    r"your\s+privacy\s+(?:matters|is\s+important)\b|"
    r"access\s+denied\b|"
    r"just\s+a\s+moment\b|"
    r"403\s+forbidden\b|"
    r"all\s+rights\s+reserved\b|"
    r"follow\s+us\s+on\b|"
    r"share\s+this\s+(?:article|post|story)\b|"
    r"contribute\s+to\s+\S+\s+development\s+by\s+creating\s+an\s+account\s+on\s+github\b"
    r")",
    re.I,
)
_ARTICLE_BYLINE_PREFIX_RE = re.compile(
    r"^(?:by|posted\s+by|written\s+by|authored\s+by|author\s*:)\s+",
    re.I,
)
_ARTICLE_BYLINE_ROLE_RE = re.compile(
    r"\b(?:(?:staff|senior|principal|lead|chief|associate|distinguished|software|ml|ai)\s+)?"
    r"(?:research\s+scientist|research\s+engineer|software\s+engineer|principal\s+engineer|"
    r"staff\s+engineer|engineer|researcher|editor|correspondent|reporter|columnist|"
    r"contributor|analyst|professor|fellow)\b",
    re.I,
)
_ARTICLE_SENTENCE_END_RE = re.compile(r"[.!?](?:\s|$)")
_ARTICLE_ISSUE_TEMPLATE_RE = re.compile(
    r"(?:"
    r"\benvironment\s+context\b|"
    r"\bsteps\s+to\s+reproduce\b|"
    r"\bexpected\s+behaviou?r\b|"
    r"\bactual\s+behaviou?r\b|"
    r"\bdescribe\s+the\s+bug\b|"
    r"\bsystem\s+info(?:rmation)?\s*:|"
    r"\bterminal\s+emulator\s*:|"
    r"\boperating\s+system\s*:|"
    r"\bOS\s*:\s*\S|"
    r"\bShell\s*:\s*\S"
    r")",
    re.I,
)
_GITHUB_ISSUE_PATH_RE = re.compile(r"^/[^/]+/[^/]+/(?:issues|pull)/\d+(?:/|$)", re.I)
_GITHUB_UI_CHROME_RE = re.compile(
    r"(?:"
    r"we\s+read\s+every\s+piece\s+of\s+feedback|"
    r"to\s+see\s+all\s+available\s+qualifiers|"
    r"use\s+saved\s+searches\s+to\s+filter|"
    r"you\s+(?:signed\s+(?:in|out)|switched\s+accounts)\s+(?:with|in|on)\s+another\s+tab|"
    r"reload\s+to\s+refresh\s+your\s+session|"
    r"have\s+a\s+question\s+about\s+this\s+project|"
    r"sign\s+up\s+for\s+a\s+free\s+github\s+account|"
    r"already\s+on\s+github|"
    r"uh\s+oh!\s+there\s+was\s+an\s+error|"
    r"cancel\s+submit\s+feedback|"
    r"contribute\s+to\s+\S+\s+development\s+by\s+creating\s+an\s+account\s+on\s+github"
    r")",
    re.I,
)
_GITHUB_SKIP_HEADING_RE = re.compile(
    r"(?:"
    r"\benvironment(?:\s+context)?\b|"
    r"\bsystem\s+info(?:rmation)?\b|"
    r"\b(?:cli\s+|app\s+|client\s+)?versions?\b|"
    r"\boperating\s+system\b|"
    r"\bsteps\s+to\s+reproduce\b|"
    r"\b(?:to\s+)?reproduce\b|"
    r"\breproduction(?:\s+steps)?\b|"
    r"\bchecklist\b|"
    r"\bprerequisites\b|"
    r"\bscreenshots?\b|"
    r"\b(?:relevant\s+)?logs?(?:\s*/\s*output)?\b|"
    r"\bstack\s+trace\b|"
    r"\bexpected\s+behaviou?r\b"
    r")",
    re.I,
)
_GITHUB_EXPLANATORY_HEADING_RE = re.compile(
    r"(?:"
    r"\bactual\s+behaviou?r\b|"
    r"\bsummary\b|"
    r"\b(?:bug\s+|issue\s+)?description\b|"
    r"\bdescribe\s+the\s+bug\b|"
    r"\bproblem(?:\s+statement)?\b|"
    r"\bwhat\s+happened\b|"
    r"\broot\s+cause\b|"
    r"\bimpact\b|"
    r"\boverview\b"
    r")",
    re.I,
)
_GITHUB_BOLD_SUBHEADING_RE = re.compile(r"^\*\*([^*]{2,60})\*\*:?\s*(.*)$")
_GITHUB_HTML_TAG_NAMES = frozenset({
    "a", "b", "blockquote", "br", "code", "details", "div", "em", "h1", "h2", "h3", "h4", "h5", "h6",
    "hr", "i", "img", "li", "ol", "p", "pre", "span", "strong", "sub", "summary", "sup", "table",
    "tbody", "td", "th", "thead", "tr", "ul",
})
_GITHUB_PLACEHOLDER_TAG_RE = re.compile(r"<([A-Za-z][A-Za-z0-9_-]{1,30})>")
_GITHUB_INLINE_LABEL_RE = re.compile(
    r"^(?:describe\s+the\s+bug|bug\s+description|description|summary|"
    r"actual\s+behaviou?r|problem(?:\s+statement)?|issue(?:\s+description)?|"
    r"details|what\s+happened|root\s+cause)\s*[:\-–—]\s*",
    re.I,
)
_GITHUB_METADATA_LINE_RE = re.compile(
    r"^(?:os|operating\s+system|shell|terminal(?:\s+emulator)?|version|cli\s+version|"
    r"platform|node|python|commit|model|provider|arch|cpu|gpu|browser)\s*:",
    re.I,
)
_GITHUB_OG_PROSE_SPLIT_RE = re.compile(
    r"\b(?:describe\s+the\s+bug|bug\s+description|description|summary|"
    r"actual\s+behaviou?r|what\s+happened|root\s+cause)\s*[:\-–—]\s*",
    re.I,
)
_GITHUB_TRAILING_SECTION_RE = re.compile(
    r"\b(?:steps\s+to\s+reproduce|environment\s+context|expected\s+behaviou?r|"
    r"system\s+info(?:rmation)?|additional\s+context)\s*[:\-–—]?.*$",
    re.I,
)


def _clean_x_post_text(text: str) -> str:
    """Clean Markdown quote prefixes and normalize stray newlines/tabs in X post text."""
    if not isinstance(text, str) or not text:
        return ""
    normalized = unescape(text).replace("\r\n", "\n").replace("\r", "\n")
    cleaned_lines: list[str] = []
    for raw_line in normalized.split("\n"):
        line = _X_MARKDOWN_QUOTE_RE.sub("", raw_line)
        line = re.sub(r"[ \t\f\v]+", " ", line).strip()
        if line:
            cleaned_lines.append(line)
    return "\n".join(cleaned_lines)


def enrich_x_post(url: str, timeout: float = 10.0) -> dict | None:
    """Fetch full text and author metadata for an x.com / twitter.com status URL."""
    if not isinstance(url, str) or not _http_url(url):
        return None
    try:
        parsed = urlsplit(url)
        if (parsed.hostname or "").lower() not in X_HOSTS:
            return None
        match = X_POST.fullmatch(parsed.path)
        if not match:
            return None
        handle, post_id = match.group(1), match.group(2)
    except Exception:
        return None

    cache_key = f"{handle.lower()}:{post_id}"
    cached = _cache_get(_enriched_x_cache, cache_key)
    if cached is not _CACHE_MISS:
        return cached

    # Primary: fxtwitter (returns full untruncated note_tweet text).
    try:
        payload = _get(f"https://api.fxtwitter.com/{handle}/status/{post_id}", timeout).json()
        tweet = payload.get("tweet") if isinstance(payload, dict) else None
        if isinstance(tweet, dict):
            text = _clean_x_post_text(str(tweet.get("text") or ""))
            if not text and isinstance(tweet.get("raw_text"), dict):
                text = _clean_x_post_text(str(tweet["raw_text"].get("text") or ""))
            author_obj = tweet.get("author") if isinstance(tweet.get("author"), dict) else {}
            screen_name = str(author_obj.get("screen_name") or handle).strip().lstrip("@")
            author_name = str(author_obj.get("name") or screen_name).strip()
            quote_obj = tweet.get("quote") if isinstance(tweet.get("quote"), dict) else {}
            quote_author_obj = quote_obj.get("author") if isinstance(quote_obj.get("author"), dict) else {}
            quote_author = str(quote_author_obj.get("screen_name") or "").strip().lstrip("@")
            quote_text = _clean_x_post_text(str(quote_obj.get("text") or ""))
            if not quote_text and isinstance(quote_obj.get("raw_text"), dict):
                quote_text = _clean_x_post_text(str(quote_obj["raw_text"].get("text") or ""))
            article_obj = tweet.get("article") if isinstance(tweet.get("article"), dict) else {}
            article_preview = _clean_x_post_text(str(article_obj.get("preview_text") or ""))
            if text and screen_name:
                result = {
                    "handle": screen_name.lower(),
                    "author": author_name or screen_name,
                    "text": text,
                    "created_at": _parse_x_timestamp(tweet),
                    "url": f"https://x.com/{screen_name}/status/{post_id}",
                    "quote_author": quote_author,
                    "quote_text": quote_text,
                    "article_preview": article_preview,
                }
                _cache_set(_enriched_x_cache, cache_key, result)
                return result
    except Exception:
        pass

    # Fallback: official Twitter oEmbed endpoint.
    try:
        oembed = _get(
            "https://publish.twitter.com/oembed",
            timeout,
            params={"url": f"https://x.com/{handle}/status/{post_id}", "omit_script": "true"},
        ).json()
        if not isinstance(oembed, dict):
            return None
        author_name = str(oembed.get("author_name") or "").strip()
        oembed_handle = handle
        author_url = str(oembed.get("author_url") or "").strip()
        if author_url and _http_url(author_url):
            path_parts = [part for part in urlsplit(author_url).path.split("/") if part]
            if path_parts:
                oembed_handle = path_parts[0].lstrip("@")
        raw_html = str(oembed.get("html") or "")
        para = OEMBED_PARAGRAPH.search(raw_html)
        text = _clean_x_post_text(_plain(para.group(1)) if para else _plain(raw_html))
        if not text:
            return None
        result = {
            "handle": oembed_handle.lower(),
            "author": author_name or oembed_handle,
            "text": text,
            "created_at": None,
            "url": f"https://x.com/{oembed_handle}/status/{post_id}",
            "quote_author": "",
            "quote_text": "",
            "article_preview": "",
        }
        _cache_set(_enriched_x_cache, cache_key, result)
        return result
    except Exception:
        return None


def _is_article_summary_skipped_host(url: str) -> bool:
    if not isinstance(url, str) or not _http_url(url):
        return True
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return True
    if not host:
        return True
    return any(host == skip or host.endswith(f".{skip}") for skip in ARTICLE_SUMMARY_SKIP_HOSTS)


def _clean_article_summary(text: str, *, max_len: int = ARTICLE_SUMMARY_POOL_MAX_CHARS) -> str:
    if not text:
        return ""
    cleaned = _plain(text)
    cleaned = _ARTICLE_SUMMARY_URL_RE.sub("", cleaned)
    cleaned = _ARTICLE_SUMMARY_WP_TAIL_RE.sub("", cleaned)
    cleaned = _ARTICLE_SUMMARY_TRAILING_NOISE_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" -–—|")
    return cleaned[:max_len]


def _is_github_issue_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return host in {"github.com", "www.github.com"} and bool(_GITHUB_ISSUE_PATH_RE.match(parsed.path))


def _is_boilerplate_summary(text: str) -> bool:
    if not text:
        return True
    if _ARTICLE_SUMMARY_BOILERPLATE_RE.match(text):
        return True
    if _ARTICLE_ISSUE_TEMPLATE_RE.search(text):
        return True
    if _ARTICLE_BYLINE_PREFIX_RE.match(text):
        return True
    if not _ARTICLE_SENTENCE_END_RE.search(text) and _ARTICLE_BYLINE_ROLE_RE.search(text):
        return True
    return False


class _ArticleMetaParser(HTMLParser):
    _SKIP_CONTAINERS = frozenset({
        "script", "style", "noscript", "nav", "header", "footer", "aside", "figcaption", "template", "pre",
    })
    _HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.og_description = ""
        self.meta_description = ""
        self.json_ld_blocks: list[str] = []
        self.paragraphs: list[str] = []
        self.paragraph_entries: list[tuple[str, str]] = []
        self._skip_depth = 0
        self._in_json_ld = False
        self._json_ld_parts: list[str] = []
        self._in_heading = False
        self._heading_parts: list[str] = []
        self._current_heading = ""
        self._in_paragraph = False
        self._paragraph_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs if k}
        if lower == "meta":
            content = attr_map.get("content", "").strip()
            if content:
                prop = attr_map.get("property", "").strip().lower()
                name = attr_map.get("name", "").strip().lower()
                if prop == "og:description" and not self.og_description:
                    self.og_description = content
                elif name == "description" and not self.meta_description:
                    self.meta_description = content
            return
        if lower == "script":
            self._skip_depth += 1
            script_type = attr_map.get("type", "").lower()
            if "application/ld+json" in script_type:
                self._in_json_ld = True
                self._json_ld_parts = []
            return
        if lower in self._SKIP_CONTAINERS:
            self._skip_depth += 1
            return
        if lower in self._HEADING_TAGS and self._skip_depth == 0:
            self._in_heading = True
            self._heading_parts = []
        elif lower == "p" and self._skip_depth == 0 and not self._in_paragraph and len(self.paragraphs) < 60:
            self._in_paragraph = True
            self._paragraph_parts = []
        elif lower == "br" and self._in_paragraph:
            self._paragraph_parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower == "script":
            if self._in_json_ld:
                block = "".join(self._json_ld_parts).strip()
                if block:
                    self.json_ld_blocks.append(block)
                self._in_json_ld = False
                self._json_ld_parts = []
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if lower in self._SKIP_CONTAINERS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if lower in self._HEADING_TAGS and self._in_heading:
            self._current_heading = " ".join("".join(self._heading_parts).split())
            self._in_heading = False
            self._heading_parts = []
        elif lower == "p" and self._in_paragraph:
            text = " ".join("".join(self._paragraph_parts).split())
            if text:
                self.paragraphs.append(text)
                self.paragraph_entries.append((self._current_heading, text))
            self._in_paragraph = False
            self._paragraph_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_json_ld:
            self._json_ld_parts.append(data)
        elif self._in_heading and self._skip_depth == 0:
            self._heading_parts.append(data)
        elif self._in_paragraph and self._skip_depth == 0:
            self._paragraph_parts.append(data)


def _ld_node_types(node: dict) -> set[str]:
    raw_type = node.get("@type")
    values = [raw_type] if isinstance(raw_type, str) else (raw_type if isinstance(raw_type, list) else [])
    normalized: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            continue
        token = value.rsplit("/", 1)[-1].rsplit(":", 1)[-1].strip().lower()
        if token:
            normalized.add(token)
    return normalized


def _extract_json_ld_article_description(blocks: list[str]) -> str:
    for block in blocks:
        try:
            payload = json.loads(block)
        except (ValueError, TypeError):
            continue
        queue: list[object] = [payload]
        while queue:
            item = queue.pop(0)
            if isinstance(item, list):
                queue.extend(item)
                continue
            if not isinstance(item, dict):
                continue
            if _ld_node_types(item) & _ARTICLE_LD_TYPES:
                raw_desc = item.get("description")
                if isinstance(raw_desc, str):
                    cleaned = _clean_article_summary(raw_desc)
                    if len(cleaned) >= 45 and not _is_boilerplate_summary(cleaned):
                        return cleaned
            graph = item.get("@graph")
            if isinstance(graph, list):
                queue.extend(graph)
    return ""


def _summary_tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{3,}", text.casefold()))


def _merge_summary_pool(segments: list[str], *, max_chars: int = ARTICLE_SUMMARY_POOL_MAX_CHARS) -> str:
    selected: list[str] = []
    for raw in segments:
        seg = raw.strip()
        if not seg:
            continue
        seg_fold = seg.casefold()
        replaced = False
        duplicate = False
        seg_words = _summary_tokens(seg)
        for idx, existing in enumerate(selected):
            existing_fold = existing.casefold()
            existing_core = existing_fold.rstrip(".… ")
            if existing.endswith(("...", "…")) and len(existing_core) >= 25 and seg_fold.startswith(existing_core):
                selected[idx] = seg
                replaced = True
                break
            if seg_fold in existing_fold:
                duplicate = True
                break
            if existing_fold in seg_fold:
                selected[idx] = seg
                replaced = True
                break
            existing_words = _summary_tokens(existing)
            if seg_words and existing_words:
                overlap = len(seg_words & existing_words) / min(len(seg_words), len(existing_words))
                if overlap >= 0.78:
                    if len(seg) > len(existing):
                        selected[idx] = seg
                        replaced = True
                    else:
                        duplicate = True
                    break
        if not replaced and not duplicate:
            selected.append(seg)

    if not selected:
        return ""
    pool = ""
    for seg in selected:
        if not pool:
            if len(seg) <= max_chars:
                pool = seg
            else:
                prefix = seg[: max_chars - 1]
                if not seg[max_chars - 1].isspace():
                    prefix = prefix.rpartition(" ")[0] or prefix
                pool = prefix.rstrip(" ,;:-–—") + "…"
            continue
        base = pool if pool[-1] in ".!?" or pool.endswith(('."', '.”', '!"', '!”', '?"', '?”', '.)')) else f"{pool}."
        candidate = f"{base} {seg}"
        if len(candidate) <= max_chars:
            pool = candidate
        else:
            break
    return pool


def _clean_github_issue_prose(raw_text: str) -> str:
    cleaned = _clean_article_summary(_preserve_markdown_placeholders(raw_text), max_len=ARTICLE_SUMMARY_POOL_MAX_CHARS)
    if not cleaned:
        return ""
    cleaned = _GITHUB_INLINE_LABEL_RE.sub("", cleaned).strip()
    if len(cleaned) < 45:
        return ""
    if _GITHUB_UI_CHROME_RE.search(cleaned):
        return ""
    if _GITHUB_METADATA_LINE_RE.match(cleaned):
        return ""
    if _is_boilerplate_summary(cleaned):
        return ""
    if len(re.findall(r"[A-Za-z]{2,}", cleaned)) < 6:
        return ""
    return cleaned


_GITHUB_EMBEDDED_BODY_HTML_RE = re.compile(r'"bodyHTML"\s*:\s*("(?:\\.|[^"\\]){40,40000}")')
_GITHUB_EMBEDDED_BODY_MD_RE = re.compile(r'"body"\s*:\s*("(?:\\.|[^"\\]){40,40000}")')
_GITHUB_CODE_FENCE_RE = re.compile(r"```.*?```", re.S)


def _is_skipped_github_heading(heading: str) -> bool:
    if not heading:
        return False
    if _GITHUB_EXPLANATORY_HEADING_RE.search(heading):
        return False
    return bool(_GITHUB_SKIP_HEADING_RE.search(heading))


def _preserve_markdown_placeholders(text: str) -> str:
    return _GITHUB_PLACEHOLDER_TAG_RE.sub(
        lambda m: m.group(0) if m.group(1).lower() in _GITHUB_HTML_TAG_NAMES else m.group(1),
        text,
    )


def _extract_github_markdown_prose(markdown_text: str) -> str:
    stripped = _GITHUB_CODE_FENCE_RE.sub("\n", markdown_text.replace("\r\n", "\n").replace("\r", "\n"))
    current_heading = ""
    prose_segments: list[str] = []
    for raw_block in re.split(r"\n\s*\n+", stripped):
        lines = [line.strip() for line in raw_block.split("\n") if line.strip()]
        if not lines:
            continue
        body_lines: list[str] = []
        for line in lines:
            heading_match = re.match(r"^#{1,6}\s+(.*)$", line)
            if heading_match:
                current_heading = heading_match.group(1).strip()
                continue
            bold_match = _GITHUB_BOLD_SUBHEADING_RE.match(line)
            if bold_match:
                subheading = bold_match.group(1).strip()
                remainder = bold_match.group(2).strip()
                if not remainder and not subheading.endswith((".", "!", "?")):
                    current_heading = subheading
                    continue
                if _GITHUB_EXPLANATORY_HEADING_RE.search(subheading) or _GITHUB_SKIP_HEADING_RE.search(subheading):
                    current_heading = subheading
                    if not remainder:
                        continue
                    line = remainder
            if _is_skipped_github_heading(current_heading):
                continue
            if re.match(r"^(?:[-*+]|\d+\.)\s+\[[ xX]\]", line):
                continue
            if _GITHUB_METADATA_LINE_RE.match(re.sub(r"^[-*+]\s+", "", line)):
                continue
            body_lines.append(re.sub(r"^[-*+]\s+", "", line))
        if not body_lines:
            continue
        cleaned_md = _preserve_markdown_placeholders(_clean_markdown(" ".join(body_lines)))
        cleaned = _clean_github_issue_prose(cleaned_md)
        if cleaned:
            prose_segments.append(cleaned)
            if len(prose_segments) >= ARTICLE_SUMMARY_MAX_PARAGRAPHS:
                break
    return _merge_summary_pool(prose_segments, max_chars=ARTICLE_SUMMARY_POOL_MAX_CHARS)


def _extract_github_issue_summary(parser: _ArticleMetaParser, html: str = "") -> str:
    prose_segments: list[str] = []
    active_heading = ""
    last_tag_heading = ""
    for heading, paragraph in parser.paragraph_entries:
        if heading != last_tag_heading:
            active_heading = heading
            last_tag_heading = heading
        stripped_para = paragraph.strip()
        if len(stripped_para) <= 60 and not stripped_para.endswith((".", "!", "?")):
            label = stripped_para.rstrip(":").strip()
            if _GITHUB_EXPLANATORY_HEADING_RE.fullmatch(label) or _GITHUB_SKIP_HEADING_RE.search(label):
                active_heading = label
                continue
        if _is_skipped_github_heading(active_heading):
            continue
        cleaned = _clean_github_issue_prose(paragraph)
        if not cleaned:
            continue
        prose_segments.append(cleaned)
        if len(prose_segments) >= ARTICLE_SUMMARY_MAX_PARAGRAPHS:
            break
    if prose_segments:
        return _merge_summary_pool(prose_segments, max_chars=ARTICLE_SUMMARY_POOL_MAX_CHARS)

    if html:
        for html_match in _GITHUB_EMBEDDED_BODY_HTML_RE.finditer(html):
            try:
                body_html = json.loads(html_match.group(1))
            except (ValueError, TypeError):
                continue
            if not isinstance(body_html, str) or "<" not in body_html:
                continue
            sub_parser = _ArticleMetaParser()
            sub_parser.feed(body_html)
            sub_parser.close()
            extracted = _extract_github_issue_summary(sub_parser)
            if extracted:
                return extracted
        for md_match in _GITHUB_EMBEDDED_BODY_MD_RE.finditer(html):
            try:
                body_md = json.loads(md_match.group(1))
            except (ValueError, TypeError):
                continue
            if not isinstance(body_md, str):
                continue
            extracted = _extract_github_markdown_prose(body_md)
            if extracted:
                return extracted

    for raw_meta in (parser.og_description, parser.meta_description):
        if not raw_meta:
            continue
        split_match = _GITHUB_OG_PROSE_SPLIT_RE.search(raw_meta)
        if split_match:
            tail = _GITHUB_TRAILING_SECTION_RE.sub("", raw_meta[split_match.end():]).strip()
            cleaned = _clean_github_issue_prose(tail)
            if cleaned:
                return cleaned
        cleaned_direct = _clean_github_issue_prose(raw_meta)
        if cleaned_direct:
            return cleaned_direct
    return ""


def fetch_article_summary(url: str, timeout: float = 4.0) -> str:
    """Fetch a clean multi-paragraph explanatory pool from an open article or GitHub issue HTML page."""
    if _is_article_summary_skipped_host(url):
        return ""
    cached = _cache_get(_article_summary_cache, url)
    if cached is not _CACHE_MISS:
        return cached
    response = None
    try:
        response = _session().get(
            url,
            timeout=timeout,
            headers={
                "User-Agent": GNEWS_BROWSER_HEADERS["User-Agent"],
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
            allow_redirects=True,
            stream=True,
        )
        if not (200 <= response.status_code < 300):
            _cache_set(_article_summary_cache, url, "")
            return ""
        if response.url and _is_article_summary_skipped_host(response.url):
            _cache_set(_article_summary_cache, url, "")
            return ""
        content_type = str(response.headers.get("Content-Type") or "")
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type and media_type not in {"text/html", "application/xhtml+xml"} and not media_type.startswith("text/"):
            _cache_set(_article_summary_cache, url, "")
            return ""
        if getattr(response, "raw", None) is not None or getattr(response, "_content_consumed", False):
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_content(chunk_size=16384):
                if not chunk:
                    continue
                remaining = ARTICLE_SUMMARY_MAX_BYTES - total
                if remaining <= 0:
                    break
                chunks.append(chunk[:remaining])
                total += min(len(chunk), remaining)
                if total >= ARTICLE_SUMMARY_MAX_BYTES:
                    break
            raw_bytes = b"".join(chunks)
        else:
            raw_bytes = (response.content or b"")[:ARTICLE_SUMMARY_MAX_BYTES]
        if not raw_bytes:
            _cache_set(_article_summary_cache, url, "")
            return ""
        encoding = response.encoding if "charset=" in content_type.lower() and response.encoding else "utf-8"
        html = raw_bytes.decode(encoding, errors="replace")
    except Exception:
        return ""
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass

    try:
        parser = _ArticleMetaParser()
        parser.feed(html)
        parser.close()
        final_url = response.url if response is not None and response.url else url
        if _is_github_issue_url(url) or _is_github_issue_url(final_url):
            summary = _extract_github_issue_summary(parser, html)
            _cache_set(_article_summary_cache, url, summary)
            return summary

        segments: list[str] = []
        meta_lead = ""
        for raw_meta in (parser.og_description, parser.meta_description):
            cleaned = _clean_article_summary(raw_meta)
            if len(cleaned) >= 45 and not _is_boilerplate_summary(cleaned):
                meta_lead = cleaned
                break
        if not meta_lead:
            meta_lead = _extract_json_ld_article_description(parser.json_ld_blocks)
        if meta_lead:
            segments.append(meta_lead)

        para_count = 0
        for paragraph in parser.paragraphs:
            cleaned = _clean_article_summary(paragraph)
            if len(cleaned) >= 50 and not _is_boilerplate_summary(cleaned):
                segments.append(cleaned)
                para_count += 1
                if para_count >= ARTICLE_SUMMARY_MAX_PARAGRAPHS:
                    break
        summary = _merge_summary_pool(segments, max_chars=ARTICLE_SUMMARY_POOL_MAX_CHARS)
        _cache_set(_article_summary_cache, url, summary)
        return summary
    except Exception:
        return ""


_SEC_ITEM_HEAD_RE = re.compile(
    r"(?i:ITEM)\s+(\d+\.\d+)\.?\s+(?:[A-Z][A-Z &'’,\-]{2,70})?\.?\s*",
)
_SEC_NEXT_ITEM_RE = re.compile(r"\bITEM\s+\d+\.\d+\b|\bSIGNATURES\b", re.I)
_SEC_DEFINED_TERM_RE = re.compile(r"\s*\((?:the|such)\s+[“\"'][^)”\"]{1,60}[”\"']\)")
_SEC_DOLLAR_RE = re.compile(r"\$(\d{1,3}(?:,\d{3})+)")
_SEC_BOILERPLATE_RE = re.compile(
    r"\b(?:qualified in (?:their|its) entirety|incorporated herein by reference|"
    r"forward-looking statements|securities and exchange commission|"
    r"check the appropriate box|table of contents|exact name of registrant)\b",
    re.I,
)
_SEC_ABBREVIATIONS = frozenset({
    "inc.", "corp.", "ltd.", "co.", "mr.", "mrs.", "ms.", "dr.", "u.s.", "u.k.", "no.",
})


def _sec_primary_document_url(page_url: str, html: str) -> str:
    """Follow an EDGAR index to the 8-K narrative, not an exhibit."""
    found: list[str] = []
    for match in re.finditer(r'href="([^"]+)"', html or "", re.I):
        href = unescape(match.group(1)).strip()
        if "ix?doc=" in href.lower():
            href = href.split("ix?doc=", 1)[-1]
        if href.startswith("http://") or href.startswith("https://"):
            full = href
        elif href.startswith("/"):
            full = f"https://www.sec.gov{href}"
        else:
            full = urljoin(page_url, href)
        lower = full.lower().split("#", 1)[0]
        if not lower.endswith((".htm", ".html")):
            continue
        if any(token in lower for token in ("-index", "_htm.xml", "_ex", "-ex", "ex99", "ex4")):
            continue
        if "8k" not in lower and "8-k" not in lower:
            continue
        found.append(full.split("#", 1)[0])
    return found[0] if found else ""


def _readable_sec_money(text: str) -> str:
    def money(match: re.Match[str]) -> str:
        value = int(match.group(1).replace(",", ""))
        for scale, name in ((1_000_000_000_000, "trillion"), (1_000_000_000, "billion"), (1_000_000, "million")):
            if value >= scale and value % scale == 0:
                return f"${value // scale} {name}"
        return match.group(0)

    return _SEC_DOLLAR_RE.sub(money, text)


def _sec_sentences(text: str) -> list[str]:
    sentences: list[str] = []
    start = 0
    cleaned = " ".join((text or "").split())
    for match in re.finditer(r'[.!?]["”’\')]*(?=\s|$)', cleaned):
        end = match.end()
        piece = cleaned[start:end].strip()
        token = piece.rsplit(None, 1)[-1].casefold() if piece else ""
        if token in _SEC_ABBREVIATIONS or re.fullmatch(r"[a-z]\.", token):
            continue
        if piece:
            sentences.append(piece)
        start = end
        while start < len(cleaned) and cleaned[start].isspace():
            start += 1
    tail = cleaned[start:].strip()
    if tail:
        sentences.append(tail)
    return sentences


def sec_filing_narrative(plain: str) -> str:
    """First concrete sentences from an 8-K item, without the filing cover page."""
    best = ""
    for match in _SEC_ITEM_HEAD_RE.finditer(plain or ""):
        rest = (plain or "")[match.end():match.end() + 2500]
        stop = _SEC_NEXT_ITEM_RE.search(rest)
        if stop:
            rest = rest[:stop.start()]
        rest = " ".join(rest.split())
        if len(rest) < 80 or not re.search(r"\b(?:on|the|a|an)\b", rest, re.I):
            continue
        if not re.search(
            r"\b(?:announc\w*|complet\w*|enter\w*|acquir\w*|appoint\w*|resign\w*|report\w*|"
            r"issu\w*|offer\w*|agree\w*|sign\w*|sold|bought|named|elected|depart\w*)\b",
            rest,
            re.I,
        ):
            continue
        if len(rest) > len(best):
            best = rest
    kept: list[str] = []
    for sentence in _sec_sentences(_readable_sec_money(_SEC_DEFINED_TERM_RE.sub("", best))):
        if len(sentence) < 40 or _SEC_BOILERPLATE_RE.search(sentence):
            continue
        kept.append(sentence)
        if len(kept) == 2:
            break
    from filters import plain_event_text

    plain = plain_event_text("", " ".join(kept))
    return plain or "\n".join(kept)


def fetch_sec_filing_brief(url: str, timeout: float = 8.0, user_agent: str = "") -> str:
    """Read the 8-K item text so a phone alert can say what the filing actually did."""
    if not user_agent or not isinstance(url, str) or not _http_url(url):
        return ""
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    if host not in {"sec.gov", "www.sec.gov"}:
        return ""
    cached = _cache_get(_sec_brief_cache, url)
    if cached is not _CACHE_MISS:
        return cached if isinstance(cached, str) else ""
    try:
        page = _get(url, timeout, headers={"User-Agent": user_agent}, sec=True)
        html = (page.text or "")[:500_000]
        plain = _plain(html)
        if not re.search(r"ITEM\s+\d+\.\d+[\s\S]{0,120}\bOn\s+[A-Z]", plain, re.I):
            document_url = _sec_primary_document_url(url, html)
            doc_host = (urlsplit(document_url).hostname or "").lower().rstrip(".") if document_url else ""
            if document_url and document_url != url and doc_host in {"sec.gov", "www.sec.gov"}:
                document = _get(document_url, timeout, headers={"User-Agent": user_agent}, sec=True)
                plain = _plain((document.text or "")[:500_000])
        brief = sec_filing_narrative(plain)
    except Exception:
        brief = ""
    _cache_set(_sec_brief_cache, url, brief)
    return brief


_article_context_cache: OrderedDict[str, str] = OrderedDict()
_ARTICLE_SKIP_HOSTS = frozenset({
    "news.google.com", "x.com", "twitter.com", "mobile.twitter.com", "truthsocial.com",
    "youtube.com", "youtu.be", "reddit.com", "old.reddit.com", "sec.gov", "www.sec.gov",
    "example.com", "www.example.com", "example.org", "example.net", "localhost", "127.0.0.1",
})
_META_DESC_DQ_RE = re.compile(
    r'<meta\b[^>]*(?:name|property)=["\'](?:og:description|twitter:description|description)["\'][^>]*content="([^"]{35,600})"|'
    r'<meta\b[^>]*content="([^"]{35,600})"[^>]*(?:name|property)=["\'](?:og:description|twitter:description|description)["\']',
    re.I,
)
_META_DESC_SQ_RE = re.compile(
    r"<meta\b[^>]*(?:name|property)=[\"'](?:og:description|twitter:description|description)[\"'][^>]*content='([^']{35,600})'|"
    r"<meta\b[^>]*content='([^']{35,600})'[^>]*(?:name|property)=[\"'](?:og:description|twitter:description|description)[\"']",
    re.I,
)
_NON_BODY_BLOCKS_RE = re.compile(
    r"<(script|style|noscript|nav|header|footer|aside|template)\b[^>]*>.*?</\1>",
    re.I | re.S,
)
_P_TAG_RE = re.compile(r"<p\b[^>]*>(.*?)</p>", re.I | re.S)
_BOILERPLATE_PARA_RE = re.compile(
    r"\b(?:subscribe|sign up|log in|create a free account|cookies?|javascript|all rights reserved|"
    r"already a subscriber|read more|newsletter|terms of service|privacy policy|advertisement|"
    r"continue reading|enable javascript|access to this page has been denied)\b",
    re.I,
)
# "Zak Killian is a freelance contributor to ...", "Jane has written for ...": who wrote it, not what happened.
AUTHOR_BIO_RE = re.compile(
    r"\bis (?:a|an|the)\s+(?:[\w'’&-]+\s+){0,6}?(?:(?:contributor|writer|reporter|journalist|correspondent|columnist)|"
    # A bare "editor" is usually software ("Cursor is an AI code editor for ..."), so it needs a newsroom rank.
    r"(?:senior|managing|associate|deputy|contributing|assistant|executive|news|features|staff)\s+(?:[\w'’&-]+\s+){0,2}?editor)\b"
    r"(?=\s+(?:to|for|at|with|based|who|covering|and)\b|[.,])|"
    r"\bhas (?:also )?(?:written|reported|worked as a (?:writer|reporter|journalist)) for\b(?! the (?:court|first|record)\b)|"
    r"\b(?:he|she)(?:['’]s| is| has)? (?:also )?(?:covers|covering|written about|been writing|been covering)\b|"
    r"\bfollow (?:him|her|them) on (?:x|twitter|linkedin|bluesky)\b",
    re.I,
)


def _is_public_article_url(url: str) -> bool:
    """Validate that url is HTTP(S), not on a skipped host, and resolves only to global public IPs."""
    if not isinstance(url, str) or not _http_url(url):
        return False
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if (
        not host
        or host in _ARTICLE_SKIP_HOSTS
        or host.endswith((".localhost", ".local", ".internal", ".invalid", ".test"))
    ):
        return False
    import ipaddress
    import socket
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_global and not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for _fam, _type, _proto, _canon, sockaddr in infos:
        try:
            ip = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            return False
        if not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            return False
    return True


def fetch_article_context(url: str, timeout: float = 4.0, limit: int = 900) -> str:
    """Fetch a compact lead excerpt (meta description + opening paragraphs) for thin-summary articles."""
    if not isinstance(url, str) or not _http_url(url):
        return ""
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    if (
        not host
        or host in _ARTICLE_SKIP_HOSTS
        or host.endswith((".localhost", ".local", ".internal", ".invalid", ".test"))
    ):
        return ""
    key = url if limit == 900 else f"{url}#{limit}"
    cached = _cache_get(_article_context_cache, key)
    if cached is not _CACHE_MISS:
        return cached if isinstance(cached, str) else ""
    excerpt = ""
    try:
        from urllib.parse import urljoin
        current = url
        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; PhoneAlertBot/1.0; +https://github.com/keshavop1441-sudo/phone-alert-bot)",
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
        }
        html = ""
        for _hop in range(4):
            if not _is_public_article_url(current):
                break
            resp = _session().get(current, timeout=timeout, headers=headers, allow_redirects=False, stream=True)
            try:
                if resp.is_redirect and resp.headers.get("Location"):
                    current = urljoin(current, resp.headers["Location"])
                    continue
                if resp.status_code != 200:
                    break
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if ctype and "html" not in ctype and "xml" not in ctype:
                    break
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_content(chunk_size=16_384):
                    if not chunk:
                        continue
                    chunks.append(chunk)
                    total += len(chunk)
                    if total >= 220_000:
                        break
                html = b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")[:220_000]
                break
            finally:
                resp.close()
        if html:
            parts: list[str] = []
            head_slice = html[:40_000]
            meta_match = _META_DESC_DQ_RE.search(head_slice) or _META_DESC_SQ_RE.search(head_slice)
            if meta_match:
                desc = _plain(meta_match.group(1) or meta_match.group(2) or "")
                if len(desc) >= 40 and not _BOILERPLATE_PARA_RE.search(desc):
                    parts.append(desc)
            cleaned_html = _NON_BODY_BLOCKS_RE.sub(" ", html)
            for p_match in _P_TAG_RE.finditer(cleaned_html):
                para = _plain(p_match.group(1))
                if len(para) < 50 or len(para) > 650:
                    continue
                if _BOILERPLATE_PARA_RE.search(para) or AUTHOR_BIO_RE.search(para):
                    continue
                if any(para[:60].lower() in existing.lower() or existing[:60].lower() in para.lower() for existing in parts):
                    continue
                parts.append(para)
                if (limit <= 900 and len(parts) >= 3) or sum(len(p) for p in parts) >= limit - 150:
                    break
            excerpt = " ".join(parts)[:limit].strip()
    except Exception:
        excerpt = ""
    _cache_set(_article_context_cache, key, excerpt)
    return excerpt


ENTITY_GLOSS_MAX_CHARS = 90
ENTITY_GLOSS_MAX_WORDS = 14
_ENTITY_GLOSS_DOMAIN_RE = re.compile(
    r"\b(?:"
    r"artificial\s+intelligence|(?-i:AI)|machine\s+learning|deep\s+learning|"
    r"neural\s+network|language\s+model|llm|generative\s+ai|ai\s+safety|"
    r"tech(?:nology)?|software|hardware|computing|computer|supercomputer|cloud|"
    r"semiconductor|microchip|microprocessor|processor|chip(?:maker|set)?s?|silicon|"
    r"gpu|cpu|tpu|npu|motherboard|server|electronics|foundry|wafer|"
    r"memory|dram|nand|flash\s+memory|storage|networking|telecom(?:munications)?|"
    r"photonics|optical|robotics?|humanoid|autonomous|drone|"
    r"quantum|qubit|error[- ]correction|"
    r"cybersecurity|encryption|cryptograph\w*|database|analytics|saas|developer|"
    r"open[- ]source|operating\s+system|data\s+cent(?:er|re)|internet|digital|"
    r"biotech(?:nology)?|bioinformatics|biomedical|pharmaceutical|genomics|"
    r"drug\s+discovery|therapeutics|medical\s+device|life\s+sciences?|"
    r"safety\s+evaluation|model\s+evaluation|"
    r"research\s+(?:lab|laboratory|institute|organization|organisation|company|firm|non[- ]?profit)|"
    r"aerospace|spaceflight|satellite|rocket|nuclear|fusion|battery|energy\s+storage|power\s+grid|"
    r"startup|start[- ]up|"
    r"fintech|venture\s+capital|hedge\s+fund|asset\s+management|private\s+equity|"
    r"investment\s+(?:firm|company|management|fund|bank)|financial\s+(?:services|technology|data)|"
    r"trading\s+(?:firm|platform)|payments?\s+(?:company|platform|processor)|cryptocurrency|blockchain|e[- ]commerce"
    r")\b",
    re.I,
)
_ENTITY_GLOSS_DISAMBIG_RE = re.compile(r"\b(?:may\s+refer\s+to|disambiguation)\b", re.I)
_ENTITY_GLOSS_WIKI_META_RE = re.compile(r"^(?:wikimedia|wikipedia|list\s+of|redirects?\b)", re.I)
_ENTITY_HINT_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "into", "over", "about",
    "its", "their", "our", "his", "her", "new", "more", "than", "has", "have",
    "was", "were", "are", "not", "but", "all", "can", "will", "says", "said",
    "reports", "reported", "announces", "announced", "launches", "launched",
    "acquires", "acquired", "buys", "bought", "raises", "raised", "valued",
    "deal", "funding", "news", "major", "product", "release", "regulatory",
    "controversy", "company", "startup", "firm", "group", "corp", "inc", "ltd",
    "llc", "organization", "organisation", "million", "billion", "trillion",
    # Tracked parent/investor entity names passed via alert.entity imply broad tech/AI/chip context
    # (already gated by _ENTITY_GLOSS_DOMAIN_RE) rather than requiring the investor's own name on the target's wiki page.
    "nvidia", "amazon", "aws", "alphabet", "google", "deepmind", "microsoft", "meta",
    "openai", "anthropic", "thinking", "machines", "lab", "xai", "amd", "intel",
    "micron", "hynix", "samsung", "sandisk", "western", "digital", "tsmc", "broadcom",
    "deepseek", "alibaba", "moonshot", "zhipu", "bytedance", "donald", "trump",
    "policy", "michael", "burry", "jim", "cramer", "fed", "rate", "inflation",
})
_ENTITY_HINT_SYNONYM_GROUPS = (
    frozenset({"ai", "artificial", "intelligence", "ml", "model", "models", "llm", "safety", "alignment", "evaluation", "evals"}),
    frozenset({"chip", "chips", "chipmaker", "semiconductor", "semiconductors", "silicon", "gpu", "gpus", "cpu", "tpu", "hardware", "server", "servers", "motherboard", "foundry", "wafer", "memory", "dram", "nand"}),
    frozenset({"quantum", "qubit", "qubits", "superconducting", "photonic"}),
    frozenset({"biotech", "biotechnology", "biomedical", "bio", "pharma", "pharmaceutical", "medical", "genomics", "drug", "therapeutics", "healthcare", "clinical"}),
    frozenset({"software", "cloud", "saas", "computing", "computer", "developer", "platform", "app", "apps", "productivity", "database", "cybersecurity", "security", "network", "networking"}),
    frozenset({"robot", "robots", "robotics", "humanoid", "autonomous", "drone", "drones"}),
    frozenset({"finance", "financial", "fintech", "bank", "banking", "investment", "hedge", "trading", "payments", "venture", "capital", "crypto", "blockchain"}),
    frozenset({"energy", "nuclear", "fusion", "battery", "grid", "power", "solar", "aerospace", "space", "satellite", "rocket"}),
)
_ENTITY_GLOSS_LOWER_OPENERS = frozenset({
    "aerospace", "analytics", "artificial", "asset", "autonomous", "battery", "bioinformatics",
    "biomedical", "biotech", "biotechnology", "blockchain", "chip", "chipmaker", "cloud", "company",
    "computer", "computing", "cryptocurrency", "cybersecurity", "data", "database", "deep", "developer",
    "digital", "drug", "e-commerce", "electronic", "electronics", "energy", "enterprise", "financial",
    "fintech", "foundry", "framework", "gaming", "genomics", "global", "hardware", "hedge", "humanoid",
    "independent", "institute", "internet", "investment", "lab", "laboratory", "language", "machine",
    "media", "medical", "memory", "microchip", "mobile", "model", "multinational", "network",
    "networking", "neural", "non-profit", "nonprofit", "nuclear", "online", "open-source", "operating",
    "optical", "organisation", "organization", "payments", "pharmaceutical", "photonics", "platform",
    "private", "productivity", "public", "quantum", "research", "robot", "robotics", "satellite",
    "semiconductor", "server", "silicon", "software", "spaceflight", "start-up", "startup", "storage",
    "supercomputer", "system", "tech", "technology", "telecom", "telecommunications", "therapeutics",
    "tool", "trading", "venture", "video", "web",
})
_ENTITY_GLOSS_VOWEL_ACRONYMS = frozenset({
    "AI", "AMD", "ARM", "AWS", "EDA", "ETF", "FTC", "IBM", "IPO", "IT", "LLM", "ML", "NGO", "NLP", "NPU", "SEC", "SQL", "X",
})
_ENTITY_GLOSS_CONSONANT_VOWEL_PREFIXES = ("uk", "us", "u.s.", "u.k.", "eu", "european", "uni", "use", "user", "one", "once")
_ENTITY_GLOSS_GENERIC_DESC_RE = re.compile(
    r"^(?:an?|the)\s+"
    r"(?:(?:american|british|uk|u\.k\.|us|u\.s\.|chinese|taiwanese|israeli|german|french|japanese|"
    r"korean|south\s+korean|canadian|indian|dutch|swiss|swedish|european|private|public|multinational|global)\s+)?"
    r"(?:technology|tech|software|internet|computer|biotech|research|financial|investment)?\s*"
    r"(?:company|corporation|firm|startup|start-up|organization|organisation|manufacturer|developer|group)$",
    re.I,
)
_ENTITY_GLOSS_TRAILING_META_RE = re.compile(
    r"(?:,\s*(?:founded|established|headquartered|based|located|owned|backed|listed|traded|"
    r"also\s+known\s+as|formerly\s+known\s+as|commonly\s+known\s+as)\b.*|"
    r"\s+(?:headquartered|based|located|founded|established)\s+in\b.*|"
    r";.*)$",
    re.I,
)
_ENTITY_GLOSS_DANGLING_WORDS = frozenset({
    "a", "an", "and", "as", "at", "by", "for", "from", "in", "including",
    "into", "of", "on", "or", "such", "that", "the", "to", "which", "with",
})
_ENTITY_GLOSS_ABBREV_END_RE = re.compile(
    r"(?:\b(?:inc|corp|co|ltd|llc|plc|u\.s|u\.k|dr|mr|mrs|ms|st|no|vs)|(?<![a-z])[A-Z])\.$",
    re.I,
)


def _matches_domain_hint(combined_text: str, domain_hint: str) -> bool:
    if not domain_hint:
        return True
    hint_tokens = [
        tok for tok in re.findall(r"[a-z0-9]+", domain_hint.casefold())
        if (len(tok) >= 3 or tok in {"ai", "ml"}) and tok not in _ENTITY_HINT_STOPWORDS
    ]
    if not hint_tokens:
        return True
    text_tokens = set(re.findall(r"[a-z0-9]+", combined_text.casefold()))
    if not text_tokens:
        return False
    for tok in hint_tokens:
        if tok in text_tokens:
            return True
        if len(tok) >= 5 and any(word.startswith(tok[:5]) for word in text_tokens):
            return True
        for group in _ENTITY_HINT_SYNONYM_GROUPS:
            if tok in group and (group & text_tokens):
                return True
    return False


def _first_wiki_sentence(text: str) -> str:
    cleaned = " ".join(text.split())
    if not cleaned:
        return ""
    for match in re.finditer(r"[.!?](?:\s+|$)", cleaned):
        candidate = cleaned[: match.start() + 1].strip()
        if _ENTITY_GLOSS_ABBREV_END_RE.search(candidate):
            continue
        return candidate
    return cleaned


def _prepend_indefinite_article(phrase: str) -> str:
    text = phrase.strip()
    if not text:
        return ""
    lower_lead = re.match(r"^(a|an|the)\s+(.*)$", text, re.I)
    if lower_lead:
        return f"{lower_lead.group(1).lower()} {lower_lead.group(2).strip()}"
    first_word, sep, rest = text.partition(" ")
    if first_word.lower() in _ENTITY_GLOSS_LOWER_OPENERS and not first_word.isupper():
        first_word = first_word.lower()
        text = f"{first_word}{sep}{rest}"
    bare_first = first_word.strip("()\"'“”‘’")
    bare_upper = bare_first.upper()
    bare_lower = bare_first.lower()
    if bare_upper in _ENTITY_GLOSS_VOWEL_ACRONYMS:
        article = "an"
    elif bare_lower.startswith(_ENTITY_GLOSS_CONSONANT_VOWEL_PREFIXES) and not bare_lower.startswith("unint"):
        article = "a"
    elif bare_lower[:1] in {"a", "e", "i", "o", "u"}:
        article = "an"
    else:
        article = "a"
    return f"{article} {text}"


def _trim_entity_gloss(phrase: str) -> str:
    text = " ".join(phrase.split()).strip(" ,.;:-–—")
    if not text:
        return ""
    if len(text) > ENTITY_GLOSS_MAX_CHARS or len(text.split()) > ENTITY_GLOSS_MAX_WORDS:
        for splitter in (", which ", " that ", ", including ", ", and "):
            if splitter in text:
                head = text.split(splitter, 1)[0].strip(" ,.;:-–—")
                if len(head.split()) >= 4 and len(head) <= ENTITY_GLOSS_MAX_CHARS:
                    text = head
                    break
    words = text.split()
    if len(words) > ENTITY_GLOSS_MAX_WORDS:
        words = words[:ENTITY_GLOSS_MAX_WORDS]
        text = " ".join(words)
    while len(text) > ENTITY_GLOSS_MAX_CHARS and " " in text:
        text = text.rsplit(" ", 1)[0]
    words = text.split()
    while words and words[-1].rstrip(",.;:-–—").casefold() in _ENTITY_GLOSS_DANGLING_WORDS:
        words.pop()
    return " ".join(words).strip(" ,.;:-–—")


def _extract_entity_gloss_phrase(description: str, extract: str) -> str:
    desc_gloss = ""
    clean_desc = " ".join(description.split()).strip(" .!?;:")
    if clean_desc and not _ENTITY_GLOSS_WIKI_META_RE.match(clean_desc):
        clean_desc = _ENTITY_GLOSS_TRAILING_META_RE.sub("", clean_desc).strip(" ,.;:-–—")
        if clean_desc:
            desc_gloss = _trim_entity_gloss(_prepend_indefinite_article(clean_desc))

    extract_gloss = ""
    first_sent = _first_wiki_sentence(extract)
    if first_sent:
        no_parens = re.sub(r"\s*\([^)]{0,140}\)", "", first_sent)
        copula = re.search(r"\b(?:is|was)\s+((?:an?|the)\s+.+)", no_parens, re.I)
        if copula:
            pred = copula.group(1).strip().rstrip(".!?;:")
            pred = _ENTITY_GLOSS_TRAILING_META_RE.sub("", pred).strip(" ,.;:-–—")
            if pred:
                extract_gloss = _trim_entity_gloss(_prepend_indefinite_article(pred))

    def _usable(candidate: str) -> bool:
        if not candidate or len(candidate) > ENTITY_GLOSS_MAX_CHARS:
            return False
        words = candidate.split()
        if len(words) < 3 or len(words) > ENTITY_GLOSS_MAX_WORDS:
            return False
        return bool(_ENTITY_GLOSS_DOMAIN_RE.search(candidate))

    desc_ok = _usable(desc_gloss)
    extract_ok = _usable(extract_gloss)
    if desc_ok and not _ENTITY_GLOSS_GENERIC_DESC_RE.fullmatch(desc_gloss) and len(desc_gloss.split()) >= 4:
        return desc_gloss
    if extract_ok:
        return extract_gloss
    if desc_ok:
        return desc_gloss
    return ""


_WIKIDATA_API_URL = "https://www.wikidata.org/w/api.php"
_WIKIDATA_HOMONYM_REJECT_RE = re.compile(
    r"^(?:(?:an?|the)\s+)?(?:[a-z][a-z.'’-]*\s+){0,3}"
    r"(?:human|person|actor|actress|singer|musician|politician|footballer|athlete|"
    r"writer|author|novelist|poet|painter|artist|journalist|professor|economist|"
    r"lawyer|composer|director|entrepreneur|businessman|businesswoman|executive|founder|"
    r"scientist|researcher|engineer|inventor|mathematician|physicist|biologist|"
    r"street|road|avenue|lane|river|lake|mountain|village|town|city|suburb|district|"
    r"county|municipality|neighbou?rhood|park|station|building|bridge|island|country|"
    r"film|movie|album|song|band|book|novel|television|tv\s+series|video\s+game|"
    r"podcast|journal|magazine|newspaper|species|genus|plant|animal|planet|star|asteroid)\b",
    re.I,
)
_WIKIDATA_LABEL_CORP_SUFFIXES = frozenset({
    "inc", "corp", "corporation", "ltd", "limited", "llc", "plc", "co", "company",
    "tech", "technology", "technologies", "labs", "lab", "ai", "bio", "biomed",
    "systems", "software", "solutions", "group", "holdings", "international", "global",
})


def _wikidata_label_matches(target_name: str, item: dict) -> bool:
    target_words = re.findall(r"[a-z0-9]+", target_name.casefold())
    if not target_words:
        return False
    target_joined = "".join(target_words)
    candidates: list[str] = []
    for raw in (item.get("label"), (item.get("match") or {}).get("text") if isinstance(item.get("match"), dict) else ""):
        if isinstance(raw, str) and raw.strip():
            candidates.append(raw)
    aliases = item.get("aliases")
    if isinstance(aliases, list):
        candidates.extend(a for a in aliases if isinstance(a, str) and a.strip())
    for cand in candidates:
        cand_words = re.findall(r"[a-z0-9]+", cand.casefold())
        cand_joined = "".join(cand_words)
        if not cand_joined:
            continue
        if cand_joined == target_joined:
            return True
        if (
            len(cand_words) > len(target_words)
            and cand_words[: len(target_words)] == target_words
            and all(word in _WIKIDATA_LABEL_CORP_SUFFIXES for word in cand_words[len(target_words) :])
        ):
            return True
        if (
            len(target_joined) >= 6
            and len(cand_words) == len(target_words)
            and cand_joined.startswith(target_joined)
        ):
            return True
    return False


def _format_wikidata_gloss(description: str) -> str:
    clean_desc = " ".join(description.split()).strip(" .!?;:")
    if not clean_desc or _ENTITY_GLOSS_WIKI_META_RE.match(clean_desc):
        return ""
    if _ENTITY_GLOSS_DISAMBIG_RE.search(clean_desc) or _WIKIDATA_HOMONYM_REJECT_RE.match(clean_desc):
        return ""
    gloss = _prepend_indefinite_article(clean_desc)
    if len(gloss) > ENTITY_GLOSS_MAX_CHARS or len(gloss.split()) > ENTITY_GLOSS_MAX_WORDS:
        trimmed_desc = _ENTITY_GLOSS_TRAILING_META_RE.sub("", clean_desc).strip(" ,.;:-–—")
        gloss = _trim_entity_gloss(_prepend_indefinite_article(trimmed_desc or clean_desc))
    words = gloss.split()
    if len(words) < 3 or len(words) > ENTITY_GLOSS_MAX_WORDS or len(gloss) > ENTITY_GLOSS_MAX_CHARS:
        return ""
    if not _ENTITY_GLOSS_DOMAIN_RE.search(gloss):
        return ""
    return gloss


def _fetch_wikidata_entity_gloss(cleaned_name: str, cleaned_hint: str, timeout: float) -> tuple[bool, str]:
    response = None
    try:
        response = _session().get(
            _WIKIDATA_API_URL,
            params={
                "action": "wbsearchentities",
                "search": cleaned_name,
                "language": "en",
                "format": "json",
                "limit": "5",
            },
            timeout=timeout,
            headers={
                "User-Agent": "PhoneAlertBot/1.0",
                "Accept": "application/json",
            },
            allow_redirects=True,
        )
        if 400 <= response.status_code < 500 and response.status_code != 429:
            return True, ""
        if not (200 <= response.status_code < 300):
            return False, ""
        payload = response.json()
    except Exception:
        return False, ""
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass

    results = payload.get("search") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        return True, ""
    for item in results:
        if not isinstance(item, dict):
            continue
        if not _wikidata_label_matches(cleaned_name, item):
            continue
        raw_desc = str(item.get("description") or "").strip()
        if not raw_desc:
            continue
        if not _ENTITY_GLOSS_DOMAIN_RE.search(raw_desc):
            continue
        if not _matches_domain_hint(raw_desc, cleaned_hint):
            continue
        gloss = _format_wikidata_gloss(raw_desc)
        if gloss:
            return True, gloss
    return True, ""


def fetch_entity_gloss(name: str, domain_hint: str = "", timeout: float = 3.0) -> str:
    """Look up a short plain-English appositive for an unfamiliar startup/org via Wikipedia REST + Wikidata fallback."""
    if not isinstance(name, str):
        return ""
    cleaned_name = " ".join(name.strip().split())
    cleaned_name = re.sub(r"['’]s$", "", cleaned_name).strip(" ,.;:()[]{}\"'“”‘’")
    if len(cleaned_name) < 2 or len(cleaned_name) > 80 or not re.search(r"[A-Za-z]", cleaned_name):
        return ""
    cleaned_hint = " ".join(domain_hint.strip().split()) if isinstance(domain_hint, str) else ""
    cache_key = f"{cleaned_name.casefold()}|{cleaned_hint.casefold()}"
    cached = _cache_get(_entity_gloss_cache, cache_key)
    if cached is not _CACHE_MISS:
        return cached

    deadline = time.monotonic() + timeout
    url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{quote(cleaned_name, safe='')}"
    response = None
    wiki_payload: dict | None = None
    try:
        response = _session().get(
            url,
            timeout=timeout,
            headers={
                "User-Agent": "PhoneAlertBot/1.0",
                "Accept": "application/json",
            },
            allow_redirects=True,
        )
        if 200 <= response.status_code < 300:
            parsed = response.json()
            if isinstance(parsed, dict):
                wiki_payload = parsed
        elif response.status_code != 404 and not (400 <= response.status_code < 500 and response.status_code != 429):
            return ""
    except Exception:
        return ""
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass

    if wiki_payload is not None:
        page_type = str(wiki_payload.get("type") or "").strip().casefold()
        if not (page_type == "disambiguation" or (page_type and page_type not in {"standard", "mainpage"})):
            description = " ".join(str(wiki_payload.get("description") or "").split())
            extract = " ".join(str(wiki_payload.get("extract") or "").split())
            combined = f"{description} {extract}".strip()
            if (
                combined
                and not _ENTITY_GLOSS_DISAMBIG_RE.search(combined)
                and _ENTITY_GLOSS_DOMAIN_RE.search(combined)
                and _matches_domain_hint(combined, cleaned_hint)
            ):
                gloss = _extract_entity_gloss_phrase(description, extract)
                if gloss:
                    _cache_set(_entity_gloss_cache, cache_key, gloss)
                    return gloss

    remaining_timeout = min(timeout, max(0.5, deadline - time.monotonic()))
    wd_ok, wd_gloss = _fetch_wikidata_entity_gloss(cleaned_name, cleaned_hint, remaining_timeout)
    if wd_ok:
        _cache_set(_entity_gloss_cache, cache_key, wd_gloss)
    return wd_gloss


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


# Google News reads about 32 words of a search and silently drops the rest. A long search used to lose its
# trailing "when:1d" that way and come back with week-old stories, so the names are split over several searches.
GNEWS_MAX_WORDS = 31
GNEWS_MAX_TRIGGER_WORDS = 14


def _gnews_words(text: str) -> int:
    return len(re.sub(r'["()]', "", text).split())


def _gnews_searches(query: str, trigger_terms: str = "", site: str = "") -> list[str]:
    """Searches that each fit Google's word limit, with the time limit first so it is never the part cut off.

    Trigger terms narrow a search only when they fit; a longer list would be cut at a random word.
    """
    head = "when:1d" + (f" site:{site}" if site else "")
    tail = f" ({trigger_terms})" if trigger_terms and _gnews_words(trigger_terms) <= GNEWS_MAX_TRIGGER_WORDS else ""
    room = GNEWS_MAX_WORDS - _gnews_words(head) - _gnews_words(tail)
    groups: list[list[str]] = [[]]
    for term in dict.fromkeys(query.split(" OR ")):
        if groups[-1] and _gnews_words(" OR ".join([*groups[-1], term])) > room:
            groups.append([])
        groups[-1].append(term)
    return [f"{head} ({' OR '.join(group)}){tail}" for group in groups if group]


def fetch_google_news(
    _now: datetime,
    *,
    group: str,
    query: str,
    timeout: float,
    trigger_terms: str = NEWS_TRIGGER_TERMS,
    site: str = "",
) -> list[Candidate]:
    items: dict[str, Candidate] = {}
    answered = False
    failure: Exception | None = None
    for search in _gnews_searches(query, trigger_terms, site):
        try:
            response = _gnews_get(timeout, {"q": search, "hl": "en-US", "gl": "US", "ceid": "US:en"})
            for item in _rss_candidates(response, f"Google News: {group}"):
                items.setdefault(item.url, item)
            answered = True
        except (requests.RequestException, ValueError) as error:
            failure = error  # the other searches of the group still count
    if not answered and failure is not None:
        raise failure
    return list(items.values())


def fetch_google_news_social(
    _now: datetime,
    *,
    group: str,
    entity: str,
    platform: str,
    accounts: tuple[str, ...],
    timeout: float,
) -> list[Candidate]:
    if platform not in {"truth", "x"}:
        raise ValueError("Invalid social platform")
    if not accounts:
        return []
    if platform == "truth":
        clauses = [f"site:truthsocial.com/@{handle}/posts" for handle in accounts]
        source_name = f"Truth Social @{accounts[0]}"
    else:
        clauses = [f"site:x.com/{handle}/status" for handle in accounts]
        source_name = f"X: {group}"
    site_query = f"({' OR '.join(clauses)})" if len(clauses) > 1 else clauses[0]
    params = {
        "q": f"when:1d {site_query}",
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
        if (
            not title
            or title.lstrip().startswith("@")
            or REPOST_PREFIX.match(title)
            or REPOSTED_ANYWHERE.search(title)
        ):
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


def fetch_sec_regulator(now: datetime, *, name: str, url: str, timeout: float,
                        user_agent: str, http_cache: object | None = None) -> list[Candidate]:
    response = _get_conditional(
        url, timeout, now=now, http_cache=http_cache, headers={"User-Agent": user_agent}, sec=True,
    )
    if response is None:
        return []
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
        raw_codes = codes if isinstance(codes, (list, tuple)) else str(codes or "").split(",")
        summary = ", ".join(
            f"Item {str(code).strip()}" for code in raw_codes if isinstance(code, (str, int, float)) and str(code).strip()
        )
        items.append(_sec_filing(ticker, form, accession, url, stamp, summary))
        if len(items) == 30:
            break
    return items


def fetch_hugging_face(now: datetime, *, org: str, entity: str, timeout: float,
                       http_cache: object | None = None) -> list[Candidate]:
    response = _get_conditional(
        "https://huggingface.co/api/models",
        timeout,
        now=now,
        http_cache=http_cache,
        cache_key=f"https://huggingface.co/api/models?author={quote(org)}",
        params={
            "author": org, "sort": "createdAt", "direction": -1, "limit": 20,
            "expand[]": ["createdAt", "lastModified", "disabled", "gated", "private", "tags", "pipeline_tag"],
        },
    )
    if response is None:
        return []
    models = response.json()
    if not isinstance(models, list):
        raise ValueError("Hugging Face did not return a model list")
    items = []
    opened_before = _hf_seen(http_cache, org)
    seen = dict(opened_before or {})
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
        title = f"{entity} publishes {name}"
        description = f"Official model repository {repo}"
        # Labs often fill a private repository first and open it weeks later under its old creation date.
        opened = _iso_datetime(seen.get(repo))
        if opened is None and opened_before is not None and repo not in opened_before and stamp < now - timedelta(hours=24):
            changed = _iso_datetime(model.get("lastModified"))
            if changed is not None and now - timedelta(hours=48) <= changed <= now + timedelta(minutes=5):
                opened = changed
        seen[repo] = opened.isoformat() if opened else ""
        if opened:
            title = f"{entity} opens the weights of {name} on Hugging Face"
            description += f", created privately on {stamp:%d %B} and made public on {opened:%d %B %Y}"
            stamp = opened
        if model.get("gated"):
            description += " (weights require Hugging Face access)"
        items.append(Candidate(
            title=title, url=f"https://huggingface.co/{quote(repo)}",
            source="Hugging Face", kind="model", summary=description,
            published_at=stamp, entity=entity, external_id=f"hf:{repo.lower()}", verified=True,
        ))
    if http_cache is not None:
        try:
            http_cache.set_feed_cache(f"hf-seen:{org}", "log", "", now, body=json.dumps(seen), content_type="application/json")
        except Exception as error:
            LOG.debug("Could not save the Hugging Face log (%s).", type(error).__name__)
    return items


def _hf_seen(http_cache: object | None, org: str) -> dict[str, str] | None:
    """Repositories seen public before, with the day a late one opened. None means there is nothing to compare with yet."""
    try:
        log = json.loads(http_cache.get_feed_cache_entry(f"hf-seen:{org}")[2])
        return {repo: stamp for repo, stamp in log.items() if isinstance(stamp, str)}
    except Exception:
        return None


_X_SNOWFLAKE_EPOCH_MS = 1288834974657
# IDs below 2012 are not trusted as timestamps (pre-snowflake or synthetic IDs).
_X_SNOWFLAKE_MIN_ID = (1325376000000 - _X_SNOWFLAKE_EPOCH_MS) << 22


def _x_post_time(post_id: str) -> datetime | None:
    if not isinstance(post_id, str) or not post_id.isdigit() or int(post_id) < _X_SNOWFLAKE_MIN_ID:
        return None
    try:
        return datetime.fromtimestamp(((int(post_id) >> 22) + _X_SNOWFLAKE_EPOCH_MS) / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _x_post_stamp(post_id: str, stamp: datetime | None) -> datetime | None:
    """A feed or tracker time must not make an X post look newer than its ID proves."""
    created = _x_post_time(post_id)
    if created is None:
        return stamp
    if stamp is None or stamp - created > timedelta(hours=1):
        return created
    return stamp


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
    if match is None or match.group(1).lower() != account.lower():
        return None
    return canonical.format(*match.groups()), match.group(2)


def _recent_usage_posts(
    events: list, account: str, cutoff: datetime, latest: datetime,
) -> list[tuple[str, str, datetime]]:
    posts: dict[str, tuple[str, str, datetime]] = {}
    for event in events:
        # NextReset marks a reset that has been announced but not yet landed as "scheduled".
        if not isinstance(event, dict) or event.get("lifecycle") not in (
            "announced", "scheduled", "rolling_out", "confirmed",
        ):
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
            stamp = _x_post_stamp(original[1], _iso_datetime(item.get("publishedAt")))
            if stamp is None:
                continue
            if cutoff <= stamp <= latest:
                url, post_id = original
                posts.setdefault(post_id, (url, post_id, stamp))
            # A later confirmation of the same event can omit the quota change.
            break
    return sorted(posts.values(), key=lambda post: post[2], reverse=True)


def _usage_tracker_events(url: str, timeout: float) -> list:
    with _runtime_cache_lock:
        cached = _usage_tracker_cache.get(url)
        if cached is not None and time.monotonic() < cached[0]:
            return cached[1]
    payload = _get(url, timeout).json()
    events = payload.get("events") if isinstance(payload, dict) else None
    if not isinstance(events, list):
        raise ValueError("Usage tracker did not return an events list")
    with _runtime_cache_lock:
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
            orig = _original_post(link, "x", account, "https://x.com") if isinstance(link, str) else None
            if (
                str(post.get("id")) != post_id
                or not isinstance(author, dict)
                or str(author.get("screen_name", "")).lower() != account.lower()
                or orig is None
                or orig[0].lower() != post_url.lower()
                or orig[1] != post_id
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


X_TIMELINE_URL = "https://api.fxtwitter.com/2/profile/{account}/statuses"
X_TIMELINE_WORKERS = 6
X_EMBED_URL = "https://syndication.twitter.com/srv/timeline-profile/screen-name/{account}"
# X's own embed service allows about 30 reads a window from one address, so it backs up the accounts that matter most.
X_EMBED_MAX_READS = 24
X_TIMELINE_ROUNDS = 8
X_TIMELINE_ROUND_PAUSE = 7.0
X_TIMELINE_BUDGET_SECONDS = 75.0
# An account unread for this long is asked for in every round, whatever its rank.
X_OVERDUE_HOURS = 2.5
_X_READ_LOG = "x-timelines:last-read"
# Kept back from the retry rounds, or a slow API would leave the embed fallback no time to run.
X_EMBED_RESERVE_SECONDS = 20.0
_X_ROLE_ORDER = {"official": 0, "tracker": 1, "bench": 2, "staff": 3, "analyst": 4}
_X_EMBED_DATA_RE = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)
_X_LINK_RE = re.compile(r"https?://\S+|\bpic\.(?:x|twitter)\.com/\S+", re.I)
_X_LEAD_NOISE_RE = re.compile(r"^(?:[^\w$@#\"'“‘(\[]+)", re.UNICODE)


def _x_text(value: object) -> str:
    text = _X_LINK_RE.sub(" ", value if isinstance(value, str) else "")
    return " ".join(text.split())


def _x_post_title(text: str, limit: int = 200) -> str:
    """The post's opening, cut at a sentence when it is long."""
    text = _X_LEAD_NOISE_RE.sub("", text)
    if len(text) <= limit:
        return text
    cut = text[:limit]
    stops = [m.end() for m in re.finditer(r"[.!?](?=\s)", cut)]
    if stops and stops[-1] >= 60:
        return cut[:stops[-1]].strip()
    return cut.rsplit(" ", 1)[0].rstrip(" ,;:")


def _x_timeline_posts(payload: object, handle: str, now: datetime, window_hours: float) -> list[Candidate]:
    rows = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("X timeline did not return a post list")
    entity, role, min_likes = X_TIMELINES[handle]
    oldest = now - timedelta(hours=window_hours)
    own: dict[str, dict] = {}
    for row in rows:
        author = row.get("author") if isinstance(row, dict) else None
        # A repost carries its original author, so this also drops everything the account merely shared.
        if (
            not isinstance(author, dict)
            or str(author.get("screen_name") or "").lower() != handle.lower()
            or row.get("reposted_by")
            or not str(row.get("id") or "").isdigit()
        ):
            continue
        own[str(row["id"])] = row

    def thread_root(row: dict) -> dict | None:
        """The first post when this one continues the account's own thread, else None for a reply to others."""
        for _step in range(20):
            parent = row.get("replying_to")
            if not parent:
                return row
            row = own.get(str(parent.get("status") or "")) if isinstance(parent, dict) else None
            if row is None:
                return None
        return None

    threads: dict[str, list[dict]] = {}
    for post_id in sorted(own, key=int):
        root = thread_root(own[post_id])
        if root is not None:
            threads.setdefault(str(root["id"]), []).append(own[post_id])

    items = []
    for post_id, posts in threads.items():
        root = posts[0]
        stamp = _x_post_time(post_id)
        if stamp is None or not oldest <= stamp <= now + timedelta(minutes=5):
            continue
        likes = root.get("likes")
        likes = likes if isinstance(likes, int) and not isinstance(likes, bool) else 0
        lead = _x_text(root.get("text"))
        if likes < min_likes or len(lead) < 30:
            continue
        parts = [lead, *(_x_text(post.get("text")) for post in posts[1:])]
        quote = root.get("quote")
        if isinstance(quote, dict) and isinstance(quote.get("author"), dict):
            quoted = _x_text(quote.get("text"))
            if quoted:
                parts.insert(1, f"[quoting @{quote['author'].get('screen_name')}: {quoted[:400]}]")
        note = root.get("community_note")
        note = note.get("text") if isinstance(note, dict) else note
        if isinstance(note, str) and note.strip():
            parts.insert(1, f"[X community note disputes this: {_x_text(note)[:300]}]")
        items.append(Candidate(
            title=_x_post_title(lead), url=f"https://x.com/{root['author']['screen_name']}/status/{post_id}",
            source=f"X @{handle}", kind="social", published_at=stamp,
            summary=" ".join(part for part in parts if part)[:2000], entity=entity,
            external_id=f"x:{post_id}", account=handle.lower(), verified=role in {"official", "staff"},
            role=role, likes=likes,
        ))
    return items


def _x_embed_payload(html: str) -> dict:
    """X's embed page, reshaped to the rows ``_x_timeline_posts`` reads."""
    match = _X_EMBED_DATA_RE.search(html or "")
    if match is None:
        raise ValueError("X embed page carried no timeline")
    try:
        entries = json.loads(match.group(1))["props"]["pageProps"]["timeline"]["entries"]
    except (KeyError, TypeError, ValueError):
        raise ValueError("X embed timeline had an unexpected shape") from None

    def text_of(tweet: dict) -> str:
        return unescape(str(tweet.get("full_text") or tweet.get("text") or ""))

    rows = []
    for entry in entries if isinstance(entries, list) else []:
        content = entry.get("content") if isinstance(entry, dict) else None
        tweet = content.get("tweet") if isinstance(content, dict) else None
        if not isinstance(tweet, dict) or not isinstance(tweet.get("user"), dict):
            continue
        row = {
            "id": str(tweet.get("id_str") or ""),
            "text": text_of(tweet),
            "author": {"screen_name": str(tweet["user"].get("screen_name") or "")},
            "likes": tweet.get("favorite_count"),
            "reposted_by": tweet.get("retweeted_status"),
        }
        if tweet.get("in_reply_to_status_id_str") or tweet.get("in_reply_to_screen_name"):
            row["replying_to"] = {"status": str(tweet.get("in_reply_to_status_id_str") or "")}
        quoted = tweet.get("quoted_status")
        if isinstance(quoted, dict) and isinstance(quoted.get("user"), dict):
            row["quote"] = {
                "text": text_of(quoted), "author": {"screen_name": quoted["user"].get("screen_name")},
            }
        rows.append(row)
    return {"results": rows}


BLUESKY_FEED_URL = "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed"
_BLUESKY_POST_RE = re.compile(r"at://[^/]+/app\.bsky\.feed\.post/([A-Za-z0-9]+)")


def _bluesky_posts(payload: object, handle: str, now: datetime, window_hours: float) -> list[Candidate]:
    """Posts from an account's Bluesky page, or from a copy of its X posts there."""
    rows = payload.get("feed") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("Bluesky did not return a post list")
    name, own = BLUESKY_BACKUPS[handle]
    entity, role, _likes = X_TIMELINES[handle]
    items = []
    for row in rows:
        post = row.get("post") if isinstance(row, dict) else None
        if not isinstance(post, dict) or row.get("reason") or not isinstance(post.get("record"), dict):
            continue
        author = post.get("author")
        text = _x_text(post["record"].get("text"))
        match = _BLUESKY_POST_RE.fullmatch(str(post.get("uri") or ""))
        # indexedAt is set by Bluesky; the author chooses createdAt.
        stamp = _iso_datetime(post.get("indexedAt"))
        if (
            match is None or stamp is None or not isinstance(author, dict) or author.get("handle") != name
            or post["record"].get("reply") or text.startswith("RT @") or len(text) < 30
            or not now - timedelta(hours=window_hours) <= stamp <= now + timedelta(minutes=5)
        ):
            continue
        items.append(Candidate(
            title=_x_post_title(text), url=f"https://bsky.app/profile/{name}/post/{match.group(1)}",
            source=f"Bluesky @{name}" if own else f"Copy of X @{handle}", kind="social", published_at=stamp,
            summary=text[:2000], entity=entity, external_id=f"bsky:{match.group(1)}", account=handle.lower(),
            verified=False, role=role if own else "copy",
        ))
    return items


def fetch_x_timelines(
    now: datetime, *, accounts: tuple[str, ...], timeout: float, window_hours: float = 14.0,
    http_cache: object | None = None,
) -> list[Candidate]:
    """Recent original posts from followed X accounts, with no key.

    FxTwitter's public API is read first. Since December 2026 any one read may fail (FxEmbed issue 2850), so
    accounts are retried in rounds; whatever is still missing falls back to X's own embed service, most
    important first, until that says stop. A poll that misses an account is made good by a later one: the last read
    of each account is remembered, and the ones that have waited longest go first.
    """
    deadline = time.monotonic() + X_TIMELINE_BUDGET_SECONDS
    api_deadline = deadline - X_EMBED_RESERVE_SECONDS
    timeout = min(timeout, 10)
    last_read = _x_read_log(http_cache)
    waited = {handle: _hours_since(last_read.get(handle), now) for handle in accounts}

    def overdue(handle: str) -> bool:
        return handle in last_read and waited[handle] >= X_OVERDUE_HOURS

    pending = sorted(
        accounts, key=lambda handle: (not overdue(handle), _X_ROLE_ORDER.get(X_TIMELINES[handle][1], 9), -waited[handle]))
    items: list[Candidate] = []
    served: set[str] = set()

    def read_api(handle: str, with_replies: bool) -> list[Candidate] | None:
        if time.monotonic() > api_deadline:
            return None
        url = X_TIMELINE_URL.format(account=handle) + ("?with_replies=1" if with_replies else "")
        try:
            payload = _get(url, timeout).json()
            posts = _x_timeline_posts(payload, handle, now, window_hours)
            return posts if payload["results"] else None
        except (requests.RequestException, ValueError):
            return None

    with ThreadPoolExecutor(max_workers=X_TIMELINE_WORKERS) as pool:
        for round_number in range(X_TIMELINE_ROUNDS):
            missing = [
                handle for handle in pending
                # After two tries only the accounts that break news are asked again, to go easy on a free service.
                if handle not in served and (
                    round_number < 2 or overdue(handle) or _X_ROLE_ORDER.get(X_TIMELINES[handle][1], 9) <= 2)
            ]
            if not missing:
                break
            # The variant with replies fails less often; the plain one is tried in between.
            results = pool.map(partial(read_api, with_replies=round_number % 2 == 0), missing)
            for handle, posts in zip(missing, results):
                if posts is not None:
                    served.add(handle)
                    items.extend(posts)
            if len(served) == len(pending) or (round_number and not served):
                break  # everything is read, or two spaced rounds got nothing at all
            if round_number + 1 < X_TIMELINE_ROUNDS and time.monotonic() + X_TIMELINE_ROUND_PAUSE < api_deadline:
                time.sleep(X_TIMELINE_ROUND_PAUSE)  # its failures come in waves, so a spaced retry often lands
            else:
                break
    by_api = len(served)
    by_bluesky = 0
    for handle in [name for name in pending if name not in served and name in BLUESKY_BACKUPS]:
        if time.monotonic() > deadline:
            break
        try:
            payload = _get(
                BLUESKY_FEED_URL, min(timeout, 6),
                params={"actor": BLUESKY_BACKUPS[handle][0], "limit": 30, "filter": "posts_no_replies"},
            ).json()
            items.extend(_bluesky_posts(payload, handle, now, window_hours))
        except (requests.RequestException, ValueError):
            continue
        served.add(handle)
        by_bluesky += 1
    last_error: Exception | None = None
    for handle in [name for name in pending if name not in served][:X_EMBED_MAX_READS]:
        if time.monotonic() > deadline:
            break
        try:
            page = _get(X_EMBED_URL.format(account=handle), timeout).text
            items.extend(_x_timeline_posts(_x_embed_payload(page), handle, now, window_hours))
            served.add(handle)
        except requests.HTTPError as error:
            last_error = error
            if getattr(error.response, "status_code", None) == 429:
                break  # the window is used up; the next poll looks back far enough to catch up
        except (requests.RequestException, ValueError) as error:
            last_error = error
    status = getattr(getattr(last_error, "response", None), "status_code", None)
    reason = f"; last embed failure: {f'HTTP {status}' if status else type(last_error).__name__}" if last_error else ""
    LOG.info(
        "X timelines: read %d/%d accounts (%d by API, %d by Bluesky, %d by embed), %d posts%s.",
        len(served), len(pending), by_api, by_bluesky, len(served) - by_api - by_bluesky, len(items), reason,
    )
    if not served:
        raise last_error or ValueError("No X timeline could be read")
    longest = max((waited[handle] for handle in pending if handle not in served and handle in last_read), default=0.0)
    if longest >= X_OVERDUE_HOURS:
        LOG.info("X timelines: the longest unread account has waited %.0f hours.", longest)
    # An account never read yet starts waiting now, so it too becomes overdue instead of staying last for good.
    first_seen = dict.fromkeys(accounts, now.isoformat())
    _save_x_read_log(http_cache, {**first_seen, **last_read, **{handle: now.isoformat() for handle in served}}, now)
    return items


def _hours_since(stamp: str | None, now: datetime) -> float:
    read = _iso_datetime(stamp)
    return max(0.0, (now - read).total_seconds() / 3600) if read else 0.0


def _x_read_log(http_cache: object | None) -> dict[str, str]:
    """When each account was last read. A missing or damaged log only costs the ordering."""
    try:
        log = json.loads(http_cache.get_feed_cache_entry(_X_READ_LOG)[2])
        return {handle: stamp for handle, stamp in log.items() if handle in X_TIMELINES and isinstance(stamp, str)}
    except Exception:
        return {}


def _save_x_read_log(http_cache: object | None, log: dict[str, str], now: datetime) -> None:
    if http_cache is None:
        return
    try:
        http_cache.set_feed_cache(_X_READ_LOG, "log", "", now, body=json.dumps(log), content_type="application/json")
    except Exception as error:
        LOG.debug("Could not save the X read log (%s).", type(error).__name__)


def fetch_rss_bridge(now: datetime, *, platform: str, account: str, url: str,
                     timeout: float, http_cache: object | None = None) -> list[Candidate]:
    if platform not in {"x", "truth"} or account not in SOCIAL_ACCOUNTS:
        raise ValueError("Invalid RSS bridge platform or account")
    response = _get_conditional(url, timeout, now=now, http_cache=http_cache)
    if response is None:
        return []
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
        if REPOST_PREFIX.match(social_text) or REPOSTED_ANYWHERE.search(social_text) or not social_text:
            continue
        post_url, post_id = original
        stamp = _entry_time(entry)
        if platform == "x":
            stamp = _x_post_stamp(post_id, stamp)
        items.append(Candidate(
            title=title or summary[:230], url=post_url,
            source=f"{'X' if platform == 'x' else 'Truth Social'} @{account}", kind="social",
            published_at=stamp, summary=summary[:3000], entity=SOCIAL_ACCOUNTS[account],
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
    start_time = (now.astimezone(UTC) - timedelta(minutes=window_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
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


TRENDFORCE_DRAM_URL = "https://www.trendforce.com/price/dram/dram_spot"
TRENDFORCE_NAND_URL = "https://www.trendforce.com/price/flash/flash_spot"
TRENDFORCE_PRESS_URL = "https://www.trendforce.com/presscenter/news/Semiconductors"
_TRENDFORCE_GMT8 = timezone(timedelta(hours=8))
_PRICE_TABLE_RE = re.compile(r"<table\b[\s\S]*?</table>", re.I)
_PRICE_ROW_RE = re.compile(r"<tr\b[\s\S]*?</tr>", re.I)
_PRICE_CELL_RE = re.compile(r"<t[dh]\b[^>]*>([\s\S]*?)</t[dh]>", re.I)
_PRICE_UPDATE_RE = re.compile(r"Last Update (\d{4}-\d{2}-\d{2})(?: (\d{2}:\d{2}))?")
_PRICE_TITLE_RE = re.compile(r'class="price-title">\s*([^<]+)')
_PRESS_ITEM_RE = re.compile(
    r'href="(/presscenter/news/\d{8}-\d+\.html)"[^>]*>\s*(?:<strong>)?\s*([^<]+?)\s*(?:</strong>)?\s*</a>'
    r"[\s\S]{0,400}?<h4[^>]*>\s*(?:<strong>)?\s*(\d{1,2}\s+[A-Za-z]+\s+20\d{2})",
    re.I,
)


def _read_text(url: str, timeout: float) -> str:
    try:
        return _get(url, timeout).text
    except requests.Timeout:
        return _get(url, timeout).text


def _cell_text(value: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", value)).split())


def _trendforce_stamp(day: str, clock: str, now: datetime) -> datetime | None:
    try:
        stamp = datetime.strptime(f"{day} {clock or '00:00'}", "%Y-%m-%d %H:%M").replace(tzinfo=_TRENDFORCE_GMT8)
    except ValueError:
        return None
    stamp = stamp.astimezone(UTC)
    if stamp > now + timedelta(minutes=5):
        return None
    return stamp


def _memory_series(basis: str, item: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", item.casefold()).strip("-")
    return f"{basis}:{slug}"[:180]


def _memory_form(item: str) -> str:
    if re.search(r"\b(?:so-dimm|rdimm|udimm|dimm|module)\b", item, re.I) or re.search(r"\d\s*GB\b", item):
        return "module"
    if re.search(r"\d\s*Gb\b", item):
        return "chip"
    return "spot"


def _quoted_move(current: str, previous: str) -> Decimal | None:
    try:
        new = Decimal(current.replace(",", ""))
        old = Decimal(previous.replace(",", ""))
    except Exception:
        return None
    if old == 0:
        return None
    return ((new - old) / old * Decimal(100)).quantize(Decimal("0.1"))


def _memory_candidate(
    *,
    item: str,
    basis: str,
    form: str,
    average: str,
    as_of: str,
    published_at: datetime,
    page: str,
    series: str,
    move: str,
    magnitude: str,
    prior: str = "",
    prior_day: str = "",
    currency: str = "",
) -> Candidate:
    amount = f"{currency} {average}".strip()
    if prior and prior_day:
        compared = f" on {as_of} from {prior} on {prior_day}, compared with the earlier TrendForce session average."
    else:
        compared = f" on {as_of}, TrendForce reports."
    title = f"{item} {form} {basis} average {move} {magnitude}% to {amount}{compared}"
    return Candidate(
        title=title,
        url=f"{page}?item={quote(series)}",
        source="TrendForce",
        kind="news",
        entity="Memory Prices",
        verified=True,
        published_at=published_at,
        summary="",
        external_id=f"memory:{series}:{as_of}:{magnitude}",
    )


def fetch_trendforce_prices(
    now: datetime,
    *,
    url: str,
    timeout: float,
    state_path: Path,
    record: bool,
    max_age_minutes: int,
    nand: bool = False,
) -> list[Candidate]:
    """Read public TrendForce spot tables. The first quote of a series is only a baseline."""
    html = _read_text(url, timeout)
    from state import AlertState

    state = AlertState(state_path) if record else None
    try:
        return _trendforce_price_candidates(
            html, now=now, page=url, state=state, max_age_minutes=max_age_minutes, nand=nand,
        )
    finally:
        if state is not None:
            state.db.close()


def _trendforce_price_candidates(
    html: str,
    *,
    now: datetime,
    page: str,
    state: object | None,
    max_age_minutes: int,
    nand: bool,
) -> list[Candidate]:
    found = []
    for table in _PRICE_TABLE_RE.finditer(html):
        previous = html[max(0, table.start() - 700): table.start()]
        title_match = None
        for title_match in _PRICE_TITLE_RE.finditer(previous):
            pass
        updated = None
        for updated in _PRICE_UPDATE_RE.finditer(previous):
            pass
        label = title_match.group(1).casefold() if title_match else ""
        if "contract" in label or "gddr" in label:
            continue
        if not updated:
            continue
        published = _trendforce_stamp(updated.group(1), updated.group(2) or "", now)
        if published is None or published < now - timedelta(minutes=max(max_age_minutes, 24 * 60)):
            continue
        rows = _PRICE_ROW_RE.findall(table.group(0))
        if len(rows) < 2:
            continue
        headers = [_cell_text(cell) for cell in _PRICE_CELL_RE.findall(rows[0])]
        average_at = next((i for i, name in enumerate(headers) if name.casefold() in {"session average", "average"}), None)
        change_at = next((i for i, name in enumerate(headers) if "change" in name.casefold() and "low" not in name.casefold()), None)
        if average_at is None:
            continue
        cadence = "week" if any(name.casefold().startswith("weekly") for name in headers) else "session"
        currency = "USD" if re.search(r"\bUSD\b|US\$", previous) else ""
        for row in rows[1:]:
            cells = [_cell_text(cell) for cell in _PRICE_CELL_RE.findall(row)]
            if len(cells) <= average_at or not cells[0]:
                continue
            item = cells[0]
            if nand and not re.search(r"\b(?:nand|slc|mlc|tlc|qlc)\b", item, re.I):
                continue
            if re.search(r"\b(?:card|usb|microsd|sd card)\b", item, re.I):
                continue
            average = cells[average_at].replace(" ", "")
            if not re.fullmatch(r"\d[\d,]*(?:\.\d+)?", average):
                continue
            change = None
            if change_at is not None and change_at < len(cells):
                parsed = re.search(r"-?\d+(?:\.\d+)?", cells[change_at].replace(",", ""))
                if parsed:
                    change = Decimal(parsed.group(0))
            series = _memory_series("nand-spot" if nand else "dram-spot", item)
            form = _memory_form(item)
            basis = "spot"
            emitted = _emit_memory_row(
                item=item, basis=basis, form=form, average=average, change=change, cadence=cadence,
                as_of=updated.group(1), published_at=published, page=page, series=series,
                state=state, currency=currency,
            )
            if emitted is not None:
                found.append(emitted)
    return found


def _emit_memory_row(
    *,
    item: str,
    basis: str,
    form: str,
    average: str,
    change: Decimal | None,
    cadence: str,
    as_of: str,
    published_at: datetime,
    page: str,
    series: str,
    state: object | None,
    currency: str,
) -> Candidate | None:
    def remember() -> None:
        if state is not None and hasattr(state, "remember_memory_quote"):
            state.remember_memory_quote(series, as_of, average)

    def build(move: str, magnitude: str, prior: str = "", prior_day: str = "") -> Candidate:
        return _memory_candidate(
            item=item, basis=basis, form=form, average=average, as_of=as_of,
            published_at=published_at, page=page, series=series, move=move,
            magnitude=magnitude, prior=prior, prior_day=prior_day, currency=currency,
        )

    if cadence == "week":
        remember()
        if change is None or abs(change) < 5:
            return None
        return build("fell" if change < 0 else "rose", format(abs(change), "f"))
    if change is not None and abs(change) >= 5:
        remember()
        return build("fell" if change < 0 else "rose", format(abs(change), "f"))
    if state is not None and hasattr(state, "memory_quote_before"):
        for min_days, bar in ((6, Decimal("5")), (28, Decimal("10"))):
            selected = state.memory_quote_before(series, as_of, min_days)
            if not selected:
                continue
            delta = _quoted_move(average, selected[1])
            if delta is not None and abs(delta) >= bar:
                remember()
                return build(
                    "fell" if delta < 0 else "rose",
                    format(abs(delta), "f"),
                    selected[1],
                    selected[0],
                )
    remember()
    return None


def fetch_trendforce_press(
    now: datetime,
    *,
    url: str,
    timeout: float,
    max_age_minutes: int,
) -> list[Candidate]:
    """Keep a TrendForce press headline only when it already states a price benchmark."""
    from filters import _memory_price_match

    html = _read_text(url, timeout)
    items = []
    seen = set()
    for match in _PRESS_ITEM_RE.finditer(html):
        href, title, day = match.group(1), _cell_text(match.group(2)), _cell_text(match.group(3))
        if href in seen or _memory_price_match(title) is None:
            continue
        try:
            published = datetime.strptime(day, "%d %B %Y").replace(tzinfo=_TRENDFORCE_GMT8).astimezone(UTC)
        except ValueError:
            continue
        if published.astimezone(_TRENDFORCE_GMT8).date() == now.astimezone(_TRENDFORCE_GMT8).date():
            published = min(now.astimezone(UTC), published + timedelta(hours=18))
        if published > now + timedelta(minutes=5) or published < now - timedelta(minutes=max(max_age_minutes, 24 * 60)):
            continue
        seen.add(href)
        items.append(Candidate(
            title=title,
            url=f"https://www.trendforce.com{href}",
            source="TrendForce",
            kind="news",
            entity="Memory Prices",
            verified=True,
            published_at=published,
            summary="",
        ))
    return items


def get_sources(settings: Settings, *, http_cache: object | None = None, record_state: bool = True) -> list[Source]:
    """Return independently callable adapters so slow and failed feeds are isolated."""
    timeout = settings.http_timeout
    enabled = frozenset(settings.enabled_entities)
    # Schedule fast non-Google-News adapters first so worker threads complete direct
    # RSS/API feeds concurrently while Google News queries pace cleanly afterwards.
    sources = [
        (name, partial(fetch_official_rss, name=name, url=url, entity=entity, timeout=timeout, http_cache=http_cache))
        for name, url, entity in OFFICIAL_FEEDS
        if entity in enabled
    ]
    if enabled:
        sources.extend(
            (name, partial(fetch_official_rss, name=publisher, url=url, entity="", timeout=timeout, verified=False, http_cache=http_cache))
            for name, url, publisher in TIER1_DIRECT_FEEDS
        )
    sources.extend(
        (
            name, partial(fetch_official_macro, name=name, url=url, entity=entity,
                          timeout=timeout, max_age_minutes=max(settings.news_max_age_minutes, MAJOR_NEWS_MAX_AGE_MINUTES),
                          http_cache=http_cache),
        )
        for name, url, entity in OFFICIAL_MACRO_FEEDS
        if entity in enabled
    )
    sources.extend(
        (name, partial(fetch_major_incidents, name=name, url=url, entity=entity, timeout=timeout))
        for name, url, entity in STATUS_FEEDS
        if entity in enabled
    )
    if GCP_STATUS_FEED[2] in enabled:
        sources.append((
            GCP_STATUS_FEED[0],
            partial(
                fetch_gcp_status,
                name=GCP_STATUS_FEED[0],
                url=GCP_STATUS_FEED[1],
                entity=GCP_STATUS_FEED[2],
                timeout=timeout,
                http_cache=http_cache,
            ),
        ))
    if "Alphabet / Google" in enabled:
        sources.append((
            "Gemini API Changelog",
            partial(fetch_gemini_changelog, url=GEMINI_CHANGELOG_URL, timeout=timeout),
        ))
    sources.extend(
        (name, partial(fetch_official_rss, name=name, url=url, entity=entity, timeout=timeout, verified=False, http_cache=http_cache))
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
    # An entity the reader switched off stays off; accounts without a watchlist entity follow the feed as a whole.
    handles = tuple(
        handle for handle, (entity, _role, _likes) in X_TIMELINES.items()
        if entity in enabled or entity not in DEFAULT_ENABLED_ENTITIES
    )
    if enabled and handles:
        # The slowest source by far (its retries are spaced out), so it starts first.
        sources.insert(0, (
            "X timelines", partial(fetch_x_timelines, accounts=handles, timeout=timeout, http_cache=http_cache)))
        sources.extend(
            (name, partial(fetch_official_rss, name=publisher, url=url, entity="", timeout=timeout, verified=False, http_cache=http_cache))
            for name, url, publisher in CURATED_FEEDS
        )
    if enabled:
        sources.append((
            "Hacker News",
            partial(fetch_hacker_news, url=HACKER_NEWS_URL, timeout=timeout),
        ))
        sources.append(("OpenRouter models", partial(fetch_openrouter_models, timeout=timeout)))
        sources.append(("xAI Status", partial(
            fetch_status_rss, name="xAI Status", url=XAI_STATUS_URL, entity="xAI", timeout=timeout, http_cache=http_cache)))
        sources.extend(
            (name, partial(fetch_major_incidents, name=name, url=url, entity="", timeout=timeout))
            for name, url in WEB_STATUS_FEEDS
        )
        sources.extend(
            (name, partial(fetch_official_rss, name=name, url=url, entity=entity, timeout=timeout, http_cache=http_cache))
            for name, url, entity in EXTRA_LAB_FEEDS
        )
        sources.extend(
            (f"Hugging Face: {org}", partial(fetch_hugging_face, org=org, entity=entity, timeout=timeout, http_cache=http_cache))
            for org, entity in EXTRA_HF_ORGS.items()
        )
    if "Amazon" in enabled:
        sources.append(("AWS Status", partial(fetch_aws_events, timeout=timeout)))
    if "Microsoft" in enabled:
        sources.append(("Azure Status", partial(
            fetch_status_rss, name="Azure Status", url=AZURE_STATUS_URL, entity="Microsoft", timeout=timeout,
            http_cache=http_cache)))
    if "AI Policy" in enabled:
        sources.append(("BIS export rules", partial(fetch_bis_rules, timeout=timeout)))
    sources.extend(
        (f"Hugging Face: {org}", partial(fetch_hugging_face, org=org, entity=entity, timeout=timeout, http_cache=http_cache))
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
            (name, partial(fetch_sec_regulator, name=name, url=url, http_cache=http_cache, **sec))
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
            partial(fetch_rss_bridge, platform=platform, account=account, url=bridge["url"], timeout=timeout, http_cache=http_cache),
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

    if "Memory Prices" in enabled:
        memory = {
            "timeout": timeout,
            "state_path": settings.state_path,
            "record": record_state,
            "max_age_minutes": settings.news_max_age_minutes,
        }
        sources.append((
            "TrendForce DRAM prices",
            partial(fetch_trendforce_prices, url=TRENDFORCE_DRAM_URL, nand=False, **memory),
        ))
        sources.append((
            "TrendForce NAND prices",
            partial(fetch_trendforce_prices, url=TRENDFORCE_NAND_URL, nand=True, **memory),
        ))
        sources.append((
            "TrendForce Press Center",
            partial(
                fetch_trendforce_press,
                url=TRENDFORCE_PRESS_URL,
                timeout=timeout,
                max_age_minutes=settings.news_max_age_minutes,
            ),
        ))

    # Google News adapters run last so _gnews_lock never starves fast direct feeds.
    for group, entries in REUTERS_NEWS_GROUPS:
        fragments = [fragment for entity, fragment in entries if entity in enabled]
        if fragments:
            sources.append((
                f"Google News: {group}",
                partial(
                    fetch_google_news,
                    group=group,
                    query=" OR ".join(fragments),
                    trigger_terms="",
                    site="reuters.com",
                    timeout=timeout,
                ),
            ))
    for group, entries in NEWS_GROUP_QUERIES.items():
        fragments = [fragment for entity, fragment in entries if entity in enabled]
        if fragments:
            sources.append((
                f"Google News: {group}",
                partial(
                    fetch_google_news,
                    group=group,
                    query=" OR ".join(fragments),
                    trigger_terms=NEWS_GROUP_TRIGGERS.get(group, NEWS_TRIGGER_TERMS),
                    timeout=timeout,
                ),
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
    for group, entries, trigger_terms in MACRO_AND_VOICE_NEWS_GROUPS:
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
    for group, entity, platform, accounts in SOCIAL_NEWS_GROUPS:
        if entity:
            if entity not in enabled:
                continue
            scoped_accounts = accounts
        else:
            scoped_accounts = tuple(
                handle for handle in accounts
                if handle.lower() in AI_TRACKER_ACCOUNTS
                or SOCIAL_ACCOUNTS.get(handle.lower()) in enabled
            )
            if not scoped_accounts or not enabled:
                continue
        source_name = f"Truth Social @{scoped_accounts[0]}" if platform == "truth" else f"X: {group}"
        sources.append((
            source_name,
            partial(
                fetch_google_news_social,
                group=group,
                entity=entity,
                platform=platform,
                accounts=scoped_accounts,
                timeout=timeout,
            ),
        ))
    return sources
