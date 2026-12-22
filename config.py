from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parent
CHANNELS = ("telegram", "ntfy", "whatsapp")
DEFAULT_WHATSAPP_GRAPH_API_VERSION = "v27.0"
MAJOR_NEWS_MAX_AGE_MINUTES = 24 * 60

WATCHLIST = {
    "NVDA": "Nvidia",
    "AMZN": "Amazon",
    "GOOGL": "Alphabet / Google",
    "GOOG": "Alphabet / Google",
    "MSFT": "Microsoft",
    "META": "Meta",
    "AMD": "AMD",
    "INTC": "Intel",
    "MU": "Micron",
    "000660.KS": "SK Hynix",
    "005930.KS": "Samsung",
    "SNDK": "SanDisk",
    "WDC": "Western Digital",
    "TSM": "TSMC",
    "AVGO": "Broadcom",
    "BABA": "Alibaba",
    "ANT": "Anthropic",
}

ENTITIES = tuple(dict.fromkeys((
    *WATCHLIST.values(), "OpenAI", "Anthropic", "Thinking Machines Lab", "xAI",
    "DeepSeek", "Moonshot AI", "Zhipu AI", "ByteDance", "Marksans Pharma",
    "Jim Cramer", "Michael Burry", "Donald Trump", "US Inflation", "Fed Rate", "AI Policy", "Memory Prices",
)))

DEFAULT_ENABLED_ENTITIES = (
    "Nvidia",
    "Amazon",
    "Alphabet / Google",
    "Anthropic",
    "OpenAI",
    "Thinking Machines Lab",
    "Alibaba",
    "Zhipu AI",
    "Moonshot AI",
    "Micron",
    "SanDisk",
    "Intel",
    "AMD",
    "DeepSeek",
    "Microsoft",
    "Meta",
    "SK Hynix",
    "Samsung",
    "Jim Cramer",
    "Michael Burry",
    "Donald Trump",
    "US Inflation",
    "Fed Rate",
    "AI Policy",
    "Memory Prices",
)

ENTITY_INPUT_ALIASES = {
    **{entity.casefold(): entity for entity in ENTITIES},
    **{ticker.casefold(): entity for ticker, entity in WATCHLIST.items()},
    "google": "Alphabet / Google",
    "alphabet": "Alphabet / Google",
    "aws": "Amazon",
    "thinking machines": "Thinking Machines Lab",
    "thinking machines lab": "Thinking Machines Lab",
    "thinking mind": "Thinking Machines Lab",
    "thinkymachines": "Thinking Machines Lab",
    "mira murati": "Thinking Machines Lab",
    "qwen": "Alibaba",
    "z.ai": "Zhipu AI",
    "zai": "Zhipu AI",
    "zhipu": "Zhipu AI",
    "kimi": "Moonshot AI",
    "moonshot": "Moonshot AI",
    "hynix": "SK Hynix",
    "samsung electronics": "Samsung",
    "cramer": "Jim Cramer",
    "burry": "Michael Burry",
    "scion": "Michael Burry",
    "scion asset management": "Michael Burry",
    "trump": "Donald Trump",
    "inflation": "US Inflation",
    "cpi": "US Inflation",
    "pce": "US Inflation",
    "ppi": "US Inflation",
    "fed": "Fed Rate",
    "fomc": "Fed Rate",
    "powell": "Fed Rate",
    "federal reserve": "Fed Rate",
    "interest rate": "Fed Rate",
    "fed rates": "Fed Rate",
    "memory prices": "Memory Prices",
    "memory price": "Memory Prices",
    "dram prices": "Memory Prices",
    "marksans": "Marksans Pharma",
}

SOCIAL_ACCOUNTS = {
    # Alphabet / Google (DeepMind / AI Studio / Gemini)
    "googledeepmind": "Alphabet / Google",
    "googleaistudio": "Alphabet / Google",
    "geminiapp": "Alphabet / Google",
    "officiallogank": "Alphabet / Google",
    "_mohansolo": "Alphabet / Google",
    "demishassabis": "Alphabet / Google",
    "jeffdean": "Alphabet / Google",
    "joshwoodward": "Alphabet / Google",
    "tulseedoshi": "Alphabet / Google",
    "barret_zoph": "Alphabet / Google",
    # OpenAI
    "openai": "OpenAI",
    "openaidevs": "OpenAI",
    "thsottiaux": "OpenAI",
    "sama": "OpenAI",
    "gdb": "OpenAI",
    "markchen90": "OpenAI",
    "_catwu": "OpenAI",
    "trq212": "OpenAI",
    # Thinking Machines Lab
    "thinkymachines": "Thinking Machines Lab",
    "miramurati": "Thinking Machines Lab",
    "johnschulman2": "Thinking Machines Lab",
    # Anthropic
    "anthropicai": "Anthropic",
    "claudeai": "Anthropic",
    "bcherny": "Anthropic",
    "alexalbert__": "Anthropic",
    "mikeyk": "Anthropic",
    # Other tracked entities & voices
    "nvidia": "Nvidia",
    "nvidiaai": "Nvidia",
    "deepseek_ai": "DeepSeek",
    "alibaba_qwen": "Alibaba",
    "kimi_moonshot": "Moonshot AI",
    "zai_org": "Zhipu AI",
    "aiatmeta": "Meta",
    "microsoft": "Microsoft",
    "msftresearch": "Microsoft",
    "jimcramer": "Jim Cramer",
    "michaeljburry": "Michael Burry",
    "realdonaldtrump": "Donald Trump",
}

# X accounts read directly (public timeline, no key). handle: (entity, role, minimum likes).
# "official" is a company or product account, "staff" a named person at one, "bench" an independent
# evaluator, "tracker" a leak or release watcher whose claims are unconfirmed, "analyst" a chip,
# market or developer voice. The likes floor removes small talk; the editor judges what is left.
X_TIMELINES: dict[str, tuple[str, str, int]] = {
    "OpenAI": ("OpenAI", "official", 300),
    "OpenAIDevs": ("OpenAI", "official", 300),
    "AnthropicAI": ("Anthropic", "official", 300),
    "claudeai": ("Anthropic", "official", 300),
    "ClaudeDevs": ("Anthropic", "official", 300),
    "GoogleDeepMind": ("Alphabet / Google", "official", 300),
    "GoogleAIStudio": ("Alphabet / Google", "official", 200),
    "GeminiApp": ("Alphabet / Google", "official", 300),
    "antigravity": ("Alphabet / Google", "official", 200),
    "xai": ("xAI", "official", 300),
    "AIatMeta": ("Meta", "official", 200),
    "MicrosoftAI": ("Microsoft", "official", 100),
    "MistralAI": ("Mistral AI", "official", 200),
    "deepseek_ai": ("DeepSeek", "official", 100),
    "Alibaba_Qwen": ("Alibaba", "official", 200),
    "Kimi_Moonshot": ("Moonshot AI", "official", 200),
    "Zai_org": ("Zhipu AI", "official", 200),
    "thinkymachines": ("Thinking Machines Lab", "official", 200),
    "nvidia": ("Nvidia", "official", 500),
    "sama": ("OpenAI", "staff", 1500),
    "gdb": ("OpenAI", "staff", 1500),
    "thsottiaux": ("OpenAI", "staff", 800),
    "_catwu": ("OpenAI", "staff", 800),
    "trq212": ("OpenAI", "staff", 1000),
    "bcherny": ("Anthropic", "staff", 1000),
    "alexalbert__": ("Anthropic", "staff", 1000),
    "mikeyk": ("Anthropic", "staff", 800),
    "OfficialLoganK": ("Alphabet / Google", "staff", 500),
    "_mohansolo": ("Alphabet / Google", "staff", 400),
    "demishassabis": ("Alphabet / Google", "staff", 1000),
    "joshwoodward": ("Alphabet / Google", "staff", 400),
    "elonmusk": ("xAI", "staff", 20000),
    "ArtificialAnlys": ("", "bench", 100),
    "arena": ("", "bench", 100),
    "EpochAIResearch": ("", "bench", 150),
    "METR_Evals": ("", "bench", 100),
    "arcprize": ("", "bench", 100),
    "testingcatalog": ("", "tracker", 80),
    "legit_api": ("", "tracker", 100),
    "btibor91": ("", "tracker", 80),
    "synthwavedd": ("", "tracker", 250),
    "scaling01": ("", "tracker", 250),
    "kimmonismus": ("", "tracker", 400),
    "AndrewCurran_": ("", "tracker", 300),
    "chetaslua": ("", "tracker", 400),
    "apples_jimmy": ("", "tracker", 250),
    "ClaudeCodeLog": ("Anthropic", "tracker", 100),
    "SemiAnalysis_": ("", "analyst", 250),
    "dylan522p": ("", "analyst", 400),
    "jukan05": ("", "analyst", 200),
    "zephyr_z9": ("", "analyst", 300),
    "simonw": ("", "analyst", 250),
    "karpathy": ("", "analyst", 3000),
    "DeItaone": ("", "analyst", 200),
}

# Where the same posts can be read on Bluesky's open API when X cannot be read: handle -> (Bluesky name, own account).
# False marks a copy run by someone else, which is never treated as the company speaking.
BLUESKY_BACKUPS: dict[str, tuple[str, bool]] = {
    "testingcatalog": ("testingcatalog.com", True),
    "btibor91": ("btibor91.blaho.me", True),
    "EpochAIResearch": ("epochai.bsky.social", True),
    "METR_Evals": ("metr.org", True),
    "simonw": ("simonwillison.net", True),
    "OpenAI": ("openai.xmirror.bot", False),
    "AnthropicAI": ("anthropicai.xmirror.bot", False),
    "Kimi_Moonshot": ("kimi-moonshot-bot.eurosky.social", False),
    "sama": ("sama.xmirror.bot", False),
    "thsottiaux": ("thsottiaux-bot.eurosky.social", False),
    "trq212": ("trq212.xmirror.bot", False),
    "bcherny": ("bcherny.xmirror.bot", False),
}

AI_TRACKER_ACCOUNTS = frozenset({
    "testingcatalog",
    "legit_api",
    "btibor91",
    "scaling01",
    "kimmonismus",
})

SPEAKER_LABELS: dict[str, str] = {
    "officiallogank": "Logan Kilpatrick",
    "_mohansolo": "Varun Mohan",
    "demishassabis": "Demis Hassabis",
    "jeffdean": "Jeff Dean",
    "joshwoodward": "Josh Woodward",
    "tulseedoshi": "Tulsee Doshi",
    "barret_zoph": "Barret Zoph",
    "sama": "Sam Altman",
    "gdb": "Greg Brockman",
    "thsottiaux": "Tibo (OpenAI)",
    "markchen90": "Mark Chen",
    "_catwu": "Cat Wu",
    "trq212": "Thariq Shihipar",
    "miramurati": "Mira Murati",
    "johnschulman2": "John Schulman",
    "bcherny": "Boris Cherny",
    "alexalbert__": "Alex Albert",
    "mikeyk": "Mike Krieger",
    "jimcramer": "Jim Cramer",
    "michaeljburry": "Michael Burry",
    "realdonaldtrump": "Donald Trump",
}

BRAND_SOCIAL_ACCOUNTS: frozenset[str] = frozenset({
    "googledeepmind",
    "googleaistudio",
    "geminiapp",
    "openai",
    "openaidevs",
    "thinkymachines",
    "anthropicai",
    "claudeai",
    "nvidia",
    "nvidiaai",
    "deepseek_ai",
    "alibaba_qwen",
    "kimi_moonshot",
    "zai_org",
    "aiatmeta",
    "microsoft",
    "msftresearch",
})


class ConfigurationError(ValueError):
    pass


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def _integer(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        result = int(_env(name, str(default)))
    except ValueError:
        raise ConfigurationError(f"{name} must be a whole number.") from None
    if not minimum <= result <= maximum:
        raise ConfigurationError(f"{name} must be between {minimum} and {maximum}.")
    return result


def _bool(name: str) -> bool:
    value = _env(name, "false").lower()
    if value in {"true", "yes", "1", "on"}:
        return True
    if value in {"false", "no", "0", "off"}:
        return False
    raise ConfigurationError(f"{name} must be true or false.")


def _path(name: str, default: str) -> Path:
    value = Path(_env(name, default)).expanduser()
    return (ROOT / value).resolve()


def _safe_service_url(value: str) -> bool:
    try:
        parts = urlsplit(value)
        parts.port  # raises ValueError for a malformed port
        return bool(
            parts.hostname
            and not parts.username
            and not parts.password
            and (parts.scheme == "https" or
                 (parts.scheme == "http" and parts.hostname in {"127.0.0.1", "::1", "localhost"}))
        )
    except ValueError:
        return False


def _bridges() -> list[dict[str, str]]:
    try:
        rows = json.loads(_env("BRIDGE_FEEDS_JSON", "[]"))
    except json.JSONDecodeError:
        raise ConfigurationError("BRIDGE_FEEDS_JSON must be a JSON list of feed objects.") from None
    if not isinstance(rows, list) or len(rows) > 100:
        raise ConfigurationError("BRIDGE_FEEDS_JSON must contain at most 100 feed objects.")
    bridges = []
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict) or not all(isinstance(row.get(key), str)
                                               for key in ("platform", "account", "url")):
            raise ConfigurationError(f"Bridge entry {index} requires platform, account and url strings.")
        platform = row["platform"].strip().lower()
        platform = {"twitter": "x", "truthsocial": "truth", "truth-social": "truth"}.get(platform, platform)
        account = row["account"].strip().lower().lstrip("@")
        url = row["url"].strip()
        if platform not in {"x", "truth"} or account not in SOCIAL_ACCOUNTS:
            raise ConfigurationError(f"Bridge entry {index} has an unsupported platform or account.")
        if platform == "truth" and account != "realdonaldtrump":
            raise ConfigurationError(f"Bridge entry {index} must use realDonaldTrump on Truth Social.")
        if not _safe_service_url(url):
            raise ConfigurationError(f"Bridge entry {index} requires an HTTPS feed URL.")
        bridges.append({"platform": platform, "account": account, "url": url})
    return bridges


def _ntfy_min_urgency() -> str:
    value = _env("NTFY_MIN_URGENCY", "high").lower()
    if value not in {"high", "critical"}:
        raise ConfigurationError("NTFY_MIN_URGENCY must be high or critical.")
    return value


def _quiet_hours_utc() -> str:
    value = _env("QUIET_HOURS_UTC")
    if not value:
        return ""
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]-(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ConfigurationError("QUIET_HOURS_UTC must use HH:MM-HH:MM in 24-hour UTC time (for example 22:00-06:00).")
    return value


def _enabled_entities() -> tuple[str, ...]:
    raw = _env("WATCHLIST_ENTITIES")
    if not raw:
        return DEFAULT_ENABLED_ENTITIES
    if raw.lower() == "all":
        return ENTITIES
    selected = []
    for item in raw.split(","):
        token = " ".join(item.strip().split())
        if not token:
            continue
        canonical = ENTITY_INPUT_ALIASES.get(token.casefold())
        if canonical is None:
            raise ConfigurationError(f"Unknown company in WATCHLIST_ENTITIES: {token}")
        selected.append(canonical)
    if not selected:
        raise ConfigurationError("WATCHLIST_ENTITIES must include at least one supported company or all.")
    return tuple(dict.fromkeys(selected))


@dataclass(frozen=True)
class Settings:
    notification_channels: tuple[str, ...] = ("telegram",)
    telegram_bot_token: str = field(default="", repr=False)
    telegram_chat_id: str = field(default="", repr=False)
    telegram_allowed_chat_id: str = field(default="", repr=False)
    # Auto-delete sent Telegram alerts after this many hours (0 disables). Telegram only lets bots
    # delete their own messages for 48 hours, so the value is clamped to 47.
    telegram_delete_after_hours: int = 24
    send_spacing_seconds: int = 3
    max_sends_per_24h: int = 300
    ntfy_url: str = field(default="", repr=False)
    ntfy_token: str = field(default="", repr=False)
    ntfy_min_urgency: str = "high"
    ntfy_delete_after_hours: int = 24
    ntfy_delete_max_per_run: int = 20
    quiet_hours_utc: str = ""
    whatsapp_access_token: str = field(default="", repr=False)
    whatsapp_phone_number_id: str = ""
    whatsapp_test_waba_id: str = ""
    whatsapp_messaging_account_id: str = ""
    whatsapp_to: str = field(default="", repr=False)
    whatsapp_allowed_to: str = field(default="", repr=False)
    whatsapp_graph_api_version: str = DEFAULT_WHATSAPP_GRAPH_API_VERSION
    enabled_entities: tuple[str, ...] = DEFAULT_ENABLED_ENTITIES
    sec_user_agent: str = field(default="", repr=False)
    finnhub_api_key: str = field(default="", repr=False)
    earnings_schedule_path: Path = ROOT / "earnings_schedule.json"
    bridges: list[dict[str, str]] = field(default_factory=list, repr=False)
    x_bearer_token: str = field(default="", repr=False)
    x_accounts: tuple[str, ...] = ()
    llm_filter_enabled: bool = False
    llm_api_url: str = field(default="", repr=False)
    llm_api_key: str = field(default="", repr=False)
    llm_model: str = ""
    http_timeout: float = 10
    poll_seconds: int = 180
    news_max_age_minutes: int = 360
    fetch_workers: int = 12
    state_path: Path = ROOT / "alert-state.sqlite3"

    def validate_telegram(self) -> None:
        if not _valid_token(self.telegram_bot_token):
            raise ConfigurationError("Set TELEGRAM_BOT_TOKEN to the token issued by BotFather.")
        if not re.fullmatch(r"[1-9][0-9]*", self.telegram_chat_id):
            raise ConfigurationError("Set TELEGRAM_CHAT_ID to your private numeric chat ID.")
        if self.telegram_chat_id != self.telegram_allowed_chat_id:
            raise ConfigurationError("TELEGRAM_CHAT_ID must match TELEGRAM_ALLOWED_CHAT_ID.")

    def validate_whatsapp(self) -> None:
        if not self.whatsapp_access_token or any(char.isspace() for char in self.whatsapp_access_token):
            raise ConfigurationError("Set WHATSAPP_ACCESS_TOKEN to the Meta Cloud API access token.")
        if not re.fullmatch(r"[1-9][0-9]*", self.whatsapp_phone_number_id):
            raise ConfigurationError("Set WHATSAPP_PHONE_NUMBER_ID to the test sender's numeric Phone number ID.")
        if not re.fullmatch(r"[1-9][0-9]*", self.whatsapp_test_waba_id):
            raise ConfigurationError("Set WHATSAPP_TEST_WABA_ID to the test WhatsApp Business Account ID.")
        if self.whatsapp_messaging_account_id:
            raise ConfigurationError("Keep WHATSAPP_MESSAGING_ACCOUNT_ID blank to use the test sender's account.")
        if not re.fullmatch(r"\+[1-9][0-9]{1,14}", self.whatsapp_to):
            raise ConfigurationError("Set WHATSAPP_TO to the recipient's full international number starting with +.")
        if self.whatsapp_to != self.whatsapp_allowed_to:
            raise ConfigurationError("WHATSAPP_TO must match the authorized recipient in WHATSAPP_ALLOWED_TO.")
        if not re.fullmatch(r"v[1-9][0-9]*\.[0-9]+", self.whatsapp_graph_api_version):
            raise ConfigurationError("Set WHATSAPP_GRAPH_API_VERSION to a version such as v27.0.")

    @classmethod
    def from_env(cls, *, mode: str, dry_run: bool = False) -> "Settings":
        load_dotenv(ROOT / ".env")
        bot_token = _env("TELEGRAM_BOT_TOKEN")
        if mode == "chat-id":
            if not _valid_token(bot_token):
                raise ConfigurationError("Set TELEGRAM_BOT_TOKEN to the token issued by BotFather.")
            return cls(telegram_bot_token=bot_token, http_timeout=_integer("HTTP_TIMEOUT", 10, 2, 60))

        raw_channels = "whatsapp" if mode == "whatsapp-check" else (
            "telegram" if mode == "telegram-check" else _env("NOTIFY_CHANNEL", _env("NOTIFICATION_CHANNELS", "telegram")).lower()
        )
        if _env("NOTIFY_CHANNEL") and raw_channels not in {"telegram", "ntfy", "whatsapp"}:
            raise ConfigurationError("NOTIFY_CHANNEL must be telegram, ntfy or whatsapp.")
        if raw_channels == "both":
            raw_channels = "telegram,ntfy"
        selected = {channel.strip() for channel in raw_channels.split(",")}
        if not selected <= set(CHANNELS):
            raise ConfigurationError("NOTIFICATION_CHANNELS accepts telegram, ntfy and whatsapp, separated by commas.")
        channels = tuple(channel for channel in CHANNELS if channel in selected)
        chat_id = _env("TELEGRAM_CHAT_ID")
        ntfy_url = _env("NTFY_URL")
        if "ntfy" in channels and (not dry_run or ntfy_url):
            if not _safe_service_url(ntfy_url) or not urlsplit(ntfy_url).path.strip("/"):
                raise ConfigurationError("NTFY_URL requires the HTTPS server address and its topic path.")
        shared = {
            "notification_channels": channels,
            "telegram_bot_token": bot_token,
            "telegram_chat_id": chat_id,
            "telegram_allowed_chat_id": _env("TELEGRAM_ALLOWED_CHAT_ID"),
            "telegram_delete_after_hours": min(_integer("TELEGRAM_DELETE_AFTER_HOURS", 24, 0, 8760), 47),
            "send_spacing_seconds": _integer("SEND_SPACING_SECONDS", 3, 0, 3600),
            "max_sends_per_24h": _integer("MAX_SENDS_PER_24H", 300, 1, 10000),
            "ntfy_url": ntfy_url,
            "ntfy_token": _env("NTFY_TOKEN"),
            "ntfy_min_urgency": _ntfy_min_urgency(),
            "ntfy_delete_after_hours": _integer("NTFY_DELETE_AFTER_HOURS", 24, 0, 24 * 30),
            "ntfy_delete_max_per_run": _integer("NTFY_DELETE_MAX_PER_RUN", 20, 0, 200),
            "quiet_hours_utc": _quiet_hours_utc(),
            "whatsapp_access_token": _env("WHATSAPP_ACCESS_TOKEN"),
            "whatsapp_phone_number_id": _env("WHATSAPP_PHONE_NUMBER_ID"),
            "whatsapp_test_waba_id": _env("WHATSAPP_TEST_WABA_ID"),
            "whatsapp_messaging_account_id": _env("WHATSAPP_MESSAGING_ACCOUNT_ID"),
            "whatsapp_to": _env("WHATSAPP_TO"),
            "whatsapp_allowed_to": _env("WHATSAPP_ALLOWED_TO"),
            "whatsapp_graph_api_version": _env("WHATSAPP_GRAPH_API_VERSION", DEFAULT_WHATSAPP_GRAPH_API_VERSION),
            "enabled_entities": _enabled_entities(),
            "http_timeout": _integer("HTTP_TIMEOUT", 10, 2, 60),
            "state_path": _path("ALERT_STATE_PATH", "alert-state.sqlite3"),
        }
        notifier_settings = cls(**shared)
        if "telegram" in channels and not dry_run:
            notifier_settings.validate_telegram()
        if "whatsapp" in channels and not dry_run:
            notifier_settings.validate_whatsapp()
        if mode in {"test", "whatsapp-check", "telegram-check"}:
            return notifier_settings

        sec_user_agent = _env("SEC_USER_AGENT")
        if sec_user_agent and not re.fullmatch(r".+\s[^\s@]+@[^\s@]+\.[^\s@]+", sec_user_agent):
            raise ConfigurationError("SEC_USER_AGENT requires a name followed by a real contact email.")
        llm_enabled = _bool("LLM_FILTER_ENABLED")
        llm_url = _env("LLM_API_URL")
        llm_key = _env("LLM_API_KEY")
        llm_model = _env("LLM_MODEL")
        if llm_enabled and (not _safe_service_url(llm_url) or not llm_model):
            raise ConfigurationError("Set LLM_API_URL and LLM_MODEL to enable the importance filter.")

        x_token = _env("X_BEARER_TOKEN")
        x_accounts = tuple(dict.fromkeys(
            handle.strip().lower().lstrip("@")
            for handle in _env("X_ACCOUNTS").split(",") if handle.strip()
        ))
        if any(handle not in SOCIAL_ACCOUNTS for handle in x_accounts):
            raise ConfigurationError("X_ACCOUNTS contains a handle outside the social watchlist.")
        if x_token and not x_accounts:
            x_accounts = tuple(SOCIAL_ACCOUNTS)

        return cls(
            **shared,
            sec_user_agent=sec_user_agent,
            finnhub_api_key=_env("FINNHUB_API_KEY"),
            earnings_schedule_path=_path("EARNINGS_SCHEDULE_PATH", "earnings_schedule.json"),
            bridges=_bridges(),
            x_bearer_token=x_token,
            x_accounts=x_accounts,
            llm_filter_enabled=llm_enabled,
            llm_api_url=llm_url,
            llm_api_key=llm_key,
            llm_model=llm_model,
            poll_seconds=_integer("POLL_INTERVAL_SECONDS", 180, 30, 86400),
            news_max_age_minutes=_integer("NEWS_MAX_AGE_MINUTES", 360, 5, 1440),
            fetch_workers=_integer("FETCH_WORKERS", 12, 1, 16),
        )


def _valid_token(value: str) -> bool:
    return bool(re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,}", value))
