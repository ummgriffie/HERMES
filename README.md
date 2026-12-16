# HERMES

Trading bot and dashboard, exported 2026-12-16.

This repository is the program only. It does not include broker passwords, API keys, trade journals, or logs. Each person runs it on their own PC, against their own MetaTrader 5 and Coinbase accounts.

## What you need

- Windows
- Python 3.12
- MetaTrader 5, already installed and logged into your account
- Your own broker login and, if you trade crypto, your own Coinbase API key

## Install

```bat
git clone https://github.com/ummgriffie/HERMES.git
cd HERMES
py -3 -m pip install -r requirements.txt
cd trading_bot
copy mt5_credentials.example.json mt5_credentials.json
```

The source files are in the repository. There is no assemble step.

Edit `mt5_credentials.json` and put your login number and server name. Leave `password` empty if MetaTrader is already logged in on that PC. Do not commit that file.

Symbol names in `hermes_settings.json` use a broker suffix, for example `EURUSD#`. If your broker uses `EURUSD` with no suffix, change the names in the dashboard or in that file before you start.

If Python is not on PATH, set `HERMES_PYTHON` to the full path of `python.exe` before you start.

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
- Phone link outside your Wi-Fi is optional. Set `HERMES_PHONE_URL` to your own tunnel address. Do not point it at someone else's address.

## HERMES1

`trading_bot/HERMES1` is the same program as an MT5 Expert Advisor, one symbol per chart, on whatever account that terminal is logged into. Read `trading_bot/HERMES1/README.txt`. Set Engine folder to your `trading_bot` folder. There is no default path.

## Do not commit

`mt5_credentials.json`, `coinbase_keys.json`, `access_token.txt`, tunnel config, logs, and journals. `.gitignore` already excludes them.
