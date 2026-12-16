# HERMES

Trading bot and dashboard, exported 2026-12-16.

This repository is the program only. It does not include broker passwords, API keys, trade journals, or logs. Each person runs it on their own PC, against their own MetaTrader 5 and Coinbase accounts.

## What you need

- Windows
- Python 3.12
- MetaTrader 5, already installed and logged into your account
- Your own broker login and, if you trade crypto, your own Coinbase API key

## Install

The largest source files are stored in `trading_bot/_parts` so they can be published exactly. Join them once after clone:

```bat
py -3 assemble_program.py
py -3 -m pip install -r requirements.txt
cd trading_bot
copy mt5_credentials.example.json mt5_credentials.json
```

`assemble_program.py` writes `hermes.py`, the dashboard, and the Coinbase engine. It checks each file's byte count. Run it again if those files are missing.

Edit `mt5_credentials.json` and put your login number and server name. Leave `password` empty if MetaTrader is already logged in on that PC. Do not commit that file.

Symbol names in `hermes_settings.json` use this broker's suffix, for example `EURUSD#`. If your broker uses `EURUSD` with no suffix, change the names in the dashboard or in that file before you start.

## Start

From `trading_bot`:

```bat
py -3 hermes_live\hermes_feed.py
py -3 hermes.py
```

Or double-click `restart_hermes.bat`. That starts the feed and the bot with no console window.

Dashboard: http://localhost:8765

Phone, on the same Wi-Fi: http://THIS-PC-LAN-IP:8765

The PC has to stay on. Closing the MetaTrader window does not have to stop the bot. Stop it from the dashboard when you actually want it stopped.

## Your own accounts

- MetaTrader: log into your account in the terminal, then start HERMES. It attaches to the terminal that is already open. It does not use anyone else's login.
- Coinbase: enter your key in the dashboard on your machine. That writes `coinbase_keys.json` locally. That file is gitignored. Never commit it.
- Phone link outside your Wi-Fi is optional. Set `HERMES_PHONE_URL` only if you have your own tunnel. Do not point it at someone else's address.

## HERMES1

`trading_bot/HERMES1` is the same program as an MT5 Expert Advisor, one symbol per chart, on whatever account that terminal is logged into. Read `trading_bot/HERMES1/README.txt`.

## Do not commit

`mt5_credentials.json`, `coinbase_keys.json`, `access_token.txt`, tunnel config, logs, and journals. `.gitignore` already excludes them.
