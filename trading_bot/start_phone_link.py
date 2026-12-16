"""Own the phone gate and the tunnel. Started by Task Scheduler, not StarNet."""
import json
import os
import re
import subprocess
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PY = os.environ.get("HERMES_PYTHON") or "py"
GATE = os.path.join(HERE, "dashboard_gate.py")
CLOUD = os.path.join(HERE, "hermes_live", "cloudflared.exe")
LOG = os.path.join(HERE, "phone_tunnel.log")
LINK = os.path.join(HERE, "phone_link.txt")
TOKEN = os.path.join(HERE, "dashboard_remote.json")
CONFIG = os.path.join(HERE, "hermes_tunnel.yml")
PERMANENT_URL = os.environ.get("HERMES_PHONE_URL", "")


def credentials_ok():
    """True only when this PC has the named tunnel's credential file."""
    if not (os.path.isfile(CONFIG) and os.path.isfile(CLOUD)):
        return False
    try:
        text = open(CONFIG, encoding="utf-8").read()
    except OSError:
        return False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("credentials-file:"):
            path = stripped.split(":", 1)[1].strip().strip('"').strip("'")
            return os.path.isfile(path)
    return False


def main():
    gate_log = open(os.path.join(HERE, "dashboard_gate.log"), "a", encoding="utf-8")
    subprocess.Popen(
        [PY, "-u", GATE],
        cwd=HERE,
        stdout=gate_log,
        stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    tunnel_log = open(LOG, "w", encoding="utf-8")
    named = credentials_ok()
    cmd = ([CLOUD, "tunnel", "--config", CONFIG, "--no-autoupdate", "run", "hermes-dashboard"]
           if named else
           [CLOUD, "tunnel", "--url", "http://127.0.0.1:8770", "--no-autoupdate"])
    tunnel = subprocess.Popen(
        cmd,
        cwd=HERE,
        stdout=tunnel_log,
        stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    def read_url():
        try:
            handle = os.open(LOG, os.O_RDONLY)
            try:
                text = os.read(handle, 200000).decode("utf-8", "replace")
            finally:
                os.close(handle)
        except OSError:
            return ""
        if named and "Registered tunnel connection" in text:
            return PERMANENT_URL
        if not named:
            found = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", text)
            if found:
                return found.group(0)
        return ""

    def publish(url):
        saved = json.load(open(TOKEN, encoding="utf-8"))["token"]
        with open(LINK, "w", encoding="utf-8") as handle:
            handle.write(url + "/?k=" + saved)
        print("LINK_READY")

    url = ""
    for _ in range(90):
        time.sleep(1)
        tunnel_log.flush()
        url = read_url()
        if url:
            publish(url)
            break
    if not url:
        print("LINK_MISSING")

        def late():
            for _ in range(60):
                time.sleep(2)
                found = read_url()
                if found:
                    publish(found)
                    return
        import threading
        threading.Thread(target=late, daemon=True).start()
    return tunnel.wait()


if __name__ == "__main__":
    raise SystemExit(main())
