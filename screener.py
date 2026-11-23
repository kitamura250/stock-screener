import os
import re
import smtplib
import urllib.request
from email.mime.text import MIMEText
from email.header import Header
import pandas as pd
import numpy as np
import yfinance as yf
from datetime import datetime, timedelta, timezone

GMAIL_USER = os.environ.get("GMAIL_USER")
GMAIL_APP_PASS = os.environ.get("GMAIL_APP_PASS")
TO_EMAIL = os.environ.get("TO_EMAIL", GMAIL_USER)

def get_tse_stock_list():
    """JPX公式サイトのページから最新のExcelリンクを自動検出して取得する"""
    headers = {"User-Agent": "Mozilla/5.0"}
    page_url = "https://www.jpx.co.jp/markets/statistics-equities/misc/01.html"
    
    req = urllib.request.Request(page_url, headers=headers)
    html = urllib.request.urlopen(req).read().decode("utf-8", errors="ignore")
    
    # ページ内の .xls または .xlsx のリンクを自動検索
    match = re.search(r'href="([^"]+\.xlsx?)"', html)
    if match:
        xls_path = match.group(1)
        xls_url = xls_path if xls_path.startswith("http") else "https://www.jpx.co.jp" + xls_path
    else:
        xls_url = "https://www.jpx.co.jp/markets/statistics-equities/misc/tvdivq0000001vg2-att/data_j.xls"

    print(f"銘柄一覧ダウンロードURL: {xls_url}")
    file_path = "data_j.xls"
    req_xls = urllib.request.Request(xls_url, headers=headers)
    with urllib.request.urlopen(req_xls) as res, open(file_path, "wb") as f:
        f.write(res.read())

    df = pd.read_excel(file_path)
    target_markets = [
        "プライム（内国株式）",
        "スタンダード（内国株式）",
        "グロース（内国株式）"
    ]
    df = df[df["市場・商品区分"].isin(target_markets)].copy()
    df["コード"] = df["コード"].astype(str).str.zfill(4)
    df["ticker"] = df["コード"] + ".T"
    return df[["コード", "銘柄名", "市場・商品区分", "33業種区分", "ticker"]]

def analyze_stock(df_ohlcv):
    if len(df_ohlcv) < 105:
        return None

    open_p = df_ohlcv["Open"]
    close = df_ohlcv["Close"]
    high = df_ohlcv["High"]
    low = df_ohlcv["Low"]
    volume = df_ohlcv["Volume"]

    ma20 = close.rolling(window=20).mean()
    ma60 = close.rolling(window=60).mean()
    ma100 = close.rolling(window=100).mean()

    recent_high = high.rolling(window=5).max()
    prev_high = recent_high.shift(5)
    recent_low = low.rolling(window=5).min()
    prev_low = recent_low.shift(5)

    cond_df = pd.DataFrame(index=df_ohlcv.index)
    cond_df["s1"] = close < ma20
    cond_df["s2"] = close < ma60
    cond_df["s3"] = close < ma100
    cond_df["s4"] = ma20 < ma20.shift(1)
    cond_df["s5"] = ma60 < ma60.shift(1)
    cond_df["s6"] = ma100 < ma100.shift(1)
    cond_df["s7"] = ma20 < ma60
    cond_df["s8"] = ma60 < ma100
    cond_df["s9"] = recent_high < prev_high
    cond_df["s10"] = recent_low < prev_low

    valid_cond = cond_df.iloc[100:].copy()
    if len(valid_cond) < 2:
        return None

    daily_warnings = valid_cond.sum(axis=1)
    today_warnings = int(daily_warnings.iloc[-1])
    yesterday_warnings = int(daily_warnings.iloc[-2])

    days_since_redzone = None
    is_day1_exit = False

    if today_warnings <= 4:
        warnings_list = daily_warnings.tolist()
        count = 0
        found_redzone = False
        for w in reversed(warnings_list):
            if w <= 4:
                count += 1
            else:
                found_redzone = True
                break
        if found_redzone:
            days_since_redzone = count
            if count == 1 and yesterday_warnings >= 5:
                is_day1_exit = True
        else:
            days_since_redzone = f"{count}日以上"

    c_now = float(close.iloc[-1])
    o_now = float(open_p.iloc[-1])
    h_now = float(high.iloc[-1])
    l_now = float(low.iloc[-1])
    v_now = float(volume.iloc[-1])
    prev_close = float(close.iloc[-2])
    
    vol_ma20 = float(volume.iloc[-21:-1].mean()) if len(volume) >= 21 else v_now
    vol_ratio = (v_now / vol_ma20) if vol_ma20 > 0 else 0
    turnover_oku = (c_now * v_now) / 100_000_000

    inst_tags = []
    if vol_ratio >= 2.0 and (c_now > o_now or c_now > prev_close):
        inst_tags.append(f"出来高急増({vol_ratio:.1f}倍)")
    if turnover_oku >= 10.0:
        inst_tags.append(f"代金{int(turnover_oku)}億")
    day_range = h_now - l_now
    if day_range > 0 and ((c_now - l_now) / day_range) >= 0.8 and c_now > prev_close:
        inst_tags.append("高値引け")

    pct_change = ((c_now - prev_close) / prev_close) * 100

    return {
        "warnings": today_warnings,
        "yesterday_warnings": yesterday_warnings,
        "days_since_redzone": days_since_redzone,
        "is_day1_exit": is_day1_exit,
        "inst_signs": " / ".join(inst_tags) if inst_tags else "なし",
        "has_strong_inst": (vol_ratio >= 2.0 and turnover_oku >= 5.0 and c_now > prev_close),
        "close": round(c_now, 1),
        "pct_change": round(pct_change, 2),
        "turnover_oku": round(turnover_oku, 1)
    }

def main():
    print("1. 東証銘柄リストを取得中...")
    stock_df = get_tse_stock_list()
    tickers = stock_df["ticker"].tolist()
    print(f"取得完了: {len(tickers)}銘柄")

    print("2. 株価データを一括ダウンロード＆解析中...")
    chunk_size = 500
    zero_warning_stocks = []
    day1_exit_stocks = []

    for i in range(0, len(tickers), chunk_size):
        chunk = tickers[i:i + chunk_size]
        print(f"処理中: {i+1} 〜 {min(i+chunk_size, len(tickers))} 銘柄目")
        
        data = yf.download(
            chunk,
            period="200d",
            group_by="ticker",
            auto_adjust=True,
            threads=True,
            progress=False
        )

        for ticker in chunk:
            try:
                df_t = data.dropna() if len(chunk) == 1 else data[ticker].dropna()
                res = analyze_stock(df_t)
                if not res:
                    continue

                info = stock_df[stock_df["ticker"] == ticker].iloc[0]
                row_data = {
                    "コード": info["コード"],
                    "銘柄名": info["銘柄名"],
                    "市場": info["市場・商品区分"].replace("（内国株式）", ""),
                    "業種": info["33業種区分"],
                    "終値": res["close"],
                    "前日比(%)": res["pct_change"],
                    "警戒数": res["warnings"],
                    "前日警戒": res["yesterday_warnings"],
                    "脱出日数": res["days_since_redzone"],
                    "機関サイン": res["inst_signs"],
                    "機関注目": res["has_strong_inst"],
                    "売買代金(億)": res["turnover_oku"]
                }

                if res["warnings"] == 0:
                    zero_warning_stocks.append(row_data)

                if res["is_day1_exit"]:
                    day1_exit_stocks.append(row_data)

            except Exception:
                continue

    jst = timezone(timedelta(hours=9))
    today_str = datetime.now(jst).strftime("%Y-%m-%d")

    df_zero = pd.DataFrame(zero_warning_stocks)
    df_day1 = pd.DataFrame(day1_exit_stocks)

    print(f"完了: 警戒0個={len(df_zero)}件 / レッドゾーン抜け1日目={len(df_day1)}件")
    send_email(df_zero, df_day1, today_str)

def format_stock_line(row):
    sign = "+" if row["前日比(%)"] > 0 else ""
    days_label = f"脱出{row['脱出日数']}日目" if isinstance(row["脱出日数"], int) else f"脱出{row['脱出日数']}"
    star = "★機関注目 " if row["機関注目"] else ""
    return (
        f"{star}[{row['コード']}] {row['銘柄名']} ({row['市場']}/{row['業種']})\n"
        f"   終値: {row['終値']}円 ({sign}{row['前日比(%)']}%) | 状態: {days_label} (警戒:{row['前日警戒']}→{row['警戒数']}) | 機関: {row['機関サイン']}"
    )

def send_email(df_zero, df_day1, date_str):
    subject = f"【日本株スクリーニング】警戒0:{len(df_zero)}件 / RZ抜け初日:{len(df_day1)}件 ({date_str})"
    
    lines = [
        f"■ {date_str} 東証全銘柄テクニカルスクリーニング結果",
        "※「★機関注目」は出来高2倍以上＋売買代金5億円以上＋上昇を満たす大口参入候補です。",
        "=" * 65,
        f"\n【1】レッドゾーン抜け「1日目（初動）」銘柄（全{len(df_day1)}件）",
        "条件: 前日警戒5個以上 → 当日4個以下へ転換（機関注目・売買代金順）",
        "-" * 65
    ]

    if df_day1.empty:
        lines.append("該当銘柄なし")
    else:
        df_day1_sorted = df_day1.sort_values(by=["機関注目", "売買代金(億)"], ascending=[False, False])
        for _, row in df_day1_sorted.iterrows():
            lines.append(format_stock_line(row))

    lines.extend([
        "\n" + "=" * 65,
        f"\n【2】警戒シグナル「0個（完全上昇トレンド）」銘柄（全{len(df_zero)}件）",
        "条件: 10項目すべてクリア（機関注目・脱出日数が浅い順）",
        "-" * 65
    ])

    if df_zero.empty:
        lines.append("該当銘柄なし")
    else:
        df_zero["sort_days"] = df_zero["脱出日数"].apply(lambda x: x if isinstance(x, int) else 999)
        df_zero_sorted = df_zero.sort_values(by=["機関注目", "sort_days", "売買代金(億)"], ascending=[False, True, False])
        for _, row in df_zero_sorted.iterrows():
            lines.append(format_stock_line(row))

    body = "\n".join(lines)

    if not GMAIL_USER or not GMAIL_APP_PASS:
        print("メール設定が未入力のためコンソール出力のみ行います。")
        print(body)
        return

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = GMAIL_USER
    msg["To"] = TO_EMAIL

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(GMAIL_USER, GMAIL_APP_PASS)
        server.send_message(msg)
    print("メール送信が完了しました。")

if __name__ == "__main__":
    main()
