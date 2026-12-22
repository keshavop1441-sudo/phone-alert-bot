"""Temporary: compare free models on one real batch. Sends nothing, prints no key."""
import json, os, re, tempfile, time
from datetime import datetime, timedelta, timezone
from pathlib import Path
import requests
import bot, editor as e
from config import Settings
from models import Candidate
cfg = e.EditorConfig.from_env()
H = {"x-goog-api-key": cfg.token}
ids = [m for m in requests.get(f"{e.GEMINI_BASE}/models", params={"pageSize": 1000}, headers=H, timeout=20).json().get("models", [])]
for m in ids:
    if "generateContent" in m.get("supportedGenerationMethods", []):
        print("MODEL", m["name"], m.get("inputTokenLimit"), m.get("outputTokenLimit"))
now = datetime.now(timezone.utc)
recs, ok, total = bot.collect(Settings.from_env(mode="once", dry_run=True), now, dry_run=True)
C = [r for r in recs if isinstance(r, Candidate) and r.url]
with tempfile.TemporaryDirectory() as d:
    mem = e.NewsMemory(Path(d) / "s")
    mem.mark_screened([k for c in C if c.published_at and c.published_at < now - timedelta(hours=3) for k in e.candidate_keys(c)], now)
    cor, fus = {}, {}
    items = e.fresh_candidates(C, mem, now, 12, possible_updates={}, recent_hours=3, corroboration=cor, fused_summaries=fus)
    mem.db.close()
user = e.build_user_prompt(items, [], now, {}, corroboration=cor, fused_summaries=fus)
print("ITEMS", len(items), "chars", len(user) + len(e.SYSTEM_PROMPT))
names = [m["name"].split("/", 1)[1] for m in ids if "generateContent" in m.get("supportedGenerationMethods", [])]
want = [n for n in names if re.fullmatch(r"gemma-4-.*|gemini-4-.*|gemini-3\.\d-flash-lite", n) and not re.search("tts|live|image|audio|transcribe", n)]
for n in want:
    for think in (True, False):
        gc = {"temperature": 0.1, "maxOutputTokens": 8192, "responseMimeType": "application/json"}
        if think: gc["thinkingConfig"] = {"thinkingLevel": "low"}
        t = time.time()
        try:
            r = requests.post(f"{e.GEMINI_BASE}/models/{n}:generateContent", headers=H, timeout=100, json={
                "systemInstruction": {"parts": [{"text": e.SYSTEM_PROMPT}]}, "contents": [{"role": "user", "parts": [{"text": user}]}], "generationConfig": gc})
        except requests.RequestException as x:
            print("RESULT", n, "think" if think else "plain", type(x).__name__, round(time.time() - t, 1)); continue
        note = ""
        if r.status_code != 200:
            note = e._quota_names(r) if r.status_code == 429 else re.sub(r"[^\w .,:'-]", " ", str(r.json().get("error", {}).get("message", "")))[:200]
        print("RESULT", n, "think" if think else "plain", r.status_code, round(time.time() - t, 1), note)
        if r.status_code == 200:
            b = r.json(); print("  usage", {k: v for k, v in b.get("usageMetadata", {}).items() if isinstance(v, int)})
            try:
                txt = "".join(p.get("text", "") for p in b["candidates"][0]["content"]["parts"] if not p.get("thought"))
                for p in e.parse_json(txt).get("picks", []):
                    i = int(str(p.get("id"))[1:]) - 1
                    print("   ", p.get("score"), p.get("category"), "|", p.get("headline"), "| WHY", str(p.get("why"))[:200], "| SRC", items[i].source[:20], items[i].title[:90])
            except Exception as x: print("  unreadable", type(x).__name__)
            break
        if r.status_code != 400: break
