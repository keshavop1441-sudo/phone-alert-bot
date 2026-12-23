# Phone Alert Bot

This Python bot sends high-signal technology and market news to Telegram and, during an open reply window, to WhatsApp. It can also send critical alerts to ntfy at maximum priority. It runs from a terminal or service and stores its deduplication history in SQLite.

## How stories are chosen (the news editor)

Every poll, `editor.py` takes the fresh headlines from all sources and decides which few deserve a phone alert:

1. **Skip what it has already seen.** It remembers the real headline of every alert it sent for 14 days, and every headline it has already judged for 4 days. Rewrites of a sent story by another outlet are dropped before any scoring.
2. **Judge importance.** With a free Gemini API key in the `LLM_API_KEY` secret, a Gemini Flash model scores each headline 1–10 against a strict "important, concrete, tech or finance" bar and sees the list of alerts already sent. It drops previews, opinion, interviews, market chatter and rumours, picks one item per event, and only lets a repeat through as an `Update:` with a materially new fact. Without a key, or while the model is down, a strict built-in scorer sends only clear-cut big news (score 9+), at most one alert per company a day.
3. **Send a real update every hour.** Score 8+ with the model, at most 3 an hour. Once 13 alerts have gone out in 24 hours, an hour carries one ordinary story and a second only when it scores 9+ or four or more outlets carry it. If that hour is still empty, the editor sends one unused concrete story from the last 12 hours, including a story the model already saw and skipped. Junk, repeats, opinion, and minor launches stay out. The built-in scorer still sends only clear-cut big news, at most 3 a day. A 10 (a Fed decision, a CPI print, a flagship model launch) goes out at top priority even when the day is full.

The phone line is one sentence of what happened plus a short reason it matters, e.g. `Samsung · DEAL — Samsung agrees to buy Modexus for $14.5B. Pushes the memory-chip maker into AI data-center cooling.`

**Free Gemini key.** Open [Google AI Studio](https://aistudio.google.com/app/apikey), create an API key in a project **without billing** (the key page shows the project's tier as "Free"), then add it as the repository secret `LLM_API_KEY` (GitHub → Settings → Secrets and variables → Actions → New repository secret). Free-tier requests may be used by Google to improve its products. The bot makes one request per poll, well inside the free limits.

**Backup models (optional, free, off until a key exists).** When every full Gemini model fails, the editor asks these before Gemini's small model. *OpenRouter:* create a key at [openrouter.ai/keys](https://openrouter.ai/keys) without adding credits, allow free endpoints under Settings → Privacy, and save it as the secret `OPENROUTER_API_KEY` (50 requests a day; only `:free` models are ever used). *Cloudflare Workers AI:* create an API token from the "Workers AI" template, then save `CLOUDFLARE_AI_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` (10,000 free neurons a day).

**Half-hourly checks.** `scheduler/wrangler.jsonc` asks for a run at :11 and :41. When the hour has already sent an alert and nothing urgent is new, the :41 run asks no model and leaves its headlines for the next full run.

Optional repository variables: `EDITOR_MIN_SCORE` (default 8), `EDITOR_MAX_PER_RUN` (3), `EDITOR_MAX_PER_DAY` (12), `EDITOR_MODELS` (comma-separated model ids; by default the newest listed Gemini Flash model, then `gemini-flash-latest`), `LLM_API_URL` (leave unset for Gemini, called through Google's native endpoint so new `AQ.` keys work; or any OpenAI-compatible chat-completions URL such as Groq), and `EDITOR_ENABLED=false` to return to the original rule pipeline. Each run's GitHub summary lists what the editor judged and picked.

## 1. Set up Python and the project

1. Extract the ZIP. Open the extracted `phone-alert-bot` folder in File Explorer. You should see `bot.py` and `requirements.txt`.
2. Click the File Explorer address bar, type `powershell`, and press Enter. Run the following commands in that window. The bot needs Python 3.12 or later.

   ```powershell
   py --version
   py -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   if (-not (Test-Path -LiteralPath '.env')) { Copy-Item .env.example .env }
   notepad .env
   ```

   If you are upgrading from an earlier copy, keep your existing `.env` and database. Bring them into the new folder before adding the new settings.

   On macOS or Linux, open a terminal in the project folder and run `python3 -m venv .venv`, then `.venv/bin/python -m pip install -r requirements.txt` and `test -f .env || cp .env.example .env`. Open `.env` in a text editor. Substitute `.venv/bin/python` for the Windows Python path in the following commands. [Python downloads](https://www.python.org/downloads/)

## 2. Connect and test your phone

### ntfy (recommended, zero signup)

1. Install the free **ntfy** app on Android or iOS. Generate a long random topic name in PowerShell with `'alerts-' + [guid]::NewGuid().ToString('N').Substring(0, 24)` and subscribe to that topic in the app. Treat this topic name like an unlisted link; anyone who knows it can read or publish to it. For ACL-protected self-hosted or supporter topics, also set `NTFY_TOKEN`. [ntfy configuration and access control](https://docs.ntfy.sh/config/#access-control)
2. In `.env`, set `NOTIFICATION_CHANNELS=ntfy`, `NTFY_URL=https://ntfy.sh/<your-topic>`, and `NTFY_MIN_URGENCY=high` (receives both `HIGH` and `CRITICAL` alerts including earnings reminders and AI releases; set `critical` for `CRITICAL`-only).
3. Lock your phone and run `.\.venv\Scripts\python.exe bot.py --test`. `CRITICAL` alerts use priority `5` and `HIGH` alerts use priority `4`. Each push uses a compact entity-first title (`Entity · Category`) and a plain-English headline + detail body with decoded direct article links via `X-Click`. Set optional `QUIET_HOURS_UTC` (e.g. `18:00-02:00` in 24-hour UTC, wrap-around midnight supported) to downgrade non-critical (`HIGH`) alerts to silent priority `2` during sleep hours while `CRITICAL` alerts still ring at priority `5`. Confirm the alert rings on your phone. [ntfy message priority](https://docs.ntfy.sh/publish/#message-priority)

#### Alerts clear themselves

ntfy alerts no longer pile up in the app. Each alert carries its own sequence ID and a **Done** button: one tap makes the phone delete that alert from the notification drawer and from the ntfy app. On every run (`bot.py --once`, the hosted poll included) the bot also deletes its own alerts older than `NTFY_DELETE_AFTER_HOURS` (default `24`; `0` turns this off), at most `NTFY_DELETE_MAX_PER_RUN` per run (default `20`). A dry run only reports how many are due and deletes nothing. Each delete counts toward ntfy.sh's daily message limit and uses the same send budget as alerts; a failed delete is retried next run and never stops the poll. This needs the ntfy Android app 1.22.2 or newer (iOS ignores deletes). Alerts sent before this feature have no sequence ID and are not removed automatically. Set the two values as repository **Variables** to change them for the hosted poll.

### WhatsApp (optional)

WhatsApp delivery uses a Meta Cloud API test sender. A Facebook or managed Meta account is needed to create the sender. Your existing personal WhatsApp can receive the messages. Meta provides test resources separately from production billing. [Meta Cloud API setup](https://developers.facebook.com/documentation/business-messaging/whatsapp/get-started) · [Meta test resources](https://developers.facebook.com/documentation/business-messaging/whatsapp/about-the-platform#test-resources)

1. Open the [Meta App Dashboard](https://developers.facebook.com/apps). Click **Create App**, enter a name and email, and select **Connect with customers through WhatsApp**. Select your business portfolio or create one, then click **Create app**.
2. In the app, open **WhatsApp → API Setup**. If you see **Start using the API** in Quickstart, click it. Under **From**, select the test number Meta provides. Copy its **Phone number ID** and the **WhatsApp Business Account ID** associated with the test sender. Under **To**, add your personal number with the country code and complete the verification Meta requests.
3. Click **Generate access token** and keep the token in your private `.env`. With the **test sender** selected, click **Send message** in Meta's dashboard. Open that message on your phone and reply **Start alerts**. This opens the window for the bot's alert text. [Meta Cloud API setup](https://developers.facebook.com/documentation/business-messaging/whatsapp/get-started)
4. In `.env`, set `NOTIFICATION_CHANNELS=whatsapp`. Set `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, and `WHATSAPP_TEST_WABA_ID` from step 2 and step 3. Set both `WHATSAPP_TO` and `WHATSAPP_ALLOWED_TO` to the verified recipient's full number, starting with `+` and including the country code. Leave `WHATSAPP_MESSAGING_ACCOUNT_ID` blank. The token needs permission to read the test account's phone numbers and to send from the selected sender. [Meta phone-number management](https://developers.facebook.com/documentation/business-messaging/whatsapp/business-phone-numbers/phone-numbers#filter-phone-numbers)
5. Run the check to verify the sender without sending anything. With the WhatsApp reply window open, run the second command and look for the phone's test alert. Acceptance in the terminal means Meta accepted the API request. Check WhatsApp itself to confirm receipt and sound.

   ```powershell
   .\.venv\Scripts\python.exe bot.py --whatsapp-check
   .\.venv\Scripts\python.exe bot.py --test
   ```

**Send safeguards.** The bot accepts one configured recipient and checks that Meta lists the sender as a test number before sending. If Meta's sandbox filtering is unavailable for the app or the sender check fails, delivery stops. For each sender, live alerts and test messages share a minimum of 60 seconds between attempt reservations and a cap of 20 accepted or uncertain sends over a rolling 24 hours. Keep the SQLite database when moving the bot so its limits persist.

**Delivery window.** The bot sends service text during the 24 hours after your last message to the sender. Reply again to reopen the window. Meta requires templates for unattended sends outside that window and may charge for their delivery. The bot's WhatsApp channel only supports service text. The API Setup token expires quickly. [WhatsApp delivery window](https://developers.facebook.com/documentation/business-messaging/whatsapp/messages/send-messages#customer-service-windows) · [Meta access tokens](https://developers.facebook.com/documentation/business-messaging/whatsapp/access-tokens)

### Telegram

1. In Telegram, open the official [@BotFather](https://t.me/BotFather). Tap **Start**, send `/newbot`, and follow its prompts for a display name and a username ending in `bot`.
2. Copy BotFather's token. In `.env`, paste it after `TELEGRAM_BOT_TOKEN=` and save. Keep the token in `.env` or a GitHub Actions secret.
3. In Telegram, open the link BotFather gives you to your new bot. Tap **Start**, then send `hello`.
4. In PowerShell, run the following command. Copy the printed line beginning with `TELEGRAM_CHAT_ID=` over the corresponding line in `.env` and save. If several IDs appear, use a freshly created bot for your private chat or identify your own ID before proceeding. [Telegram bot setup](https://core.telegram.org/bots/tutorial) · [Telegram getUpdates](https://core.telegram.org/bots/api#getupdates)

   ```powershell
   .\.venv\Scripts\python.exe bot.py --telegram-chat-id
   ```

5. Unmute the Telegram bot chat and allow Telegram notifications in your phone settings. Lock your phone, then run this command. Check the lock screen and listen for the notification. A successful terminal result confirms Telegram accepted the message. The phone confirms how it was displayed and whether it made a sound.

   ```powershell
   .\.venv\Scripts\python.exe bot.py --test
   ```

**Alerts don't pile up.** Every Telegram alert has a **✓ Done** button. Tap it once you have read the alert; the next run deletes it (and any other parts of the same alert). Alerts you never tap are deleted after `TELEGRAM_DELETE_AFTER_HOURS` (default 24; `0` keeps them; at most 47, because Telegram only lets bots delete their own messages for 48 hours). Cleanup uses `getUpdates`, so don't set a webhook on this bot.

### Verify the feeds and start a poll

Check the feeds and then run a live poll when ready. A dry run showing zero matches means there was no eligible fresh headline in that run. It sends zero notifications and creates no state database.

```powershell
.\.venv\Scripts\python.exe bot.py --once --dry-run --verbose
.\.venv\Scripts\python.exe bot.py --once
```

## 3. Enable the sources you want

### SEC filings, enforcement, and corporate announcements

Add your name and actual contact email after `SEC_USER_AGENT=` in `.env`, separated by a space. The bot uses this header with EDGAR and SEC feeds. It checks Form 8-K, selected Form 6-K filings for foreign issuers, SEC enforcement feeds, and headlines about governance, dividends, results and export controls. If the SEC blocks a specific feed, its other feeds keep running. [SEC fair access and User-Agent guidance](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data)

The built-in feeds also include official AI release notes and blogs, selected GitHub release feeds, Hugging Face model listings from official organizations and targeted Google News queries across the watchlist. Official Fed, BLS, and BEA releases supply rate and inflation readings with their changes when available. The bot links to the original item when the feed exposes it. Google News items may link through Google's news redirect.

Dedicated policy monitoring covers enacted or officially ordered restrictions on AI deployment, AI chip exports, and large data-center buildouts or grid access. Official OpenAI and Claude status APIs supply alerts for active major or critical incidents.

### Independent hosted timer

The optional Cloudflare Workers Free timer in `scheduler/` calls the existing private GitHub workflow. It checks recent runs, cancels an unfinished run older than 20 minutes, and then dispatches. It has no public HTTP route. A repository-scoped GitHub token with Actions write access is supplied as the Worker secret `GITHUB_ACTIONS_TOKEN`.

The Worker starts the hourly poll at minute 28 UTC, so the update lands around the top of the next India hour, and adds a catch-up poll at minute 58 from 14:00 to 19:59 UTC on weekdays. The maximum 31-day calendar has 882 timer slots. At the two-minute external job limit, they reserve 1,764 standard Linux minutes. Review total account usage if other private repositories also use Actions.

After the Worker produces a successful hosted poll, set the repository variable `EXTERNAL_POLL_ENABLED=true` to skip GitHub's hosted cron jobs. Set the variable to `false` to resume native hosted scheduling.

### Earnings reminders

The bot checks the Nvidia and Meta investor relations event feeds automatically and uses their calendar files to time earnings call reminders when a call is posted. Put an existing Finnhub API key after `FINNHUB_API_KEY=` to retrieve scheduled dates and market-session labels for more tickers. Before-open, after-close, and during-hours labels remain date-only entries for reminder purposes. The bot watches for results and guidance through headlines and relevant SEC filings. [Nvidia investor events](https://investor.nvidia.com/events-and-presentations/events-and-presentations/default.aspx) · [Meta investor events](https://investor.atmeta.com/investor-events/default.aspx) · [Finnhub earnings calendar](https://finnhub.io/docs/api/earnings-calendar)

For a timestamp published by investor relations, create `earnings_schedule.json` beside `bot.py`. Use this historical example as a format reference and enter a future issuer-confirmed time to schedule a reminder. The timestamp includes the UTC offset. Enter `"event_type": "call"` if you have the webcast or call time. Use `"release"` for the results release, which may happen at a different time. [Nvidia example announcement](https://investor.nvidia.com/news/press-release-details/2026/NVIDIA-Sets-Conference-Call-for-Third-Quarter-Financial-Results/default.aspx)

```json
{
  "events": [
    {
      "ticker": "NVDA",
      "starts_at": "2026-11-17T16:20:00-05:00",
      "event_type": "release",
      "period": "FY27 Q3",
      "url": "https://investor.nvidia.com/news/press-release-details/2026/NVIDIA-Sets-Conference-Call-for-Third-Quarter-Financial-Results/default.aspx"
    }
  ]
}
```

### X and Truth Social posts

The bot reads about 55 X accounts directly at `$0` (`X_TIMELINES` in `config.py`): AI lab and product accounts, named lab staff, independent benchmarks, release and leak trackers, and chip and market analysts. It uses FxTwitter's public API first and retries it in rounds, then falls back to X's own embed feed, most important accounts first. Both are unofficial and can fail; each hourly poll looks back 12 hours, so a short outage delays posts instead of losing them. Replies, reposts and posts under each account's likes floor are dropped, and the editor sees who is speaking so an unconfirmed leak is labelled `Leak:`. When X stays unreadable, twelve key accounts are read from Bluesky's open API instead: five are the owner's own account there, and seven are unofficial copies, which are labelled as copies and never treated as the company speaking (`BLUESKY_BACKUPS` in `config.py`).

Built-in `$0` X and Truth Social monitoring uses Google News RSS queries for tracked accounts. A targeted search covers changes to AI tool quotas and usage limits. For Antigravity and Codex, NextReset discovers announcement links, including a reset that is scheduled but not yet landed, and FxTwitter supplies the public post text. An official developer post that a usage reset is scheduled or has landed is sent even when the wording is casual. These alerts link to the original post.

If you also want direct first-party social polling:

1. In an RSS bridge you already have access to, such as RSSHub, RSS.app, or a compatible Nitter instance, obtain an RSS or Atom feed for each account. Use a separate feed per account. The original post URL and timestamp must be present in the item. A broken, delayed, or paywalled bridge can leave gaps. [RSSHub route documentation](https://docs.rsshub.app/routes/social-media)
2. In `.env`, replace `BRIDGE_FEEDS_JSON=[]` with a one-line JSON array enclosed in single quotes. Each object has `platform`, `account`, and `url`. Use `x` or `truth` as the platform, the handle without the `@`, and the working feed URL as `url`. Input the feed URL supplied by your bridge. The bot validates the post link against the configured account.
3. Use these X handles as needed.
   - OpenAI and Google developer updates use `OpenAIDevs`, `OpenAI`, `GoogleAIStudio`, `GoogleDeepMind`, and `OfficialLoganK`.
   - Other lab accounts include `AnthropicAI`, `deepseek_ai`, `Alibaba_Qwen`, and `Kimi_Moonshot`.
   - Trump uses `realDonaldTrump` on both X and Truth Social.
4. If you already have X API access, you can set `X_BEARER_TOKEN` for the official recent-search adapter. Set `X_ACCOUNTS` to a comma-separated subset or leave it empty for the full X watchlist. Availability and charges depend on your existing X access. Truth Social uses its RSS bridge. [X recent search API](https://docs.x.com/x-api/posts/recent-search)

### Optional ntfy backup

1. Install the ntfy app on your phone. For an anonymous topic on ntfy.sh, generate a long random topic name in PowerShell with `[guid]::NewGuid().ToString('N')`. Treat this topic like an unlisted link. Anyone who obtains the name can read or write to the topic. For access-controlled delivery, use an existing ACL-protected ntfy topic and set its publishing token as `NTFY_TOKEN`. [ntfy configuration and access control](https://docs.ntfy.sh/config/#access-control)
2. In the app, subscribe to the topic you generated or the existing private topic. In `.env`, set `NTFY_URL` to the complete address of that topic and set `NOTIFICATION_CHANNELS=telegram,ntfy`. You can use `ntfy` by itself for critical alerts only.
3. Run `bot.py --test` using the same Python as above. Verify both apps on the phone. ntfy sends at priority 5. The phone's notification settings, OS permissions and Do Not Disturb mode govern the sound. [ntfy message priority](https://docs.ntfy.sh/publish/#message-priority)

### Optional importance score (original rule pipeline only)

This applies only with `EDITOR_ENABLED=false`; the news editor above uses `LLM_API_KEY` on its own. Leave `LLM_FILTER_ENABLED=false` for rules-only operation. To use an existing OpenAI-compatible scoring endpoint, set it to `true`, set `LLM_API_URL` to the full chat-completions URL, set `LLM_MODEL`, and set `LLM_API_KEY` if the endpoint requires one. The scorer receives the alert headline, entity, and category. It retains scores of 8–10 and skips candidates it cannot score. Scheduled reminders bypass scoring. Costs depend on the endpoint you configure.

## 4. Keep it running with your laptop shut

Choose an always-on Linux machine. It can be a spare PC, a NAS that runs Linux services, or a cloud VM you already have. Oracle's OCI Always Free VM is one cloud option where eligible capacity exists. Its sign-up can require card verification, and Oracle can reclaim idle instances. Free VM capacity and 24/7 uptime are conditional. The setup below starts once you have SSH access to a Linux host. [Oracle free-tier FAQ](https://www.oracle.com/cloud/free/faq/) · [Always Free compute](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm) · [Oracle first Linux instance](https://docs.oracle.com/en-us/iaas/Content/Compute/tutorials/first-linux-instance/overview.htm)

If you already have an OCI Free Tier account and choose to use it, open your home region. Go to **Compute → Instances → Create instance**. Choose an **Always Free Eligible** Ubuntu 24.04 image and an eligible shape such as `VM.Standard.A1.Flex` with 1 OCPU and 6 GB RAM, if shown within your available allocation. Use a VCN with internet connectivity and an eligible boot volume within your free storage allowance. Use key-based SSH. If connecting directly over a public address, allow port 22 only from your own administrative IP. The bot uses outbound HTTPS and needs no public application port. Follow Oracle's walkthrough to save your key and connect after the VM is running. [Create an OCI instance](https://docs.oracle.com/en-us/iaas/Content/Compute/Tasks/launchinginstance.htm) · [Oracle tutorial and SSH instructions](https://docs.oracle.com/en-us/iaas/Content/Compute/tutorials/first-linux-instance/overview.htm)

### Option A. Continuous polling every 180 seconds (default `POLL_INTERVAL_SECONDS=180`)

1. On the Linux host, install Python 3.12 or later and the corresponding venv support. For Ubuntu 24.04, use `sudo apt-get update` and `sudo apt-get install -y python3 python3-venv unzip`.
2. Upload the ZIP to your Linux user's home directory with your SSH client's upload function or `scp`. Extract it so `~/phone-alert-bot/bot.py` exists. Recreate `.env` using the settings you tested, and use a separate transfer for `earnings_schedule.json` if you have one. Use the Linux terminal to prepare and verify the installation.

   ```bash
   cd ~/phone-alert-bot
   python3 -m venv .venv
   .venv/bin/python -m pip install -r requirements.txt
   chmod 600 .env
   .venv/bin/python bot.py --test
   .venv/bin/python bot.py --once --dry-run
   ```

3. Create a systemd user service. Run these lines in the Linux terminal as the user who owns the project folder.

   ```bash
   mkdir -p ~/.config/systemd/user
   cat > ~/.config/systemd/user/phone-alert-bot.service <<'EOF'
   [Unit]
   Description=Phone Alert Bot

   [Service]
   WorkingDirectory=%h/phone-alert-bot
   ExecStart=%h/phone-alert-bot/.venv/bin/python %h/phone-alert-bot/bot.py --loop
   Restart=on-failure
   RestartSec=10
   UMask=0077

   [Install]
   WantedBy=default.target
   EOF
   sudo loginctl enable-linger "$(whoami)"
   systemctl --user daemon-reload
   systemctl --user enable --now phone-alert-bot.service
   systemctl --user status phone-alert-bot.service
   ```

4. See recent output with `journalctl --user -u phone-alert-bot.service -n 50`. Once the service is active, you can disconnect and shut the laptop. Restart after settings changes with `systemctl --user restart phone-alert-bot.service`.

### Option B. Free GitHub Actions schedule (no credit card, laptop off)

The workflow at `.github/workflows/alerts.yml` supports **both** a `$0` GitHub-hosted private-repo schedule (`hosted_poll` on `ubuntu-latest`, using `actions/cache` for SQLite deduplication, ~1,440 runs/month inside GitHub Free's 2,000 Linux min/month hard cap) and a self-hosted Linux runner (`poll`). Note that GitHub can delay or drop cron runs. [GitHub Actions terms](https://docs.github.com/en/site-policy/github-terms/github-terms-for-additional-products-and-features#actions) · [GitHub schedule behavior](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule) · [GitHub Actions usage](https://docs.github.com/en/actions/concepts/billing-and-usage)

For `$0` GitHub-hosted laptop-off polling:
1. Push to a **Private** GitHub repository (`git init -b main`, `git add .`, `git commit`, push — `.gitignore` keeps `.env`, `.venv/`, and `*.sqlite3` private).
2. Under **Settings → Secrets and variables → Actions → Secrets**, add `NTFY_URL` (and optionally `SEC_USER_AGENT`, `FINNHUB_API_KEY`, `NTFY_TOKEN`).
3. Under **Variables**, set `NOTIFICATION_CHANNELS=ntfy`, `NTFY_MIN_URGENCY=high`, and `HOSTED_POLL_ENABLED=true` (plus optional `QUIET_HOURS_UTC` such as `18:00-02:00`, and `WATCHLIST_ENTITIES` if overriding the default watchlist, which includes Thinking Machines Lab and major AI policy shocks).

Or for a dedicated self-hosted Linux runner:

1. On GitHub, click **+ → New repository**. Name it `phone-alert-bot`, choose **Private**, and click **Create repository**. Leave the initial README and other initialization options off. On the resulting page, copy the commands under **push an existing repository from the command line**. From the extracted folder, first run the lines below. Then run GitHub's `git remote add origin ...` and `git push -u origin main` commands. Use your normal GitHub sign-in. The included `.gitignore` excludes the credentials, virtual environment, and database.

   ```powershell
   git init -b main
   git add .
   git status --short
   git commit -m "Add phone alert bot"
   ```

   If Git requests a commit identity, set it locally with `git config user.name` and `git config user.email`, supplying your chosen name and GitHub no-reply email, then retry the commit. [Git installation](https://git-scm.com/install/) · [GitHub commit email settings](https://docs.github.com/en/account-and-profile/how-tos/email-preferences/setting-your-commit-email-address)

2. In your repository, open **Settings → Secrets and variables → Actions → Secrets → New repository secret**. Add the secrets for the channels you tested. Telegram uses `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. WhatsApp uses `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_TEST_WABA_ID`, `WHATSAPP_TO`, and `WHATSAPP_ALLOWED_TO`. ntfy uses `NTFY_URL` and, for access-controlled topics, `NTFY_TOKEN`. Other optional secrets are `SEC_USER_AGENT`, `FINNHUB_API_KEY`, `BRIDGE_FEEDS_JSON`, `X_BEARER_TOKEN` and `LLM_API_KEY`. Paste the JSON value itself as the bridge secret, without the surrounding single quotes used in `.env`. Use the **Variables** tab for options such as `NOTIFICATION_CHANNELS`, `WHATSAPP_GRAPH_API_VERSION`, `X_ACCOUNTS`, `LLM_FILTER_ENABLED`, `LLM_API_URL`, and `LLM_MODEL`. If you use a public issuer calendar file, commit `earnings_schedule.json` in the project root. [GitHub Actions secrets](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets)
3. On your always-on Linux host, install `python3` and `python3-venv` for Python 3.12 or later. On GitHub, click **Settings → Actions → Runners → New self-hosted runner**. Select **Linux**, choose the host architecture, and run the generated commands on that host as a regular user. Append `--labels phone-alerts` to the generated `./config.sh` command. From the runner folder, run `sudo ./svc.sh install` and `sudo ./svc.sh start`. Refresh **Runners** and confirm that the runner is online. Use a dedicated runner and keep the repository private. [Add a runner](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/add-runners) · [Runner labels](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/apply-labels#programmatically-assign-labels) · [Run the runner as a service](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/configure-the-application)
4. Click **Actions → Phone alerts → Run workflow**. Select the default branch and leave the dry-run box checked. Open the resulting run and check **Run tests and check public feeds**.
5. Open **Settings → Secrets and variables → Actions → Variables → New repository variable**. Create `ALERTS_SCHEDULE_ENABLED` with value `true`. The workflow can now send live alerts. Choose **Run workflow** and clear the dry-run box to perform a live poll immediately. A successful live poll may result in zero alerts if no eligible news is available. Open the hosted job summary to see matches, deduplication, provider acceptance and cache verification. The shared ntfy.sh service limits daily sends to 250. GitHub can delay or drop scheduled runs.

The workflow stores its database under `${XDG_STATE_HOME:-$HOME/.local/state}/phone-alert-bot/seen_alerts.sqlite3` on the runner. Continuous mode uses `alert-state.sqlite3` beside `bot.py` by default. When switching hosts or modes, stop the old poller first and copy the database to the new state path. Keep one active deployment per notification destination.

## What to expect

| Feature | Behavior |
| --- | --- |
| Freshness | The default freshness window is six hours (`NEWS_MAX_AGE_MINUTES=360`). Major first-party company and macro releases and high-impact policy news from trusted sources can remain eligible for 24 hours after a delayed poll. Every candidate needs a publication timestamp. |
| Filtering | The news editor (top of this file) chooses what is sent. With `EDITOR_ENABLED=false`, the original rules select governance, regulatory actions, material filings, earnings and guidance, market-relevant Trump posts, and major AI releases, pricing, quotas and free-tier changes. They reject many previews, opinion pieces, stock recaps and rumors. Rule-based classification can miss unusual headlines. |
| Feed balance | News editor: at most 3 per poll and 12 a day, no minimum. Original pipeline: each destination gets up to 3 regular news alerts per poll and 8 in a rolling 24 hours. Once 4 regular alerts have gone out, the remaining daily slots go to material developments such as named launches, deals, pricing and access changes. Critical alerts and timed earnings reminders bypass these new limits. Existing per-entity caps still apply. |
| Repeat prevention | The news editor stores real headlines for 14 days and shows the last 72 hours of alerts to the model. If its memory is ever empty, it first reads back the ntfy topic's recent alerts. The original pipeline's SQLite keeps exact alert identity across runs. Common rewrites are matched for 36 hours, and identified developments such as launches reported across several categories are matched for up to 72 hours. A dispatch without confirmation is kept in state to avoid a repeat push. |
| Feed caching & speed | Direct RSS/Atom and Hugging Face feeds send conditional `If-None-Match` / `If-Modified-Since` headers backed by a 7-day SQLite cache (`feed_http_cache`) to skip unchanged `304 Not Modified` feeds. Per-process bounded caches prevent duplicate Google News URL decodes, X post enrichments, and article summary fetches within a run. |
| Plain English & quiet hours | Alerts automatically expand common finance/AI jargon into plain English and decode Google News redirects to direct publisher links. Setting `QUIET_HOURS_UTC` (`HH:MM-HH:MM`) downgrades `HIGH` alerts to silent ntfy priority `2` during that UTC window while keeping `CRITICAL` alerts at priority `5`. |
| Reminder timing | A reminder is eligible at 24 hours and 1 hour before its published timestamp. A delayed run has 45 and 30 minutes respectively to catch up. Date-only entries are counted in the log. |
| Phone verification | `--test` always makes a fresh test send. Use it after setting up the bot or changing phone notification settings. |

Run the automated checks from the project folder with `python -m unittest discover -s tests` using the installed project dependencies.
