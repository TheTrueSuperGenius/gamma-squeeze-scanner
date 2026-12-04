import os
import gspread
from google.oauth2.credentials import Credentials

TOKEN_URI = "https://oauth2.googleapis.com/token"
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]


class GammaSheetsLogger:
    def __init__(self):
        sheet_id = os.getenv("GAMMA_SHEET_ID")
        client_id = os.getenv("GOOGLE_OAUTH_CLIENT_ID")
        client_secret = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET")
        refresh_token = os.getenv("GOOGLE_OAUTH_REFRESH_TOKEN")

        if not all([sheet_id, client_id, client_secret, refresh_token]):
            raise ValueError("Missing GAMMA_SHEET_ID or GOOGLE_OAUTH_* env vars.")

        creds = Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri=TOKEN_URI,
            client_id=client_id,
            client_secret=client_secret,
            scopes=SCOPES,
        )
        client = gspread.authorize(creds)
        self.sheet = client.open_by_key(sheet_id).worksheet("Alert_Log")

    def append_alert(self, data: dict) -> int:
        """Appends a new IGNITION or EXHAUSTION row and returns the inserted row index."""
        next_row = len(self.sheet.col_values(1)) + 1

        day_formula = f'=TEXT(B{next_row}, "ddd")'
        wall_dist_formula = f'=IFERROR((L{next_row}-G{next_row})/G{next_row}, "")'
        mfe_formula = f'=IFERROR((T{next_row}-G{next_row})/G{next_row}, "")'
        mae_formula = f'=IFERROR((V{next_row}-G{next_row})/G{next_row}, "")'
        eod_ret_formula = f'=IFERROR((X{next_row}-G{next_row})/G{next_row}, "")'
        unwind_ret_formula = f'=IFERROR((AA{next_row}-G{next_row})/G{next_row}, "")'
        grade_formula = f'=IF(X{next_row}="", "PENDING", IF(Y{next_row}>0.015, "WIN", IF(Y{next_row}<-0.015, "LOSS", "SCRATCH")))'

        row = [
            data["Alert_ID"],
            data["Date"],
            data["Timestamp_ET"],
            day_formula,
            data["Ticker"],
            data["Signal_Type"],
            round(data["Alert_Price"], 2),
            round(data["Intraday_Pct_Change"] / 100, 4),
            round(data["RVOL_5m"], 2),
            round(data["Net_GEX_Dollars"], 0),
            round(data["Zero_Gamma_Level"], 2),
            round(data["Call_Wall_Strike"], 2),
            wall_dist_formula,
            round(data["Ask_Side_Call_Pct"] / 100, 4),
            round(data["Front_OTM_Call_IV"] / 100, 4),
            round(data["IV_Delta_From_Open_Pct"] / 100, 4),
            round(data["Vol_OI_Ratio"], 2),
            round(data["Target_Strike"], 2),
            round(data["Bid_Ask_Spread_Pct"] / 100, 4),
            "",
            mfe_formula,
            "",
            mae_formula,
            "",
            eod_ret_formula,
            "",
            "",
            unwind_ret_formula,
            grade_formula,
            data["Rule_Version"],
        ]

        self.sheet.append_row(row, value_input_option="USER_ENTERED")
        return next_row

    def backfill_unwind(self, ignition_row: int, unwind_ts: str, unwind_price: float):
        """Updates columns Z and AA on the original IGNITION row when EXHAUSTION fires."""
        if not ignition_row:
            return
        self.sheet.update(
            f"Z{ignition_row}:AA{ignition_row}",
            [[unwind_ts, round(unwind_price, 2)]],
            value_input_option="USER_ENTERED",
        )