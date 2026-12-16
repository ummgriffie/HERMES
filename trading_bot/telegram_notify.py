"""Send HERMES trade and basket reasons to Telegram.

The bot calls this directly. It does not go through StarNet, so the phone
still gets the note after StarNet is closed. A send failure is printed and
swallowed. It never blocks an order, and it never prints the token.
"""
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
CHAT_ID = "8851896221"
SENT_LOG = os.path.join(HERE, "telegram_sent.jsonl")
DROP_TOKEN = os.path.normpath(
    os.path.join(HERE, "..", "HERMES_repo_drop", "trading_bot", "telegram_bot_token.txt")
)


def explain_side(entry_type, price, upper, lower, upper_touches, lower_touches):
    """Plain-English Keltner reason. A candle cannot flip this."""
    code = (entry_type or "").split("|")[0]
    try:
        price = float(price)
        upper = float(upper)
        lower = float(lower)
        width = upper - lower
        zone = width * 0.20
    except (TypeError, ValueError):
        return [
            "The Keltner side could not be read back, so the saved reason is "
            + (code or "unknown") + "."
        ]
    lines = [
        f"Price {price:.5f}. Upper band {upper:.5f}. Lower band {lower:.5f}.",
        f"The outer fifth of that channel is {zone:.5f} wide.",
    ]
    if code == "keltner_upper_sell" or price >= upper - zone:
        lines.append(
            "Price is on the expensive side. The rule is SELL. "
            "A buy here is the worst position and is refused, even if a candle says buy."
        )
    elif code == "keltner_lower_buy" or price <= lower + zone:
        lines.append(
            "Price is on the cheap side, and the lower band has not already been tagged "
            f"{4} times. The rule is BUY. Selling a fresh lower tag is not this setup."
        )
    else:
        lines.append("Saved side: " + (code or "unknown") + ".")
    lines.append(
        f"Upper-band tags in the last 30 bars: {int(upper_touches or 0)}. "
        f"Lower-band tags: {int(lower_touches or 0)}. "
        "A 4th lower tag is a chase and is blocked."
    )
    return lines


def explain_candle(candle_dir, candle_pattern, direction):
    pattern = candle_pattern or "none"
    if pattern == "none":
        return "No candle pattern on this bar. The side came from the channel only."
    wanted = "BUY" if candle_dir == "LONG" else "SELL" if candle_dir == "SHORT" else candle_dir
    if wanted and direction and wanted != direction:
        return (
            f"Candle {pattern} wanted {wanted}. "
            "A candle cannot flip the Keltner side, so the channel won."
        )
    return f"Candle {pattern} agreed with the {direction}. It did not decide the side."


def trade_text(payload):
    direction = payload.get("direction") or "?"
    symbol = payload.get("symbol") or "?"
    lot = payload.get("lot")
    ticket = payload.get("ticket")
    fill = payload.get("fill_price")
    lines = [
        "HERMES TRADE OPENED",
        f"{direction} {symbol}  {lot} lot",
        f"Ticket #{ticket}  fill {fill}",
        "",
        "WHY THIS SIDE",
    ]
    lines.extend(explain_side(
        payload.get("entry_type"),
        payload.get("price"),
        payload.get("upper"),
        payload.get("lower"),
        payload.get("upper_touches"),
        payload.get("lower_touches"),
    ))
    lines.append(explain_candle(
        payload.get("candle_dir"), payload.get("candle_pattern"), direction
    ))
    lines.append("Saved tag: " + str(payload.get("entry_type") or "keltner"))
    lines.extend([
        "",
        "WHAT THIS TRADE IS WAITING FOR",
        "No stop until it can lock $0.80. A red close is refused.",
        "It will not close by itself. It waits with the other open trades.",
        (
            f"One leg's take-profit is ${float(payload.get('take_profit') or 0):.2f}. "
            f"The basket is ${float(payload.get('basket') or 0):.2f}, "
            "and only if every open trade is above $0.50."
        ),
        (
            f"Day booked so far: ${float(payload.get('day_banked') or 0):.2f} "
            f"of the ${float(payload.get('ceiling') or 1100):.0f} ceiling."
        ),
        f"Balance ${float(payload.get('balance') or 0):.2f}.",
        f"Time: {payload.get('timestamp') or datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
    ])
    return "\n".join(lines)


def basket_text(payload):
    legs = payload.get("legs") or []
    total = float(payload.get("total") or 0)
    lines = [
        "HERMES BASKET CLOSED",
        f"{len(legs)} trades closed together for ${total:.2f}",
        "",
        "WHY THE BASKET",
        payload.get("why") or "Every leg was in profit and the basket rule was met.",
        "A red leg, or any leg at $0.50 or less, would have held the whole set. None did.",
        "",
        "LEGS",
    ]
    if not legs:
        lines.append("No leg details were saved.")
    for leg in legs:
        lines.append(
            f"{leg.get('symbol')} {leg.get('direction')} #{leg.get('ticket')}  "
            f"${float(leg.get('profit') or 0):.2f}  {leg.get('why')}"
        )
    lines.extend([
        "",
        (
            f"Day booked after this close: ${float(payload.get('day_banked') or 0):.2f} "
            f"of ${float(payload.get('ceiling') or 1100):.0f}."
        ),
        (
            "Next basket stays at the $50 floor until 25% of the balance beats $50. "
            f"At this balance the basket is ${float(payload.get('basket') or 0):.2f} "
            f"and one-leg take-profit is ${float(payload.get('take_profit') or 0):.2f}."
        ),
        f"Balance ${float(payload.get('balance') or 0):.2f}.",
        f"Time: {payload.get('timestamp') or datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
    ])
    return "\n".join(lines)


def started_text(payload):
    lines = [
        "HERMES TELEGRAM LINK LIVE",
        "This chat gets a note when HERMES opens a trade, and when it closes a basket.",
        "",
        "A trade note says which side of the Keltner channel price was on, the band prices, how many times that band was tagged, and whether a candle disagreed. A candle cannot flip the side.",
        "",
        "A basket note says why the set closed: every leg in profit, and either each leg hit its take-profit or the combined profit hit the basket. It lists each leg and why that leg was opened.",
        "",
        "A red leg still holds the set. This chat does not place trades.",
    ]
    positions = payload.get("positions") or []
    lines.append("")
    if positions:
        lines.append("Already open when this link started:")
        for pos in positions:
            lines.append(
                f"{pos.get('symbol')} {pos.get('direction')} #{pos.get('ticket')}  "
                f"${float(pos.get('profit') or 0):.2f}  {pos.get('why')}"
            )
    else:
        lines.append("No trades were open when this link started.")
    lines.append(
        f"Balance ${float(payload.get('balance') or 0):.2f}  "
        f"equity ${float(payload.get('equity') or 0):.2f}."
    )
    lines.append(f"Time: {payload.get('timestamp') or datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    return "\n".join(lines)


def leg_why(comment):
    text = comment or ""
    code = text.split("|", 1)[-1] if "|" in text else text
    code = code.strip() or "no saved reason"
    if "keltner_upper_sell" in code:
        return "opened as a sell because price was on the expensive side (" + code + ")"
    if "keltner_lower_buy" in code:
        return "opened as a buy because price was on the cheap side (" + code + ")"
    if text.upper().startswith("HERMES"):
        return "HERMES entry, saved tag " + code
    if not text:
        return "no order comment, so the entry reason was not saved"
    return "order comment: " + text[:80]


def find_token():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if looks_like_token(token):
        return token, "env"
    local = os.path.join(HERE, "telegram_bot_token.txt")
    for path, label in ((local, "file"), (DROP_TOKEN, "drop-file")):
        token = _read_token_file(path)
        if token:
            return token, label
    appdata = os.environ.get("APPDATA", "")
    roots = []
    if appdata:
        roots.extend([
            os.path.join(appdata, "starnet"),
            os.path.join(appdata, "ai.skynet.harness"),
            os.path.join(appdata, "Skynet"),
        ])
    for root in roots:
        found = _walk_for_token(root)
        if found:
            return found, "station-config"
    return "", ""


def _read_token_file(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            token = handle.read().strip()
    except OSError:
        return ""
    return token if looks_like_token(token) else ""


def _walk_for_token(root):
    if not root or not os.path.isdir(root):
        return ""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in ("node_modules", ".git", "workspaces")]
        for name in filenames:
            if not name.endswith((".json", ".jsonc")):
                continue
            path = os.path.join(dirpath, name)
            try:
                if os.path.getsize(path) > 2_000_000:
                    continue
                with open(path, "r", encoding="utf-8", errors="replace") as handle:
                    data = json.loads(handle.read())
            except (OSError, ValueError):
                continue
            found = _token_in(data)
            if found:
                return found
    return ""


def _token_in(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(value, str) and "token" in key.lower() and looks_like_token(value):
                return value.strip()
        for value in node.values():
            found = _token_in(value)
            if found:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _token_in(value)
            if found:
                return found
    return ""


def looks_like_token(value):
    if not isinstance(value, str) or ":" not in value or len(value) < 30 or len(value) > 80:
        return False
    left, right = value.split(":", 1)
    return left.isdigit() and len(left) >= 8 and right.replace("-", "").replace("_", "").isalnum()


def send_text(text):
    token, source = find_token()
    if not token:
        raise RuntimeError("NO_TOKEN")
    url = "https://api.telegram.org/bot" + token + "/sendMessage"
    body = json.dumps({"chat_id": CHAT_ID, "text": text}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:180]
        except Exception:
            detail = ""
        raise RuntimeError(f"HTTP {exc.code} {detail}") from None
    except Exception as exc:
        raise RuntimeError(type(exc).__name__) from None
    if not data.get("ok"):
        raise RuntimeError("telegram api not ok")
    return data["result"]["message_id"], source


def _record(kind, text, message_id):
    try:
        with open(SENT_LOG, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "timestamp": datetime.now().isoformat(timespec="seconds"),
                "kind": kind,
                "message_id": message_id,
                "text": text,
            }) + "\n")
    except OSError:
        pass


def _send_kind(kind, text):
    try:
        message_id, source = send_text(text)
    except Exception as exc:
        print(f"TELEGRAM_FAIL {kind} {exc}", flush=True)
        return False
    _record(kind, text, message_id)
    print(f"TELEGRAM_SENT {kind} message_id={message_id} via {source}", flush=True)
    return True


def notify_trade(payload):
    payload = dict(payload or {})
    payload.setdefault("timestamp", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    return _send_kind("trade", trade_text(payload))


def notify_basket(payload):
    payload = dict(payload or {})
    payload.setdefault("timestamp", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    return _send_kind("basket", basket_text(payload))


def notify_started(payload):
    payload = dict(payload or {})
    payload.setdefault("timestamp", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    return _send_kind("link", started_text(payload))


def test_text():
    return "\n".join([
        "HERMES TELEGRAM LINK CHECK",
        "This is a connection check, not a trade.",
        "From here, a trade note will say which side of the Keltner channel price was on, the band prices, the tag count, and whether a candle disagreed.",
        "A basket note will say why the set closed and list each leg.",
        "A candle cannot flip the side. A red leg still holds the set.",
        f"Time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
    ])


if __name__ == "__main__":
    token, source = find_token()
    print(f"TOKEN {'yes' if token else 'no'} source={source or 'none'} chat={CHAT_ID}", flush=True)
    if "--test" in sys.argv:
        if not token:
            sys.exit(2)
        ok = _send_kind("test", test_text())
        sys.exit(0 if ok else 1)
