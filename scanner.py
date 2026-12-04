import os
import time
import uuid
import requests
import pytz
from datetime import datetime
from gex_engine import SchwabGEXEngine
from sheets_logger import GammaSheetsLogger
from alerts import send_discord_alert

ET = pytz.timezone("US/Eastern")
RULE_VERSION = "v1.0"

ALPACA_KEY = os.getenv("ALPACA_API_KEY")
ALPACA_SECRET = os.getenv("ALPACA_SECRET_KEY")

# Thresholds aligned with Threshold_Config v1.0
MIN_PRICE = 10.0
MIN_INTRADAY_PCT = 2.5
MIN_RVOL_5M = 2.5
MIN_ASK_CALL_PCT = 65.0
MIN_VOL_OI_RATIO = 1.5
MAX_SPREAD_PCT = 8.0
IV_CRUSH_UNWIND_PCT = 4.0
BID_SHIFT_UNWIND_PCT = 45.0  # Ask-side drops below 45% (meaning >55% at/near bid)
COOLDOWN_SECONDS = 1800      # 30 mins

# In-memory state tracker: {ticker: {"state": "IGNITED", "open_iv": float, "peak_iv": float, "peak_price": float, "last_alert_ts": float, "ignition_row": int}}
active_states = {}


def get_alpaca_movers() -> list[dict]:
    """Fetches active US equities via Alpaca snapshot screener to pre-filter before hitting Schwab API."""
    url = "https://data.alpaca.markets/v1beta1/screener/stocks/most-actives?by=volume&top=50"
    headers = {"APCA-API-KEY-ID": ALPACA_KEY, "APCA-API-SECRET-KEY": ALPACA_SECRET}
    resp = requests.get(url, headers=headers, timeout=10)
    if resp.status_code != 200:
        return []

    actives = [item["symbol"] for item in resp.json().get("most_actives", [])]
    if not actives:
        return []

    snap_url = f"https://data.alpaca.markets/v2/stocks/snapshots?symbols={','.join(actives)}&feed=sip"
    snap_resp = requests.get(snap_url, headers=headers, timeout=10)
    if snap_resp.status_code != 200:
        return []

    candidates = []
    for sym, data in snap_resp.json().items():
        daily = data.get("dailyBar") or {}
        prev = data.get("prevDailyBar") or {}
        minute = data.get("minuteBar") or {}

        price = minute.get("c") or daily.get("c", 0)
        prev_close = prev.get("c", 0)
        if price < MIN_PRICE or prev_close <= 0:
            continue

        pct_chg = ((price - prev_close) / prev_close) * 100.0
        # Approximate 5m RVOL using current minute volume vs daily average per-minute pace
        avg_min_vol = (prev.get("v", 1) / 390.0)
        rvol_5m = (minute.get("v", 0) / avg_min_vol) if avg_min_vol > 0 else 0

        if pct_chg >= MIN_INTRADAY_PCT and rvol_5m >= MIN_RVOL_5M:
            candidates.append({"ticker": sym, "price": price, "pct_chg": pct_chg, "rvol_5m": rvol_5m})

    return sorted(candidates, key=lambda x: x["rvol_5m"], reverse=True)[:15]


def is_market_hours() -> bool:
    now = datetime.now(ET)
    if now.weekday() >= 5:
        return False
    mins = now.hour * 60 + now.minute
    return (9 * 60 + 35) <= mins <= (15 * 60 + 55)


def run_scanner():
    gex_engine = SchwabGEXEngine()
    sheets = GammaSheetsLogger()
    print(f"[INFO] Gamma Squeeze Scanner ({RULE_VERSION}) started.")

    while True:
        try:
            if not is_market_hours():
                time.sleep(30)
                continue

            now_et = datetime.now(ET)
            date_str = now_et.strftime("%Y-%m-%d")
            ts_str = now_et.strftime("%H:%M:%S")

            candidates = get_alpaca_movers()
            watched_tickers = {c["ticker"]: c for c in candidates}

            # Also keep polling any currently IGNITED tickers even if RVOL temporarily dips
            for t in list(active_states.keys()):
                if t not in watched_tickers:
                    watched_tickers[t] = {"ticker": t, "price": active_states[t]["last_price"], "pct_chg": active_states[t]["last_pct"], "rvol_5m": 1.0}

            for ticker, eq in watched_tickers.items():
                metrics = gex_engine.analyze_ticker(ticker, eq["price"])
                if not metrics or metrics["Bid_Ask_Spread_Pct"] > MAX_SPREAD_PCT:
                    continue

                state = active_states.get(ticker)
                baseline_iv = state["open_iv"] if state else metrics["Front_OTM_Call_IV"]
                iv_delta_pct = metrics["Front_OTM_Call_IV"] - baseline_iv

                # --- CHECK 1: IGNITION ---
                if not state or (time.time() - state["last_alert_ts"] > COOLDOWN_SECONDS and state["state"] != "IGNITED"):
                    if (
                        metrics["Ask_Side_Call_Pct"] >= MIN_ASK_CALL_PCT
                        and metrics["Vol_OI_Ratio"] >= MIN_VOL_OI_RATIO
                        and eq["price"] >= metrics["Zero_Gamma_Level"]
                        and iv_delta_pct >= 0
                    ):
                        alert_id = f"GS-{now_et.strftime('%Y%m%d-%H%M%S')}-{ticker}"
                        payload = {
                            "Alert_ID": alert_id,
                            "Date": date_str,
                            "Timestamp_ET": ts_str,
                            "Ticker": ticker,
                            "Signal_Type": "IGNITION",
                            "Alert_Price": eq["price"],
                            "Intraday_Pct_Change": eq["pct_chg"],
                            "RVOL_5m": eq["rvol_5m"],
                            "IV_Delta_From_Open_Pct": iv_delta_pct,
                            "Rule_Version": RULE_VERSION,
                            **metrics,
                        }
                        row_idx = sheets.append_alert(payload)
                        send_discord_alert(payload)

                        active_states[ticker] = {
                            "state": "IGNITED",
                            "open_iv": baseline_iv,
                            "peak_iv": metrics["Front_OTM_Call_IV"],
                            "peak_price": eq["price"],
                            "last_price": eq["price"],
                            "last_pct": eq["pct_chg"],
                            "last_alert_ts": time.time(),
                            "ignition_row": row_idx,
                        }
                        print(f"[IGNITION] {ticker} @ ${eq['price']:.2f} logged to Row {row_idx}")

                # --- CHECK 2: EXHAUSTION / UNWIND ---
                elif state["state"] == "IGNITED":
                    state["peak_iv"] = max(state["peak_iv"], metrics["Front_OTM_Call_IV"])
                    state["peak_price"] = max(state["peak_price"], eq["price"])
                    state["last_price"] = eq["price"]
                    state["last_pct"] = eq["pct_chg"]

                    iv_drop_from_peak = state["peak_iv"] - metrics["Front_OTM_Call_IV"]
                    ask_flow_collapsed = metrics["Ask_Side_Call_Pct"] <= BID_SHIFT_UNWIND_PCT

                    if iv_drop_from_peak >= IV_CRUSH_UNWIND_PCT or ask_flow_collapsed:
                        alert_id = f"GS-{now_et.strftime('%Y%m%d-%H%M%S')}-{ticker}-UNW"
                        payload = {
                            "Alert_ID": alert_id,
                            "Date": date_str,
                            "Timestamp_ET": ts_str,
                            "Ticker": ticker,
                            "Signal_Type": "EXHAUSTION",
                            "Alert_Price": eq["price"],
                            "Intraday_Pct_Change": eq["pct_chg"],
                            "RVOL_5m": eq["rvol_5m"],
                            "IV_Delta_From_Open_Pct": iv_delta_pct,
                            "Rule_Version": RULE_VERSION,
                            **metrics,
                        }
                        sheets.append_alert(payload)
                        sheets.backfill_unwind(state["ignition_row"], ts_str, eq["price"])
                        send_discord_alert(payload)

                        state["state"] = "UNWOUND"
                        state["last_alert_ts"] = time.time()
                        print(f"[EXHAUSTION] {ticker} @ ${eq['price']:.2f} (backfilled row {state['ignition_row']})")

            time.sleep(60)

        except Exception as e:
            print(f"[LOOP ERROR] {e}")
            time.sleep(15)


if __name__ == "__main__":
    run_scanner()
