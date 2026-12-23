"""Replay real past alerts through the desk check, to see whether it would send or drop each. Sends nothing."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import bot
import desk
import editor
import sources
from models import Candidate

# Sent on 22-23 December 2026: time sent (UTC), wanted outcome, source, entity, category, headline, link, X role.
ALERTS = [
    ("2026-12-22T18:12", "drop", "scanx.trade", "Marksans Pharma", "Earnings", "Marksans Pharma Q2FY27 revenue hits a record ₹940 crore as EBITDA jumps 48%", "", ""),
    ("2026-12-22T19:12", "keep", "FinanceFeeds", "SanDisk", "Markets", "SanDisk shares fall 7.5% to $84.95 following US passage of AI chip export bill", "https://financefeeds.com/sndk-stock-drops-7-5-to-84-95-as-memory-names-join-the-chip-export-sell-off/", ""),
    ("2026-12-22T20:12", "keep", "The Next Web", "OpenAI", "AI", "OpenAI adds GPT-6.3 Astra and rebuilt financial search to ChatGPT for Financial Services", "https://thenextweb.com/news/openai-chatgpt-financial-services-gpt-6-3-astra-search-update", ""),
    ("2026-12-22T21:12", "drop", "Reuters", "SpaceX", "Big Tech", "SpaceX lands Starship spacecraft, completing first-ever full recovery of both rocket stages", "", ""),
    ("2026-12-22T22:12", "keep", "Yahoo Finance", "Nvidia", "Markets", "S&P cuts Nvidia's credit rating as shares fall 4%", "https://finance.yahoo.com/markets/article/nvidia-stock-extends-losses-as-sp-cuts-chip-giants-credit-rating-175130150.html", ""),
    ("2026-12-22T23:12", "drop", "Highland County Press", "Google", "Regulation", "Google agrees to let schools opt out of AI features in billion-dollar FTC settlement", "https://highlandcountypress.com/google-allow-schools-opt-out-its-ai-features-billion-dollar-ftc-settlement", ""),
    ("2026-12-23T01:12", "either", "Crypto Briefing", "Moonshot AI", "Benchmark", "Kimi K3.2 Flash (Max) takes number one among open-weight models on Arena's WebDev leaderboard", "https://cryptobriefing.com/kimi-k3-2-flash-tops-code-arena/", ""),
    ("2026-12-23T02:12", "keep", "X @MistralAI", "Mistral", "Limits", "Mistral launches $74.99 monthly Vibe Max plan with 5x usage of Pro tier", "", "official"),
    ("2026-12-23T03:12", "either", "X @kimmonismus", "Anthropic", "Leak", "Leak: METR report reveals unreleased Anthropic Model 7 and Model 8 stronger than Opus 5.6", "", "tracker"),
    ("2026-12-23T04:12", "drop", "EE Times Asia", "SK Hynix", "Memory", "SK Hynix drops $45 billion US NAND fab plan amid market and trade uncertainty", "https://www.eetasia.com/sk-hynix-drops-45b-us-nand-fab-plan-amid-market-and-trade-uncertainty/", ""),
    ("2026-12-23T05:12", "either", "Forkast", "OpenAI", "AI", "OpenAI mandates safety approvals for inference jobs and reports 41 frontier model output pauses", "https://forkast.news/openai-widens-safety-case-gate-and-reports-at-least-41-output-pauses/", ""),
    ("2026-12-23T06:12", "drop", "Live Chennai", "OpenAI", "Limits", "OpenAI doubles ChatGPT Pro Work and Codex usage limits for Pro 100 and Pro 500 plans", "https://www.livechennai.com/detailnews.asp?catid=105&newsid=84461&nav=n", ""),
    ("2026-12-23T07:12", "drop", "Techmeme", "Ivanti", "Security", "Ivanti takes cloud-hosted ITSM platform offline after AI-powered attack", "https://www.techmeme.com/261222/p55", ""),
    ("2026-12-23T08:12", "either", "Notebookcheck", "Anthropic", "AI", "Anthropic drops guaranteed JSON outputs for Claude 5.6 and bills for failed replies", "https://www.notebookcheck.net/Anthropic-announces-Claude-5-6-kills-guaranteed-JSON-outputs-and-bills-you-when-it-fails.1485918.0.html", ""),
    ("2026-12-23T10:12", "drop", "Thurrott", "Google", "AI", "Google launches Antigravity app on Android, iPhone, and iPad", "https://www.thurrott.com/a-i/google-gemini-a-i/345205/google-antigravity-comes-to-android-iphone-and-ipad", ""),
]


def main() -> None:
    config = editor.EditorConfig.from_env()
    wrong = 0
    for start in range(0, len(ALERTS), 4):
        for sent_at, group in _by_time(ALERTS[start:start + 4]):
            picks = []
            for _at, _want, source, entity, category, headline, url, role in group:
                item = Candidate(
                    title=headline.removeprefix("Leak: "), url=url or "https://example.com/story", source=source, published_at=sent_at - timedelta(hours=1),
                    kind="social" if role else "news", role=role, entity=entity)
                picks.append(editor.Pick(item, 8, entity, category, headline.removeprefix("Leak: "), "", False))
            kept, dropped, judge = desk.check(
                picks, [], [], config, sent_at, search=sources.search_news, read=bot._desk_article, seconds_left=120.0)
            for row in group:
                final = next((p for p in kept if p.candidate.title == row[5].removeprefix("Leak: ")), None)
                got = "keep" if final else "drop"
                reason = next((why for story, why in dropped if story.candidate.title == row[5].removeprefix("Leak: ")), "")
                ok = row[1] in (got, "either")
                wrong += not ok
                print(f"{'ok   ' if ok else 'WRONG'} {got} (wanted {row[1]}) [{judge or 'rules'}] {row[5]} {('-> ' + reason) if reason else ''}")
                if final:
                    print(f"        {final.category}: {final.headline} || {final.why}")
            time.sleep(2)
    print(f"Desk replay: {len(ALERTS) - wrong}/{len(ALERTS)} as wanted")


def _by_time(rows: list) -> list:
    """Each batch shares one clock, the latest send time in it, so a batch costs one model request."""
    latest = max(datetime.fromisoformat(row[0]) for row in rows).replace(tzinfo=timezone.utc)
    return [(latest, rows)]


if __name__ == "__main__":
    main()
