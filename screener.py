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
        raise RuntimeError("JPXのページからdata_j.xlsのリンクが見つかりませんでした。")
        
    excel_url = urljoin(page_url, match.group(1))
    print(f"銘柄一覧ダウンロードURL: {excel_url}")
    
    res = requests.get(excel_url, headers=headers, timeout=30)
    res.raise_for_status()
    df = pd.read_excel(io.BytesIO(res.content))
    print(f"Excel読み込み成功: 全{len(df)}行")
    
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
        raise RuntimeError("内国株式の銘柄が0件でした。")
        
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
    print("JPXから東証全銘柄リストを取得中...")
    ticker_map = get_all_tse_tickers()
    tickers = list(ticker_map.keys())
    print(f"対象銘柄数: {len(tickers)}銘柄")

    chunk_size = 500
    exit_inst_hits = []   # ① 本命：レッドゾーン離脱 ＋ 機関買い
    exit_only_hits = []   # ② 新設：レッドゾーン離脱一覧（機関買い有無問わず）
    trend_inst_hits = []  # ③ 参考：完全上昇トレンド（シグナル0〜2）＋ 機関買い

    for i in range(0, len(tickers), chunk_size):
        chunk = tickers[i:i + chunk_size]
        print(f"データ解析中: {i+1} 〜 {min(i+chunk_size, len(tickers))}件目")
        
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

                # 流動性フィルター（売買代金10億円未満はスキップ）
                turnover_oku = (close_price * volume) / 1e8
                if turnover_oku < MIN_TURNOVER_OKU:
                    continue

                # 10項目の警戒シグナル計算
                sig_series = calc_signal_series(df)
                current_sig = int(sig_series.iloc[-1])
                is_red_zone = current_sig >= RED_ZONE_THRESHOLD

                # 現在レッドゾーン滞在中の銘柄は除外
                if is_red_zone:
                    continue

                # 過去30営業日以内のレッドゾーン離脱日数をカウント
                days_since_exit = None
                recent_sigs = sig_series.iloc[-31:-1]
                for offset, val in enumerate(reversed(recent_sigs.values), start=1):
                    if val >= RED_ZONE_THRESHOLD:
                        days_since_exit = offset
                        break

                # 出来高急増・陽線高値引け（機関買い判定）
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

                # レッドゾーン離脱後（15営業日以内）の判定
                if days_since_exit is not None and days_since_exit <= MAX_EXIT_DAYS:
                    exit_only_hits.append(record)
                    if has_inst_buying:
                        exit_inst_hits.append(record)
                # 離脱銘柄以外で、完全上昇トレンド＋機関買い
                elif has_inst_buying and current_sig <= 2:
                    trend_inst_hits.append(record)

            except Exception:
                continue

    # ソート順の調整
    # 本命＆参考：出来高倍率が高い順
    exit_inst_hits.sort(key=lambda x: x["vol_ratio"], reverse=True)
    trend_inst_hits.sort(key=lambda x: x["vol_ratio"], reverse=True)
    # シグナル抜け一覧：離脱したばかり（日数が少ない）順 → 同じ日数なら売買代金が大きい順
    exit_only_hits.sort(key=lambda x: (x["exit_days"], -x["turnover"]))

    print(f"解析完了: 本命={len(exit_inst_hits)}件, シグナル抜け一覧={len(exit_only_hits)}件, 参考={len(trend_inst_hits)}件")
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
    subject = f"【
