"""Join the large HERMES files that GitHub received in parts.

Run once from the repo root after clone:

    py -3 assemble_program.py

Safe to run again. It writes a file only when every part is present,
then checks the byte count. It does not touch credentials.
"""
import base64
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent
PARTS = ROOT / "trading_bot" / "_parts"
EXPECTED = {
    "trading_bot/speed_mode.py": 36303,
    "trading_bot/coinbase_live.py": 36903,
    "trading_bot/market_map.py": 38149,
    "trading_bot/hermes_live/web/qrcode.js": 56694,
    "trading_bot/hermes_live/hermes_feed.py": 83596,
    "trading_bot/coinbase_engine.py": 84597,
    "trading_bot/hermes.py": 158484,
    "trading_bot/hermes_live/web/chart.umd.min.js": 205399,
    "trading_bot/hermes_live/web/index.html": 268154,
}


def join(rel):
    folder = PARTS / rel
    chunks = sorted(folder.glob("part_*.txt"))
    if not chunks:
        return "missing parts"
    data = b"".join(base64.b64decode(p.read_text(encoding="ascii").strip()) for p in chunks)
    if len(data) != EXPECTED[rel]:
        return f"size {len(data)} != {EXPECTED[rel]}"
    dest = ROOT / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size == EXPECTED[rel]:
        return "already complete"
    dest.write_bytes(data)
    return "wrote"


def main():
    if not PARTS.is_dir():
        print("No parts folder. If the large files are already present, nothing to do.")
        return 0
    bad = 0
    for rel in EXPECTED:
        result = join(rel)
        print(f"{rel}: {result}")
        if result not in ("wrote", "already complete"):
            bad += 1
    return bad


if __name__ == "__main__":
    sys.exit(main())
