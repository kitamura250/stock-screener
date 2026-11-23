import os
import re
import io
import smtplib
from urllib.parse import urljoin
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage
from datetime import datetime, timedelta, timezone
import pandas as pd
import yfinance as yf
import requests
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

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
# 4. グラフ画像生成処理（レッドゾーン赤色表示付き）
# ==========================================
def create_summary_chart(today_str, exit_inst_hits, exit_only_hits, trend_inst_hits):
    # 上位銘柄（最大4銘柄）のレッドゾーン推移チャートを描画するかどうか判定
    chart_candidates = exit_inst_hits if len(exit_inst_hits) > 0 else exit_only_hits
    featured_stocks = chart_candidates[:4]
    has_subcharts = len(featured_stocks) > 0

    if has_subcharts:
        fig = plt.figure(figsize=(12, 8.8), dpi=130)
        gs = fig.add_gridspec(3, 2, height_ratios=[1.1, 1.0, 1.0], hspace=0.45, wspace=0.25)
    else:
        fig = plt.figure(figsize=(12, 4.6), dpi=130)
        gs = fig.add_gridspec(1, 2, wspace=0.25)

    fig.patch.set_facecolor("#ffffff")

    # --- 上段左：カテゴリー別ヒット件数 ---
    ax1 = fig.add_subplot(gs[0, 0])
    labels = ["Exit + Inst\n(Main)", "Signal Exit\n(<=15d)", "Uptrend + Inst\n(Ref)"]
    counts = [len(exit_inst_hits), len(exit_only_hits), len(trend_inst_hits)]
    colors = ["#d93025", "#e8710a", "#188038"]

    bars = ax1.bar(labels, counts, color=colors, width=0.48)
    ax1.set_title("Screening Hit Counts (" + today_str + ")", fontsize=11, fontweight="bold", pad=10)
    ax1.set
