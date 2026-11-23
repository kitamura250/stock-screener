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
MAX_EXIT_DAYS = 15          # レッドゾーン離脱後、何営業日以内を対象とするか

# 定点観測銘柄（条件合致に関わらず毎日末尾に表示）
WATCH_CODES = ["7203", "6758", "6857", "8035", "5803"]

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
    exit_hits = []
    trend_hits = []
    watch_results = []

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

                info = ticker_map[ticker]
                is_watch = info["code"] in WATCH_CODES

                today = df.iloc[-1]
                close_price = float(today["Close"])
                open_price = float(today["Open"])
                high_price = float(today["High"])
                low_price = float(today["Low"])
                volume = float(today["Volume"])

                turnover_oku = (close_price * volume) / 1e8
                avg_vol_20 = df["Volume"].iloc[-21:-1].mean()
                vol_ratio = (volume / avg_vol_20) if avg_vol_20 > 0 else 0.0

                day_range = high_price - low_price
                close_pos = (close_price - low_price) / day_range if day_range > 0 else 0.5
                is_bullish_close = (close_price >= open_price) and (close_pos >= 0.6)

                has_inst_buying = (
                    turnover_oku >= MIN_TURNOVER_OKU and
                    vol_ratio >= VOLUME_SURGE_RATIO and
                    is_bullish_close
                )

                if not is_watch and not has_inst_buying:
                    continue

                sig_series = calc_signal_series(df)
                current_sig = int(sig_series.iloc[-1])
                is_red_zone = current_sig >= RED_ZONE_THRESHOLD

                days_since_exit = None
                if not is_red_zone:
                    recent_sigs = sig_series.iloc[-31:-1]
                    for offset, val in enumerate(reversed(recent_sigs.values), start=1):
                        if val >= RED_ZONE_THRESHOLD:
                            days_since_exit = offset
                            break

                record = {
                    "code": info["code"],
                    "name": info["name"],
                    "market": info["market"],
                    "date": df.index[-1].strftime("%Y-%m-%d"),
                    "close": int(round(close_price)),
                    "sig": current_sig,
                    "is_red_zone": is_red_zone,
                    "exit_days": days_since_exit,
                    "turnover": round(turnover_oku, 1),
                    "vol_ratio": round(vol_ratio, 2),
                    "inst_buying": has_inst_buying
                }

                if is_watch:
                    watch_results.append(record)

                if has_inst_buying and not is_red_zone:
                    if days_since_exit is not None and days_since_exit <= MAX_EXIT_DAYS:
                        exit_hits.append(record)
                    elif current_sig <= 2:
                        trend_hits.append(record)

            except Exception:
                continue

    exit_hits.sort(key=lambda x: x["vol_ratio"], reverse=True)
    trend_hits.sort(key=lambda x: x["vol_ratio"], reverse=True)
    watch_results.sort(key=lambda x: WATCH_CODES.index(x["code"]))

    print(f"解析完了: 本命={len(exit_hits)}件, 参考={len(trend_hits)}件, 定点観測={len(watch_results)}件")
    send_gmail(exit_hits, trend_hits, watch_results)

# ==========================================
# 5. Gmail送信処理（TO_EMAIL対応）
# ==========================================
def send_gmail(exit_hits, trend_hits, watch_results):
    gmail_user = os.environ["GMAIL_USER"]
    gmail_pass = os.environ["GMAIL_APP_PASSWORD"]
    to_email = os.environ.get("TO_EMAIL") or gmail_user
    
    print(f"Gmail送信開始: From={gmail_user} -> To={to_email}")
    
    jst = timezone(timedelta(hours=9))
    today_str = datetime.now(jst).strftime("%Y/%m/%d")
    subject = f"【東証全銘柄スキャン】警戒シグナル抜け・機関買いレポート（{today_str}）"

    lines = [
        f"東証全銘柄（プライム・スタンダード・グロース）の自動スクリーニング結果です。",
        f"■ 共通フィルター：売買代金 {MIN_TURNOVER_OKU}億円以上 ／ 出来高20日平均 {VOLUME_SURGE_RATIO}倍以上 ／ 陽線高値引け",
        "=" * 60,
        f"\n★【本命】レッドゾーン離脱後の反発＋機関買い（{len(exit_hits)}銘柄）\n"
    ]

    if not exit_hits:
        lines.append("本日、該当銘柄はありませんでした。\n")
    else:
        for s in exit_hits:
            lines.append(
                f"・[{s['code']}] {s['name']} ({s['market']}) | 終値:{s['close']}円 | "
                f"離脱後 {s['exit_days']}日目 (現シグナル:{s['sig']}/10) | "
                f"売買代金:{s['turnover']}億 | 出来高:{s['vol_ratio']}倍"
            )

    lines.append("\n" + "=" * 60)
    lines.append(f"\n◆【参考】完全上昇トレンド（シグナル0〜2個）＋機関買い（{len(trend_hits)}銘柄）\n")

    if not trend_hits:
        lines.append("本日、該当銘柄はありませんでした。\n")
    else:
        for s in trend_hits[:30]:
            lines.append(
                f"・[{s['code']}] {s['name']} ({s['market']}) | 終値:{s['close']}円 | "
                f"シグナル:{s['sig']}/10 | 売買代金:{s['turnover']}億 | 出来高:{s['vol_ratio']}倍"
            )

    lines.append("\n" + "=" * 60)
    lines.append("\n■【定点観測】指定銘柄の最新ステータス\n")
    for s in watch_results:
        zone = "警戒中" if s["is_red_zone"] else "安全圏"
        exit_txt = "レッドゾーン滞在中" if s["is_red_zone"] else (f"離脱後{s['exit_days']}日目" if s["exit_days"] else "離脱歴なし")
        inst_txt = "★機関買い" if s["inst_buying"] else "-"
        lines.append(
            f"・[{s['code']}] {s['name']} | {zone} (シグナル:{s['sig']}/10, {exit_txt}) | "
            f"終値:{s['close']}円 | 出来高:{s['vol_ratio']}倍 | {inst_txt}"
        )

    body = "\n".join(lines)
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = gmail_user
    msg["To"] = to_email

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(gmail_user, gmail_pass)
        server.send_message(msg)
    print("Gmail送信完了！")

if __name__ == "__main__":
    run_screening()
