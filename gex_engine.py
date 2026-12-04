import os
import json
import time
import requests
import numpy as np
import pandas as pd
from datetime import datetime, timedelta


class SchwabGEXEngine:
    def __init__(self):
        self.app_key = os.getenv("SCHWAB_APP_KEY")
        self.app_secret = os.getenv("SCHWAB_APP_SECRET")
        self.token_url = os.getenv("SCHWAB_TOKEN_JSON_URL")  # Optional remote JSON URL (e.g., private Gist/R2)
        self.access_token = None
        self.token_expiry = 0

    def _get_access_token(self) -> str:
        if self.access_token and time.time() < self.token_expiry - 60:
            return self.access_token

        # Load refresh token from remote sync URL if configured, else fallback to env var
        if self.token_url:
            resp = requests.get(self.token_url, timeout=10)
            resp.raise_for_status()
            token_data = resp.json()
            refresh_token = token_data["refresh_token"]
        else:
            refresh_token = os.getenv("SCHWAB_REFRESH_TOKEN")

        auth_resp = requests.post(
            "https://api.schwabapi.com/v1/oauth/token",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            auth=(self.app_key, self.app_secret),
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
            timeout=10,
        )
        auth_resp.raise_for_status()
        creds = auth_resp.json()
        self.access_token = creds["access_token"]
        self.token_expiry = time.time() + creds.get("expires_in", 1800)
        return self.access_token

    def analyze_ticker(self, ticker: str, spot_price: float) -> dict | None:
        """Pulls 0DTE-5DTE chain ±15% from spot and computes GEX, Call Wall, IV, and Ask-side proxy."""
        token = self._get_access_token()
        to_date = (datetime.utcnow() + timedelta(days=5)).strftime("%Y-%m-%d")

        resp = requests.get(
            "https://api.schwabapi.com/marketdata/v1/chains",
            headers={"Authorization": f"Bearer {token}"},
            params={
                "symbol": ticker,
                "contractType": "ALL",
                "strikeCount": 30,
                "includeUnderlyingQuote": "TRUE",
                "toDate": to_date,
            },
            timeout=10,
        )
        if resp.status_code != 200:
            return None

        chain = resp.json()
        calls, puts = [], []

        for exp_map, target_list in [(chain.get("callExpDateMap", {}), calls), (chain.get("putExpDateMap", {}), puts)]:
            for exp_str, strikes in exp_map.items():
                for strike_str, contracts in strikes.items():
                    c = contracts[0]
                    target_list.append({
                        "strike": float(strike_str),
                        "gamma": c.get("gamma", 0.0) or 0.0,
                        "oi": c.get("openInterest", 0) or 0,
                        "vol": c.get("totalVolume", 0) or 0,
                        "iv": c.get("volatility", 0.0) or 0.0,
                        "bid": c.get("bid", 0.0) or 0.0,
                        "ask": c.get("ask", 0.0) or 0.0,
                        "last": c.get("last", 0.0) or 0.0,
                    })

        if not calls:
            return None

        df_c = pd.DataFrame(calls)
        df_p = pd.DataFrame(puts) if puts else pd.DataFrame(columns=df_c.columns)

        # Dealer GEX ($ per 1% move): Calls = +Gamma, Puts = -Gamma
        df_c["gex"] = df_c["gamma"] * df_c["oi"] * 100 * (spot_price ** 2) * 0.01
        df_p["gex"] = -df_p["gamma"] * df_p["oi"] * 100 * (spot_price ** 2) * 0.01 if not df_p.empty else 0.0

        net_gex = df_c["gex"].sum() + (df_p["gex"].sum() if not df_p.empty else 0.0)

        # Call Wall = Strike above spot with max Call GEX
        otm_calls = df_c[df_c["strike"] >= spot_price].copy()
        if otm_calls.empty:
            return None

        call_wall_row = otm_calls.loc[otm_calls["gex"].idxmax()]
        call_wall_strike = float(call_wall_row["strike"])

        # Zero-Gamma Flip approximation (strike nearest where cumulative GEX crosses zero)
        all_strikes = pd.concat([df_c[["strike", "gex"]], df_p[["strike", "gex"]]]).groupby("strike")["gex"].sum().sort_index()
        cum_gex = all_strikes.cumsum()
        zero_gamma = float(cum_gex.abs().idxmin())

        # Target OTM Calls (2% to 8% above spot)
        target_band = otm_calls[(otm_calls["strike"] >= spot_price * 1.015) & (otm_calls["strike"] <= spot_price * 1.08)]
        if target_band.empty:
            target_band = otm_calls.head(3)

        # Ask-Side Flow Proxy: fraction of volume where last trade >= mid-point toward ask
        def ask_weight(row):
            if row["ask"] <= row["bid"] or row["vol"] == 0:
                return 0.0
            pos = (row["last"] - row["bid"]) / (row["ask"] - row["bid"])
            return row["vol"] if pos >= 0.65 else 0.0

        total_target_vol = target_band["vol"].sum()
        if total_target_vol == 0:
            return None

        ask_vol = target_band.apply(ask_weight, axis=1).sum()
        ask_side_pct = (ask_vol / total_target_vol) * 100.0

        # Highest Vol/OI strike in target band
        target_band = target_band.copy()
        target_band["vol_oi"] = target_band["vol"] / target_band["oi"].replace(0, np.nan)
        best_contract = target_band.sort_values("vol", ascending=False).iloc[0]

        spread_pct = ((best_contract["ask"] - best_contract["bid"]) / best_contract["ask"] * 100.0) if best_contract["ask"] > 0 else 99.0
        vol_oi_ratio = float(best_contract["vol_oi"]) if pd.notna(best_contract["vol_oi"]) else 0.0

        return {
            "Net_GEX_Dollars": float(net_gex),
            "Zero_Gamma_Level": zero_gamma,
            "Call_Wall_Strike": call_wall_strike,
            "Call_Wall_Dist_Pct": ((call_wall_strike - spot_price) / spot_price) * 100.0,
            "Ask_Side_Call_Pct": float(ask_side_pct),
            "Front_OTM_Call_IV": float(best_contract["iv"]),
            "Vol_OI_Ratio": vol_oi_ratio,
            "Target_Strike": float(best_contract["strike"]),
            "Bid_Ask_Spread_Pct": float(spread_pct),
        }
