# FFA Bot: daily Forex Fundamental Analysis to Telegram

## Windows: just double-click FFA_Bot.vbs
It shows a small menu: run now, run with all 28 pairs, connect Telegram, schedule daily Mon-Fri, remove schedule. No console window, results appear in a popup. (Needs Python installed.)

## Run it from a terminal (3 steps)
1. Install Python 3.10+ from python.org (tick "Add to PATH" on Windows).
2. One time only: `python ffa_bot.py --setup`  (guided: paste your @BotFather token, press START in your bot, done).
3. Every day: `python ffa_bot.py`  (prints the report and sends it to your Telegram).

Missing packages install themselves on first run. Windows: double-click `run.bat`.

## Automatic even when your PC is off
See GITHUB_SETUP.md (free GitHub Actions, sends to Telegram on schedule).

## Automatic every weekday (PC must be on)
`python ffa_bot.py --daemon --at 07:30`   (leave it running)
or cron: `30 7 * * 1-5 cd /path/to/ffa && python ffa_bot.py`

## What it covers
USD (DXY), the 7 majors, gold, Brent, a SAFE-HAVEN WATCH, and a CURRENCY STRENGTH ranking of USD, EUR, GBP, JPY, CHF, CAD, AUD, NZD built from all 28 pairs.
Add the 21 crosses to the report with `--pairs all`. Custom list: `--pairs EURUSD,GBPJPY,XAUUSD`.

## Other options
`--demo` offline test with fake data | `--no-telegram` print only | `--save` keep a .txt copy | `--verify` cross-check prices | `--llm` Claude wording polish (needs ANTHROPIC_API_KEY)

## Data sources
Yahoo Finance (prices; Stooq fallback), Forex Factory feed (calendar), RSS: FXStreet, OilPrice, Al Jazeera, BBC, CNBC (themes). OPEC dates: edit `extra_events.json`.
If a price cannot be verified the bot says "Level unconfirmed" instead of guessing.

## Safe-haven watch
Tracks gold, silver, JPY and CHF against the risk currencies (AUD, NZD, CAD) and calls the mood RISK-OFF, RISK-ON or MIXED, naming the leading haven. Gold still gets its own XAU/USD section.

Not financial advice. Review the wording before relying on it.

## If Telegram setup seems stuck
- Window frozen? If the title bar starts with "Select", click it and press Esc. Avoid left-clicking inside the window.
- Run the self-test: `python ffa_bot.py --doctor` (shows which step fails).
- Manual setup without the wizard: open  https://api.telegram.org/botYOUR_TOKEN/getUpdates  in a browser after tapping START in your bot,
  find `"chat":{"id":123456789`, then create a file named `.env` in this folder containing:
  ```
  TELEGRAM_BOT_TOKEN=your_token
  TELEGRAM_CHAT_ID=123456789
  ```
