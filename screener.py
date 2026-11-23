import os
import re
import io
import smtplib
from urllib.parse import urljoin
from email.mime.text import MIMEText
from datetime import datetime, timedelta, timezone
import pandas as pd
import yfinance as yf
import requests

# ==========================================
# 1. 設定エリア
# ==========================================
RED_ZONE_THRESHOLD = 5      # 10項目中何個以上でレッドゾーン（警戒圏）とするか
MIN_TURNOVER_OKU = 10.0     # 最低売買代金（億円）
VOLUME_SURGE_RATIO = 1.5    # 出来高急増倍率（前日までの20日平均比）
MAX_EXIT_DAYS = 15          # レッドゾーン離脱後、何営業日以内を一覧に載せるか

# ==========================================
# 2. JPX公式サイトから東証全銘柄リストを自動取得
# ==========================================
def get_all_tse_tickers():
    page_url = "https://www.jpx.co.jp/markets/statistics-equities/misc/01.html"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }

    page_res = requests.get(page_url, headers=headers, timeout=30)
    page_res.raise_for_status()
    page_res.encoding = page_res.apparent_encoding

    match = re.search(r'href=["\']([^"\']*data_j\.xlsx?)["\']', page_res.text)
    if not match:
        raise RuntimeError("JPX link not found")

    excel_url = urljoin(page_url, match.group(1))
    print("URL:", excel_url)

    res = requests.get(excel_url, headers=headers, timeout=30)
    res.raise_for_status()
    df = pd.read_excel(io.BytesIO(res.content))

    market_col = [c for c in df.columns if "市場" in str(c)][0]
    code_col = [c for c in df.columns if "コード" in str(c)][0]
    name_col = [c for c in df.columns if "銘柄名" in str(c)][0]

    df_stocks = df[df[market_col].astype(str).str.contains("内国株式", na=False)].copy()

    ticker_map = {}
    for _, row in df_stocks.iterrows():
        raw_code = str(row[code_col]).strip().replace(".0", "")
        code = raw_code.zfill(4) if raw_code.isdigit() else raw_code
        name = str(row[name_col]).strip()
        market = str(row[market_col]).replace("（内国株式）", "")
        ticker_map[f"{code}.T"] = {"code": code, "name": name, "market": market}

    if len(ticker_map) == 0:
        raise RuntimeError("0 tickers found")

    return ticker_map

# ==========================================
# 3. 10項目の警戒シグナル計算ロジック
# ==========================================
def calc_signal_series(df):
    close = df["Close"]
    high = df["High"]
    low = df["Low"]

    ma20 = close.rolling(20).mean()
    ma60 = close.rolling(60).mean()
    ma100 = close.rolling(100).mean()

    s1 = (close < ma20).astype(int)
    s2 = (close < ma60).astype(int)
    s3 = (close < ma100).astype(int)
    s4 = (ma20 < ma20.shift(1)).astype(int)
    s5 = (ma60 < ma60.shift(1)).astype(int)
    s6 = (ma100 < ma100.shift(1)).astype(int)
    s7 = (ma20 < ma60).astype(int)
    s8 = (ma60 < ma100).astype(int)
    s9 = (high < high.shift(5)).astype(int)
    s10 = (low < low.shift(5)).astype(int)

    return s1 + s2 + s3 + s4 + s5 + s6 + s7 + s8 + s9 + s10

# ==========================================
# 4. 全銘柄スクリーニング実行
# ==========================================
def run_screening():
    print("Fetching TSE tickers...")
    ticker_map = get_all_tse_tickers()
    tickers = list(ticker_map.keys())
    print("Total tickers:", len(tickers))

    chunk_size = 500
    exit_inst_hits = []
    exit_only_hits = []
    trend_inst_hits = []

    for i in range(0, len(tickers), chunk_size):
        chunk = tickers[i:i + chunk_size]
        print(f"Scanning {i+1} to {min(i+chunk_size, len(tickers))}")

        data = yf.download(
            chunk,
            period="8mo",
            interval="1d",
            group_by="ticker",
            threads=True,
            progress=False
        )

        for ticker in chunk:
            try:
                if ticker not in data or data[ticker].dropna().empty:
                    continue
                df = data[ticker].dropna()
                if len(df) < 105:
                    continue

                today = df.iloc[-1]
                close_price = float(today["Close"])
                open_price = float(today["Open"])
                high_price = float(today["High"])
                low_price = float(today["Low"])
                volume = float(today["Volume"])

                turnover_oku = (close_price * volume) / 1e8
                if turnover_oku < MIN_TURNOVER_OKU:
                    continue

                sig_series = calc_signal_series(df)
                current_sig = int(sig_series.iloc[-1])

                if current_sig >= RED_ZONE_THRESHOLD:
                    continue

                days_since_exit = None
                recent_sigs = sig_series.iloc[-31:-1]
                for offset, val in enumerate(reversed(recent_sigs.values), start=1):
                    if val >= RED_ZONE_THRESHOLD:
                        days_since_exit = offset
                        break

                avg_vol_20 = df["Volume"].iloc[-21:-1].mean()
                vol_ratio = (volume / avg_vol_20) if avg_vol_20 > 0 else 0.0
                day_range = high_price - low_price
                close_pos = (close_price - low_price) / day_range if day_range > 0 else 0.5
                is_bullish_close = (close_price >= open_price) and (close_pos >= 0.6)

                has_inst_buying = (
                    vol_ratio >= VOLUME_SURGE_RATIO and
                    is_bullish_close
                )

                info = ticker_map[ticker]
                record = {
                    "code": info["code"],
                    "name": info["name"],
                    "market": info["market"],
                    "close": int(round(close_price)),
                    "sig": current_sig,
                    "exit_days": days_since_exit,
                    "turnover": round(turnover_oku, 1),
                    "vol_ratio": round(vol_ratio, 2),
                    "inst_buying": has_inst_buying
                }

                if days_since_exit is not None and days_since_exit <= MAX_EXIT_DAYS:
                    exit_only_hits.append(record)
                    if has_inst_buying:
                        exit_inst_hits.append(record)
                elif has_inst_buying and current_sig <= 2:
                    trend_inst_hits.append(record)

            except Exception:
                continue

    exit_inst_hits.sort(key=lambda x: x["vol_ratio"], reverse=True)
    trend_inst_hits.sort(key=lambda x: x["vol_ratio"], reverse=True)
    exit_only_hits.sort(key=lambda x: (x["exit_days"], -x["turnover"]))

    print(f"Done: inst={len(exit_inst_hits)}, exit={len(exit_only_hits)}, trend={len(trend_inst_hits)}")
    send_gmail(exit_inst_hits, exit_only_hits, trend_inst_hits)

# ==========================================
# 5. Gmail送信処理
# ==========================================
def send_gmail(exit_inst_hits, exit_only_hits, trend_inst_hits):
    gmail_user = os.environ["GMAIL_USER"]
    gmail_pass = os.environ["GMAIL_APP_PASSWORD"]
    to_email = os.environ.get("TO_EMAIL") or gmail_user

    jst = timezone(timedelta(hours=9))
    today_str = datetime.now(jst).strftime("%Y/%m/%d")
    subject = "【東証全銘柄】シグナル抜け・機関買いレポート (" + today_str + ")"

    lines = []
    lines.append("東証全銘柄スクリーニング結果 (" + today_str + ")")
    lines.append("共通条件: 売買代金 " + str(MIN_TURNOVER_OKU) + "億円以上")
    lines.append("=" * 55)
    lines.append("")
    lines.append("★【本命】レッドゾーン離脱 ＋ 機関買い (" + str(len(exit_inst_hits)) + "銘柄)")
    lines.append("")

    if not exit_inst_hits:
        lines.append("該当銘柄はありませんでした。")
    else:
        for s in exit_inst_hits:
            row = (
                "・[" + s["code"] + "] " + s["name"] + " (" + s["market"] + ") | "
                "終値:" + str(s["close"]) + "円 | "
                "離脱後" + str(s["exit_days"]) + "日目 (現シグナル:" + str(s["sig"]) + "/10) | "
                "売買代金:" + str(s["turnover"]) + "億 | 出来高:" + str(s["vol_ratio"]) + "倍"
            )
            lines.append(row)

    lines.append("")
    lines.append("=" * 55)
    lines.append("")
    lines.append("◎【シグナル抜け一覧】離脱後 " + str(MAX_EXIT_DAYS) + "日以内 (全" + str(len(exit_only_hits)) + "銘柄)")
    lines.append("")

    if not exit_only_hits:
        lines.append("該当銘柄はありませんでした。")
    else:
        for s in exit_only_hits:
            mark = " ★機関買い" if s["inst_buying"] else ""
            row = (
                "・[" + s["code"] + "] " + s["name"] + " (" + s["market"] + ") | "
                "離脱後" + str(s["exit_days"]) + "日目 (現シグナル:" + str(s["sig"]) + "/10) | "
                "終値:" + str(s["close"]) + "円 | 売買代金:" + str(s["turnover"]) + "億 | 出来高:" + str(s["vol_ratio"]) + "倍" + mark
            )
            lines.append(row)

    lines.append("")
    lines.append("=" * 55)
    lines.append("")
    lines.append("◆【参考】完全上昇トレンド(0〜2) ＋ 機関買い (" + str(len(trend_inst_hits)) + "銘柄)")
    lines.append("")

    if not trend_inst_hits:
        lines.append("該当銘柄はありませんでした。")
    else:
        for s in trend_inst_hits[:30]:
            row = (
                "・[" + s["code"] + "] " + s["name"] + " (" + s["market"] + ") | "
                "終値:" + str(s["close"]) + "円 | シグナル:" + str(s["sig"]) + "/10 | "
                "売買代金:" + str(s["turnover"]) + "億 | 出来高:" + str(s["vol_ratio"]) + "倍"
            )
            lines.append(row)

    body = "\n".join(lines)
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = gmail_user
    msg["To"] = to_email

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(gmail_user, gmail_pass)
        server.send_message(msg)
    print("Gmail sent successfully!")

if __name__ == "__main__":
    run_screening()
