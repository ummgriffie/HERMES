"""Phone gate for the HERMES dashboard.

Listens only on this PC. A tunnel in front of it is what a phone on cellular
reaches. Localhost and the LAN dashboard on port 8765 are unchanged.
A request needs the token in dashboard_remote.json, once, as ?k=
That sets a cookie and redirects so the token is not left in the address bar.
The cookie lasts a year, so a phone's home-screen app stays paired. An unpaired
phone gets a small pairing page where the access key can be pasted once.
The app icons and manifest are public (they hold nothing private) so a phone
can install the app before it is paired.
"""
import json
import os
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(HERE, "dashboard_remote.json")
UPSTREAM = "http://127.0.0.1:8765"
LISTEN = ("127.0.0.1", 8770)
HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
}
# The gate has already checked the key. Do not hand the feed the tunnel's own
# markers, or the feed's second gate treats this as an unkeyed outside request.
TUNNEL_MARKS = {
    "cf-connecting-ip", "cf-ipcountry", "cf-ray", "cf-visitor", "cf-warp-tag-id",
    "cdn-loop", "true-client-ip", "x-real-ip", "forwarded",
}
PUBLIC = {"/manifest.json", "/logo.svg", "/icon-192.png", "/icon-512.png", "/apple-touch-icon.png"}
COOKIE_AGE = 365 * 24 * 3600
PAIR_PAGE = b"""<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>HERMES</title><link rel="manifest" href="/manifest.json" crossorigin="use-credentials">
<link rel="apple-touch-icon" href="/apple-touch-icon.png"><meta name="theme-color" content="#000000">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-title" content="HERMES">
<style>body{margin:0;background:#000;color:#f5f5f0;font:16px/1.45 system-ui,sans-serif;display:flex;
min-height:100vh;align-items:center;justify-content:center;padding:20px;box-sizing:border-box}
.c{max-width:360px;width:100%;text-align:center}img{width:84px;height:84px}
h1{color:#f59e0b;font-size:22px;letter-spacing:2px;margin:10px 0}
input{width:100%;box-sizing:border-box;padding:12px;font-size:16px;background:#0a0a0a;color:#f5f5f0;
border:1px solid #f59e0b;border-radius:6px;margin:14px 0 10px}
button{width:100%;padding:12px;font-size:16px;font-weight:700;background:#f59e0b;color:#000;border:0;border-radius:6px}
p{color:#c8c6be;font-size:14px}</style></head><body><div class="c">
<img src="/icon-192.png" alt=""><h1>PAIR THIS PHONE</h1>
<p>Paste the access key from SETTINGS &rsaquo; PHONE APP on your HERMES PC, or scan its QR code with the camera.</p>
<form onsubmit="var k=document.getElementById('k').value.trim();var m=k.match(/[?&]k=([^&#]+)/);
if(m)k=decodeURIComponent(m[1]);if(k)location.href='/?k='+encodeURIComponent(k);return false;">
<input id="k" autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="Access key or full link">
<button type="submit">PAIR</button></form></div></body></html>"""


def token():
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as handle:
            saved = json.load(handle).get("token") or ""
    except (OSError, ValueError):
        saved = ""
    if len(saved) >= 16:
        return saved
    saved = secrets.token_urlsafe(18)
    with open(TOKEN_FILE, "w", encoding="utf-8") as handle:
        json.dump({"token": saved}, handle)
    return saved


def cookie_ok(header):
    want = "hermes_dash=" + token()
    for part in (header or "").split(";"):
        if part.strip() == want:
            return True
    return False


class Gate(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _reject(self):
        if self.path.startswith("/api/"):
            body = b'{"ok": false, "error": "phone not paired"}'
            ctype = "application/json"
        else:
            body = PAIR_PAGE
            ctype = "text/html; charset=utf-8"
        self.send_response(401)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _redirect(self, path):
        self.send_response(302)
        self.send_header("Location", path or "/")
        self.send_header("Set-Cookie", "hermes_dash=" + token() + "; HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age="
                         + str(COOKIE_AGE))
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _serve(self):
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        payload = self.rfile.read(min(length, 65536)) if length else None
        if length > 65536:
            self.close_connection = True
        if parsed.path == "/health":
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        query = parse_qs(parsed.query)
        supplied = (query.get("k") or [""])[0]
        if supplied and secrets.compare_digest(supplied, token()):
            clean = parsed.path
            rest = {k: v for k, v in query.items() if k != "k"}
            if rest:
                clean += "?" + urlencode(rest, doseq=True)
            return self._redirect(clean)
        if parsed.path not in PUBLIC and not cookie_ok(self.headers.get("Cookie")):
            return self._reject()
        headers = {
            key: value for key, value in self.headers.items()
            if key.lower() not in HOP
            and key.lower() not in TUNNEL_MARKS
            and not key.lower().startswith("x-forwarded-")
        }
        headers["Host"] = self.headers.get("Host") or "127.0.0.1:8770"
        req = Request(UPSTREAM + self.path, data=payload, headers=headers, method=self.command)
        try:
            upstream = urlopen(req, timeout=30)
            status = upstream.status
            raw = upstream.read()
            resp_headers = upstream.headers
        except HTTPError as exc:
            status = exc.code
            raw = exc.read()
            resp_headers = exc.headers
        except URLError as exc:
            body = ("dashboard feed is down: " + str(exc.reason)).encode("utf-8", "replace")
            self.send_response(502)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(status)
        for key, value in resp_headers.items():
            if key.lower() in HOP:
                continue
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._serve()

    def do_POST(self):
        self._serve()

    def do_HEAD(self):
        self._serve()


if __name__ == "__main__":
    token()
    ThreadingHTTPServer(LISTEN, Gate).serve_forever()
