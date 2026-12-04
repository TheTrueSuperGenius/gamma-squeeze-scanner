import os
import requests
from datetime import datetime
import pytz

DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")
ET = pytz.timezone("US/Eastern")


def send_discord_alert(payload: dict):
    if not DISCORD_WEBHOOK_URL:
        print("[WARN] DISCORD_WEBHOOK_URL not set; skipping webhook.")
        return

    is_ignition = payload["Signal_Type"] == "IGNITION"
    color = 0x00FF88 if is_ignition else 0xFF4B4B
    title_prefix = "🚀 GAMMA SQUEEZE IGNITION" if is_ignition else "⚠️ GAMMA UNWIND / EXHAUSTION"

    embed = {
        "title": f"{title_prefix}: {payload['Ticker']} @ ${payload['Alert_Price']:.2f}",
        "color": color,
        "fields": [
            {"name": "Intraday Move / RVOL", "value": f"+{payload['Intraday_Pct_Change']:.2f}% | {payload['RVOL_5m']:.1f}x", "inline": True},
            {"name": "Net GEX", "value": f"${payload['Net_GEX_Dollars']:,.0f}", "inline": True},
            {"name": "Zero-Gamma Flip", "value": f"${payload['Zero_Gamma_Level']:.2f}", "inline": True},
            {"name": "Call Wall (Dist)", "value": f"${payload['Call_Wall_Strike']:.2f} ({payload['Call_Wall_Dist_Pct']:.1f}%)", "inline": True},
            {"name": "Ask-Side Call %", "value": f"{payload['Ask_Side_Call_Pct']:.1f}%", "inline": True},
            {"name": "Vol / OI (Target)", "value": f"{payload['Vol_OI_Ratio']:.2f}x (${payload['Target_Strike']:.0f}C)", "inline": True},
            {"name": "Front OTM IV (Δ Open)", "value": f"{payload['Front_OTM_Call_IV']:.1f}% ({payload['IV_Delta_From_Open_Pct']:+.1f}%)", "inline": True},
            {"name": "Spread Width", "value": f"{payload['Bid_Ask_Spread_Pct']:.1f}%", "inline": True},
        ],
        "footer": {"text": f"Rule {payload['Rule_Version']} • {payload['Timestamp_ET']} ET"},
    }

    try:
        resp = requests.post(DISCORD_WEBHOOK_URL, json={"embeds": [embed]}, timeout=5)
        resp.raise_for_status()
    except Exception as e:
        print(f"[ERROR] Discord webhook failed for {payload['Ticker']}: {e}")
