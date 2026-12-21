#!/usr/bin/env python3
"""Heartbeat watchdog: restart the bot service if its heartbeat goes stale.

Run by a systemd timer every minute. The bot writes data/heartbeat.json
every 10 seconds; if the file is older than MAX_AGE_SEC the bot process
is assumed wedged (e.g. a stuck network call) and the service is
restarted. systemd's own WatchdogSec covers the same ground inside the
service; this is the belt-and-braces outer loop.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
HEARTBEAT = BASE / "data" / "heartbeat.json"
MAX_AGE_SEC = 120
SERVICE = "cravesagax-tg-bot.service"


def main() -> int:
    try:
        payload = json.loads(HEARTBEAT.read_text(encoding="utf-8"))
        age = time.time() - float(payload.get("ts", 0))
    except Exception:
        age = float("inf")
    if age <= MAX_AGE_SEC:
        return 0
    print(f"heartbeat stale ({age:.0f}s); restarting {SERVICE}")
    result = subprocess.run(
        ["systemctl", "restart", SERVICE],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        print(f"restart failed: {result.stderr.strip()}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
