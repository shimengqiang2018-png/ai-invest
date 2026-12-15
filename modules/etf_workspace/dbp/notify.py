"""Notification wrapper (Feishu/WeCom via existing tools, with safe fallback)."""
from __future__ import annotations

import os
import sys


def send(text):
    channels = tuple(c for c in os.getenv("ETF_DBP_NOTIFY_CHANNELS", "").split(",") if c)
    if not channels:
        if os.getenv("ETF_DBP_NOTIFY_ENABLE", "0") != "1":
            print("[notify-disabled]", text, file=sys.stderr)
            return {"skipped": True}
        channels = None
    try:
        from tools.notification_dispatch import send_text
        return send_text(text, channels=channels)
    except Exception as exc:  # notification must never break the trading job
        print(f"[notify-error] {type(exc).__name__}: {exc}", file=sys.stderr)
        return {"error": type(exc).__name__}
