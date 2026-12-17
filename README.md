# Autotrader

Copies XAU/USD trading signals from a Telegram channel and executes them on
MT5 with a preset lot size, using the stop loss / take profit levels from
the signal.

## Architecture

```
Telegram channel --> TelegramListener --> SignalParser --> TradingEngine --> MetaApiExecutionClient --> MT5 (via MetaApi.cloud)
```

- **TelegramListener** (`bot/telegram_listener.py`) - logs in as your Telegram
  user account (MTProto, via Telethon) and streams new messages from the
  configured channel. A user session is required because bots can't read
  channels they don't administer.
- **SignalParser** (`bot/signal_parser.py`) - regex-based extraction of
  symbol / direction / entry / SL / TP from the raw message text. Signal
  formats vary a lot between providers - you will likely need to tune the
  patterns to match your channel's exact wording. Send me a handful of real
  (redacted) sample messages and I can tighten this up.
- **TradingEngine** (`bot/engine.py`) - applies safety limits (dry-run,
  max open positions, capped lot size) and calls the broker.
- **MetaApiExecutionClient** (`bot/broker/metaapi_client.py`) - places the
  order on your real MT5 account via [MetaApi.cloud](https://metaapi.cloud),
  which runs the actual MT5 terminal on their infrastructure. **No Windows
  machine or local terminal is required for this bot.**

## Why MetaApi instead of a local MT5 terminal

MT4/MT5 terminals are Windows-only binaries with no official cross-platform
automation API. MetaApi hosts the terminal for you and exposes it over a
Python SDK, so this bot can run anywhere - your Mac, this dev container, or
a plain Linux VPS - now and later, without ever installing MT5 or Wine.

If you later decide to self-host instead (e.g. broker not supported by
MetaApi, or the cloud connection proves unreliable), set
`BROKER_BACKEND=mt5local` and run the bot on a Windows VPS next to a
local MT5 terminal - see `deploy/WINDOWS_VPS.md`. Everything else
(Telegram listener, parser, engine, watchdogs, alerts) is unaffected.

## Setup

1. `python3 -m venv .venv && source .venv/bin/activate`
2. `pip install -r requirements.txt`
3. `cp .env.example .env` and fill in:
   - `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` from https://my.telegram.org
   - `METAAPI_TOKEN` / `METAAPI_ACCOUNT_ID` - from a MetaApi.cloud account
     with your MT5 login (start with a **demo account**) linked
   - leave `TELEGRAM_CHANNEL` blank for now - see step 4

4. **First-time Telegram login + finding your channel's id.** If the
   channel has a stylized display name (e.g. "𝐕𝐈𝐏 𝐒𝐈𝐆𝐍𝐀𝐋𝐒🔰") you often
   can't tell its real `@username` from the app, and some channels don't
   have a public username at all - so run the discovery helper instead of
   guessing:
   ```
   python scripts/list_channels.py
   ```
   This is also where the **first-time login** happens: it will prompt in
   the terminal for your phone number, then a login code. Telegram sends
   the code as a message from the official "Telegram" account inside the
   app itself (Settings, or just check your chat list) - not always SMS.
   If you have two-step verification (cloud password) enabled, it'll ask
   for that too. Once logged in, it's cached in a local `autotrader.session`
   file next to the code, so you won't be prompted again.

   The script then prints every channel/group you're in with its numeric
   chat id and username (if public). Find the row matching the signal
   channel and copy whichever it shows - either `@username` or the numeric
   id both work as `TELEGRAM_CHANNEL` in `.env`.
5. Leave `DRY_RUN=true` and run:
   ```
   python -m bot.main
   ```
   Watch the logs - every real signal from the channel will be parsed and
   logged as `[DRY RUN] Would place ...` without touching your MT5 account.
6. Once parsing looks correct against real traffic, set `DRY_RUN=false` to
   go live. Start on a demo MT5 account before ever pointing this at a
   funded one.

## Tests

```
pytest
```

Covers the signal parser and lot-size logic (the parts that don't need
live credentials).

## Deploying later

Since execution goes through MetaApi rather than a local terminal, "deploy"
just means running this same Python process somewhere that stays online -
a small Linux VPS is enough. You do not need a Windows VPS unless you
switch away from MetaApi to a self-hosted terminal.

## Running 24/7 (systemd)

Use the unit file in `deploy/autotrader.service` (install instructions are
in its comments). Two things matter for reliability:

- **`Restart=always`** - however the process ends, the bot isn't trading,
  so systemd must always bring it back. `on-failure` is not enough: a clean
  Telegram disconnect used to exit with code 0 and leave the bot down
  silently.
- The listener runs a **connection watchdog**: every 60s it makes a real
  Telegram API call, because Telethon can sit on a dead connection without
  ever raising. After 3 consecutive failures the process exits non-zero and
  systemd restarts it with a fresh connection. A
  `Heartbeat: Telegram connection healthy` line is logged every ~30 minutes
  as proof of life - if journalctl shows no heartbeat for an hour, something
  is wrong.
- The same watchdog runs **catch_up() every 5 minutes**: the API round-trip
  above can succeed while the separate update stream that pushes new
  messages is dead (seen in production - green heartbeats, but no signals
  or commands delivered for hours). catch_up() actively fetches whatever
  was missed and re-dispatches it; if it keeps failing, the bot restarts.
  The stale-message guard still drops anything recovered that is older
  than 10 minutes, so late signals are never traded.
- A **broker watchdog** (`bot/health.py`) does the same for the MetaApi
  side: every 2 minutes it fetches the broker symbol's price; after 3
  consecutive failures the process exits so systemd restarts it and the
  broker connection is rebuilt. Without this the bot can look alive
  (Telegram still replies) while every order silently times out. It logs
  `Heartbeat: broker connection healthy` every ~30 minutes. The startup
  connection to MetaApi is also bounded (180s) so a degraded MetaApi can't
  leave the bot hung before it ever starts listening.

## Disclaimer

This executes real trades with real money once `DRY_RUN=false`. Test
thoroughly on a demo account first. Nothing here is financial advice, and
you are responsible for validating the parser against your channel's
actual signal format before going live.

## Telegram signal validation

The engine ignores common performance reports, completed-trade messages
and conflicting directions. It treats slash lists ending in pips as distances
from the entry midpoint. For example, a gold BUY at 4000 with
`TP 100/200 PIPS` yields 4010 and 4020 using 0.1 per pip. A relative
target without an entry is rejected. Check the channel's pip convention.

Both paper and live paths check stop and target direction and require a
broker quote. `MAX_SIGNAL_DISTANCE_PCT` defaults to 3. Each entry boundary,
stop and target must be within that percentage of the ask for BUY or bid
for SELL. This is a configurable sanity check, not a volatility model.
It may reject legitimate distant targets. A zero market stop buffer still
rejects stops already reached. Monitoring starts before optional snapshot
and notification calls. Contextless close requests with a channel ID can
only select that channel's trades.

### Optional local AI check

Leave `LOCAL_SIGNAL_MODEL` empty for rule-based operation. To enable the
additional filter, run Ollama on the bot host with a locally installed
chat model and set the variable to its model name. The bot sends candidate
post text to 127.0.0.1 port 11434. Use a trusted local-only model and
service. Only a valid positive JSON decision allows normal validation to
continue. The model cannot supply prices or submit orders. An unavailable
model, invalid response or five-second timeout skips the signal. This can
add latency and cause missed trades. Explicit cancellations bypass the model.

Test with a separate demo account and DRY_RUN=true before deployment.
Review ignored messages, price rejections, cancellations and channel
formats. Dry runs do not submit orders or prove fill quality. Existing
journals are unchanged. Historical simulator labels require independent
validation before reuse.
