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

from config import CHANNELS, ConfigurationError
from state import AlertState, NtfyLimitError, TelegramLimitError, WhatsAppLimitError

if TYPE_CHECKING:
    from config import Settings
    from models import Alert


LOG = logging.getLogger("phone-alerts")
NTFY_HEADLINE_MAX_CHARS = 180
NTFY_BODY_MAX_CHARS = 360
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


def _ntfy_tags(alert: Alert) -> str:
    if alert.urgency.upper() == "CRITICAL":
        return "rotating_light"
    return _NTFY_CATEGORY_TAGS.get(alert.category.upper(), "zap")


def _ntfy_title(alert: Alert) -> str:
    return _one_line(f"{alert.entity} · {alert.category}", 180)


_NTFY_URL_RE = re.compile(r"(?i)\b(?:https?://|www\.)\S+")
_NTFY_SPEAKER_PREFIX_RE = re.compile(r"^@[A-Za-z0-9_]{1,15}:\s*")
_NTFY_HN_PREFIX_RE = re.compile(r"(?i)^hacker\s+news(?:\s*\(\d+\s+points?\))?\.?\s*")
_NTFY_WP_TAIL_RE = re.compile(r"(?i)\bthe\s+post\b.*?\bappeared\s+first\s+on\b.*$")
_NTFY_TRAILING_NOISE_RE = re.compile(
    r"(?i)(?:\s*(?:\[\.{3}\]|\[…\]|\b(?:read\s+more|continue\s+reading|more)\s*(?:\.{3}|…)))+\s*$"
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


def _clean_ntfy_headline(value: str) -> str:
    cleaned = _NTFY_URL_RE.sub("", value or "")
    cleaned = _NTFY_TRAILING_NOISE_RE.sub("", cleaned)
    return " ".join(cleaned.split())


def _clean_ntfy_summary(value: str) -> str:
    cleaned = _NTFY_URL_RE.sub("", value or "")
    cleaned = _NTFY_WP_TAIL_RE.sub("", cleaned)
    cleaned = _NTFY_HN_PREFIX_RE.sub("", cleaned)
    cleaned = _NTFY_TRAILING_NOISE_RE.sub("", cleaned)
    return " ".join(cleaned.split()).strip(" -–—|")


def _split_sentences(text: str) -> list[str]:
    normalized = " ".join((text or "").split())
    if not normalized:
        return []
    sentences: list[str] = []
    start = 0
    for match in re.finditer(r"[.!?](?=\s|$)", normalized):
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
            last_token = segment.rsplit(None, 1)[-1].lstrip("\"'([“‘").casefold()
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


def _ntfy_body(alert: Alert) -> str:
    headline = _clean_ntfy_headline(alert.title) or f"{alert.entity} {alert.category} update"
    headline = _trim_at_boundary(headline, NTFY_HEADLINE_MAX_CHARS)

    raw_summary = getattr(alert, "summary", "") or ""
    detail = _clean_ntfy_summary(raw_summary)
    if not detail:
        return headline

    detail = _strip_repeated_headline_prefix(headline, detail)
    if not detail:
        return headline

    headline_words = _ntfy_content_words(headline)
    sentences = _split_sentences(detail)
    if len(sentences) >= 2 and _detail_overlap(headline_words, sentences[0]) >= 0.70:
        sentences = sentences[1:]
    if sentences:
        detail = " ".join(sentences[:2])

    if len(detail) < 25 or _detail_overlap(headline_words, detail) >= 0.70:
        return headline

    remaining = NTFY_BODY_MAX_CHARS - len(headline) - 1
    if remaining < 25:
        return headline
    trimmed_detail = _trim_at_boundary(detail, remaining)
    if len(trimmed_detail) < 25:
        return headline
    return f"{headline}\n{trimmed_detail}"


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
        try:
            url = _source_url(alert.url)
            encoded_title = Header(_ntfy_title(alert), "utf-8").encode(linesep=" ")
            encoded_title.encode("ascii")
            headers = {
                "Content-Type": "text/plain; charset=utf-8",
                "X-Title": encoded_title,
                "X-Priority": "5" if is_critical else "4",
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
