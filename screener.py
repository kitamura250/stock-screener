import os
import re
import smtplib
import urllib.request
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage
from email.header import Header
import pandas as pd
import numpy as np
import yfinance as yf
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.font_manager as fm
from datetime import datetime, timedelta, timezone

# ==========================================
# 設定項目
# ==========================================
GMAIL_USER = os.environ.get("GMAIL_USER")
GMAIL_APP_PASS = os.environ.get("GMAIL_APP_PASS")
TO_EMAIL = os.environ.get("TO_EMAIL", GMAIL_USER)

# 流動性フィルター：20日平均売買代金（億円）未満の銘柄を除外
MIN_TURNOVER_OKU = 3.0
# 個別チャート画像を生成する上位銘柄数（最大件数）
MAX_INDIVIDUAL_CHARTS = 6

# 日本語フォントの設定
font_candidates = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
]
for fp in font_candidates:
    if os.path.exists(fp):
        fm.fontManager.addfont(fp)
        plt.rcParams["font.family"] = fm.FontProperties(fname=fp).get_name()
        break
plt.rcParams["axes.unicode_minus"] = False

def get_tse_stock_list():
    headers = {"User-Agent": "Mozilla/5.0"}
    page_url = "https://www.jpx.co.jp/markets/statistics-equities/misc/01.html"
    
    req = urllib.request.Request(page_url, headers=headers)
    html = urllib.request.urlopen(req).read().decode("utf-8", errors="ignore")
    
    match = re.search(r'href="([^"]+\.xlsx?)"', html)
    if match:
        xls_path = match.group(1)
        xls_url = xls_path if xls_path.startswith("http") else "https://www.jpx.co.jp" + xls_path
    else:
        xls_url = "https://www.jpx.co.jp/markets/statistics-equities/misc/tvdivq0000001vg2-att/data_j.xls"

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

    # 流動性チェック（20日平均売買代金 & 当日売買代金）
    daily_turnover_oku = (close * volume) / 100_000_000
    avg_turnover_20d = float(daily_turnover_oku.iloc[-20:].mean())
    today_turnover_oku = float(daily_turnover_oku.iloc[-1])

    if avg_turnover_20d < MIN_TURNOVER_OKU and today_turnover_oku < MIN_TURNOVER_OKU:
        return None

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

    inst_tags = []
    if vol_ratio >= 2.0 and (c_now > o_now or c_now > prev_close):
        inst_tags.append(f"出来高急増({vol_ratio:.1f}倍)")
    if today_turnover_oku >= 10.0:
        inst_tags.append(f"代金{int(today_turnover_oku)}億")
    day_range = h_now - l_now
    if day_range > 0 and ((c_now - l_now) / day_range) >= 0.8 and c_now > prev_close:
        inst_tags.append("高値引け")

    pct_change = ((c_now - prev_close) / prev_close) * 100

    # チャート描画用の直近80営業日データを保持
    chart_df = pd.DataFrame({
        "Open": open_p,
        "High": high,
        "Low": low,
        "Close": close,
        "Volume": volume,
        "MA20": ma20,
        "MA60": ma60,
        "MA100": ma100,
        "Warnings": daily_warnings
    }).iloc[-80:].copy()

    return {
        "warnings": today_warnings,
        "yesterday_warnings": yesterday_warnings,
        "days_since_redzone": days_since_redzone,
        "is_day1_exit": is_day1_exit,
        "inst_signs": " / ".join(inst_tags) if inst_tags else "なし",
        "has_strong_inst": (vol_ratio >= 2.0 and today_turnover_oku >= 5.0 and c_now > prev_close),
        "close": round(c_now, 1),
        "pct_change": round(pct_change, 2),
        "turnover_oku": round(today_turnover_oku, 1),
        "vol_ratio": round(vol_ratio, 2),
        "chart_df": chart_df
    }

def create_dashboard_image(all_analyzed, df_zero, df_day1, date_str, filename="dashboard.png"):
    """① 全体サマリーグラフ（3パネル構成）を生成"""
    fig, axes = plt.subplots(3, 1, figsize=(8, 12), dpi=130)
    fig.patch.set_facecolor("#ffffff")

    # パネル1: 警戒シグナル数（0〜10）の全体分布
    ax1 = axes[0]
    counts = [all_analyzed.count(i) for i in range(11)]
    colors = ["#2e7d32" if i == 0 else ("#66bb6a" if i <= 4 else "#e53935") for i in range(11)]
    bars = ax1.bar(range(11), counts, color=colors, edgecolor="#333333", linewidth=0.6)
    ax1.set_title(f"【全体地合い】警戒シグナル数別の銘柄分布（流動性基準クリア全{len(all_analyzed)}銘柄）", fontsize=12, fontweight="bold", pad=10)
    ax1.set_xlabel("警戒シグナル数（0:完全上昇 / 5以上:レッドゾーン）", fontsize=10)
    ax1.set_ylabel("銘柄数", fontsize=10)
    ax1.set_xticks(range(11))
    ax1.grid(axis="y", linestyle="--", alpha=0.4)
    for bar, c in zip(bars, counts):
        if c > 0:
            ax1.text(bar.get_x() + bar.get_width()/2, bar.get_height() + max(counts)*0.015, str(c), ha="center", va="bottom", fontsize=9, fontweight="bold")

    # パネル2: 注目銘柄の業種別トップ10
    ax2 = axes[1]
    combined = pd.concat([df_day1, df_zero]).drop_duplicates(subset=["コード"]) if (not df_day1.empty or not df_zero.empty) else pd.DataFrame()
    if not combined.empty:
        sector_counts = combined["業種"].value_counts().head(10).sort_values(ascending=True)
        ax2.barh(sector_counts.index, sector_counts.values, color="#1976d2", height=0.65)
        ax2.set_title("【資金集中セクター】RZ抜け初日 & 警戒0銘柄の業種別ランキング（上位10）", fontsize=12, fontweight="bold", pad=10)
        ax2.set_xlabel("該当銘柄数", fontsize=10)
        ax2.grid(axis="x", linestyle="--", alpha=0.4)
        for i, v in enumerate(sector_counts.values):
            ax2.text(v + 0.1, i, str(v), va="center", fontsize=9, fontweight="bold")
    else:
        ax2.text(0.5, 0.5, "該当銘柄なし", ha="center", va="center", fontsize=12)

    # パネル3: 売買代金 × 前日比上昇率（機関注目マップ）
    ax3 = axes[2]
    if not combined.empty:
        normal = combined[~combined["機関注目"]]
        inst = combined[combined["機関注目"]]
        ax3.scatter(normal["売買代金(億)"], normal["前日比(%)"], color="#78909c", alpha=0.7, s=45, label="通常該当銘柄")
        if not inst.empty:
            ax3.scatter(inst["売買代金(億)"], inst["前日比(%)"], color="#d32f2f", alpha=0.9, s=85, marker="^", label="★機関注目（出来高2倍+）")
            # 上位銘柄にラベル付与
            top_labels = inst.sort_values(by="売買代金(億)", ascending=False).head(6)
            for _, r in top_labels.iterrows():
                ax3.annotate(f"{r['銘柄名'][:6]}", (r["売買代金(億)"], r["前日比(%)"]), fontsize=8.5, fontweight="bold", xytext=(4, 4), textcoords="offset points")
        ax3.set_xscale("log")
        ax3.axhline(0, color="#333333", linewidth=0.8, linestyle="--")
        ax3.set_title("【大口資金マップ】売買代金（対数）× 前日比上昇率(%)", fontsize=12, fontweight="bold", pad=10)
        ax3.set_xlabel("当日売買代金（億円・対数スケール）", fontsize=10)
        ax3.set_ylabel("前日比 (%)", fontsize=10)
        ax3.legend(loc="upper left", fontsize=9)
        ax3.grid(True, which="both", linestyle="--", alpha=0.35)
    else:
        ax3.text(0.5, 0.5, "該当銘柄なし", ha="center", va="center", fontsize=12)

    plt.tight_layout(pad=2.2)
    plt.savefig(filename)
    plt.close(fig)
    return filename

def create_stock_chart_image(row, filename):
    """② 個別銘柄のローソク足＋移動平均線＋レッドゾーン背景＋出来高チャートを生成"""
    df = row["chart_df"]
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(7.5, 5.2), dpi=130, gridspec_kw={"height_ratios": [3, 1]}, sharex=True)
    fig.patch.set_facecolor("#ffffff")

    x = np.arange(len(df))
    dates = [d.strftime("%m/%d") for d in df.index]

    # レッドゾーン（警戒5以上）の背景を薄い赤色で塗る（動画のインジケーターを再現）
    for idx_i, w in enumerate(df["Warnings"]):
        if pd.notna(w) and w >= 5:
            ax1.axvspan(idx_i - 0.5, idx_i + 0.5, color="#ffcdd2", alpha=0.45, lw=0)

    # ローソク足の描画
    for idx_i in range(len(df)):
        o = df["Open"].iloc[idx_i]
        c = df["Close"].iloc[idx_i]
        h = df["High"].iloc[idx_i]
        l = df["Low"].iloc[idx_i]
        color = "#d32f2f" if c >= o else "#1976d2"  # 日本株基準：陽線=赤、陰線=青
        ax1.plot([idx_i, idx_i], [l, h], color=color, linewidth=1.0)
        body_bottom = min(o, c)
        body_height = max(abs(c - o), (h - l) * 0.02)
        ax1.bar(idx_i, body_height, bottom=body_bottom, width=0.6, color=color, edgecolor=color)

    # 移動平均線（20MA, 60MA, 100MA）
    ax1.plot(x, df["MA20"], color="#ff9800", linewidth=1.5, label="20MA")
    ax1.plot(x, df["MA60"], color="#4caf50", linewidth=1.5, label="60MA")
    ax1.plot(x, df["MA100"], color="#9c27b0", linewidth=1.5, label="100MA")

    sign = "+" if row["前日比(%)"] > 0 else ""
    days_label = f"脱出{row['脱出日数']}日目" if isinstance(row["脱出日数"], int) else f"脱出{row['脱出日数']}"
    title_str = (
        f"[{row['コード']}] {row['銘柄名']} ({row['市場']})  終値:{row['終値']}円 ({sign}{row['前日比(%)']}%)\n"
        f"状態: {days_label} (警戒:{row['前日警戒']}→{row['警戒数']}) | 機関: {row['機関サイン']}"
    )
    ax1.set_title(title_str, fontsize=10.5, fontweight="bold", loc="left", pad=8)
    ax1.legend(loc="upper left", fontsize=8.5, ncol=3)
    ax1.grid(True, linestyle="--", alpha=0.35)
    ax1.set_ylabel("株価 (円)", fontsize=9)

    # 出来高バー
    vol_colors = ["#d32f2f" if df["Close"].iloc[i] >= df["Open"].iloc[i] else "#1976d2" for i in range(len(df))]
    ax2.bar(x, df["Volume"] / 10000, color=vol_colors, width=0.6, alpha=0.8)
    ax2.set_ylabel("出来高(万株)", fontsize=8.5)
    ax2.grid(True, linestyle="--", alpha=0.35)

    step = max(1, len(x) // 8)
    ax2.set_xticks(x[::step])
    ax2.set_xticklabels(dates[::step], fontsize=8.5)

    plt.tight_layout()
    plt.savefig(filename)
    plt.close(fig)
    return filename

def main():
    print("1. 東証銘柄リストを取得中...")
    stock_df = get_tse_stock_list()
    tickers = stock_df["ticker"].tolist()

    print("2. 株価データを一括ダウンロード＆解析中...")
    chunk_size = 500
    zero_warning_stocks = []
    day1_exit_stocks = []
    all_warning_counts = []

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

                all_warning_counts.append(res["warnings"])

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
                    "売買代金(億)": res["turnover_oku"],
                    "chart_df": res["chart_df"]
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

    print(f"3. グラフ画像を生成中... (警戒0:{len(df_zero)}件 / RZ抜け初日:{len(df_day1)}件)")
    dashboard_path = create_dashboard_image(all_warning_counts, df_zero, df_day1, today_str)

    # 個別チャート画像を生成する注目上位銘柄を選定（RZ抜け初日優先＋警戒0の機関注目上位）
    top_candidates = []
    if not df_day1.empty:
        d1_sorted = df_day1.sort_values(by=["機関注目", "売買代金(億)"], ascending=[False, False])
        for _, r in d1_sorted.head(3).iterrows():
            top_candidates.append(r)
    if not df_zero.empty:
        df_zero["sort_days"] = df_zero["脱出日数"].apply(lambda x: x if isinstance(x, int) else 999)
        z_sorted = df_zero.sort_values(by=["機関注目", "sort_days", "売買代金(億)"], ascending=[False, True, False])
        for _, r in z_sorted.iterrows():
            if len(top_candidates) >= MAX_INDIVIDUAL_CHARTS:
                break
            if not any(c["コード"] == r["コード"] for c in top_candidates):
                top_candidates.append(r)

    chart_files = []
    for idx, r in enumerate(top_candidates):
        c_path = f"chart_{idx}_{r['コード']}.png"
        create_stock_chart_image(r, c_path)
        chart_files.append((c_path, r))

    send_html_email(df_zero, df_day1, today_str, dashboard_path, chart_files)

def format_stock_html(row):
    sign = "+" if row["前日比(%)"] > 0 else ""
    color = "#d32f2f" if row["前日比(%)"] > 0 else ("#1976d2" if row["前日比(%)"] < 0 else "#333333")
    days_label = f"脱出{row['脱出日数']}日目" if isinstance(row["脱出日数"], int) else f"脱出{row['脱出日数']}"
    badge = '<span style="background:#d32f2f;color:#fff;padding:2px 6px;border-radius:4px;font-size:11px;font-weight:bold;margin-right:4px;">★機関注目</span>' if row["機関注目"] else ""
    return f"""
    <div style="border-bottom:1px solid #eee;padding:8px 0;font-size:13px;line-height:1.5;">
        <div>{badge}<strong>[{row['コード']}] {row['銘柄名']}</strong> <span style="color:#666;font-size:12px;">({row['市場']}/{row['業種']})</span></div>
        <div style="color:#333;">
            終値: <strong>{row['終値']}円</strong> (<span style="color:{color};font-weight:bold;">{sign}{row['前日比(%)']}%</span>) | 
            状態: <strong>{days_label}</strong> (警戒:{row['前日警戒']}→{row['警戒数']}) | 
            機関: <span style="color:#0d47a1;">{row['機関サイン']}</span>
        </div>
    </div>
    """

def send_html_email(df_zero, df_day1, date_str, dashboard_path, chart_files):
    if not GMAIL_USER or not GMAIL_APP_PASS:
        print("メール設定が未入力のため終了します。")
        return

    subject = f"【日本株グラフ分析】警戒0:{len(df_zero)}件 / RZ抜け初日:{len(df_day1)}件 ({date_str})"

    msg = MIMEMultipart("related")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = GMAIL_USER
    msg["To"] = TO_EMAIL

    # リストHTML組み立て
    day1_html = "<p style='color:#666;font-size:13px;'>該当銘柄なし</p>"
    if not df_day1.empty:
        df_day1_sorted = df_day1.sort_values(by=["機関注目", "売買代金(億)"], ascending=[False, False])
        day1_html = "".join(format_stock_html(r) for _, r in df_day1_sorted.iterrows())

    zero_html = "<p style='color:#666;font-size:13px;'>該当銘柄なし</p>"
    if not df_zero.empty:
        df_zero["sort_days"] = df_zero["脱出日数"].apply(lambda x: x if isinstance(x, int) else 999)
        df_zero_sorted = df_zero.sort_values(by=["機関注目", "sort_days", "売買代金(億)"], ascending=[False, True, False])
        zero_html = "".join(format_stock_html(r) for _, r in df_zero_sorted.iterrows())

    # 個別チャートHTML
    charts_html = ""
    for idx, (c_path, r) in enumerate(chart_files):
        charts_html += f"""
        <div style="margin-bottom:16px;border:1px solid #e0e0e0;border-radius:8px;padding:6px;background:#fafafa;">
            <img src="cid:chart_{idx}" style="width:100%;max-width:650px;height:auto;display:block;border-radius:4px;">
        </div>
        """

    html_body = f"""
    <html>
    <body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#222;max-width:680px;margin:0 auto;padding:12px;">
        <h2 style="font-size:17px;border-bottom:2px solid #1976d2;padding-bottom:6px;">■ {date_str} 東証スクリーニング＆チャート分析</h2>
        <p style="font-size:12px;color:#555;">※流動性フィルター適用済み（20日平均または当日売買代金が <strong>{MIN_TURNOVER_OKU}億円以上</strong> の銘柄のみ抽出）</p>

        <h3 style="font-size:15px;background:#e3f2fd;padding:6px 10px;border-left:4px solid #1976d2;">1. マーケット全体サマリーグラフ</h3>
        <div style="margin-bottom:20px;">
            <img src="cid:dashboard" style="width:100%;max-width:650px;height:auto;display:block;border:1px solid #ddd;border-radius:6px;">
        </div>

        <h3 style="font-size:15px;background:#ffebee;padding:6px 10px;border-left:4px solid #d32f2f;">2. 注目上位銘柄の個別チャート（赤背景＝レッドゾーン）</h3>
        {charts_html if charts_html else "<p style='font-size:13px;color:#666;'>チャート対象銘柄なし</p>"}

        <h3 style="font-size:15px;background:#fff3e0;padding:6px 10px;border-left:4px solid #ef6c00;">3. レッドゾーン抜け「1日目（初動）」一覧（全{len(df_day1)}件）</h3>
        {day1_html}

        <h3 style="font-size:15px;background:#e8f5e9;padding:6px 10px;border-left:4px solid #2e7d32;">4. 警戒シグナル「0個（完全上昇トレンド）」一覧（全{len(df_zero)}件）</h3>
        {zero_html}
    </body>
    </html>
    """

    msg.attach(MIMEText(html_body, "html", "utf-8"))

    # ダッシュボード画像埋め込み
    with open(dashboard_path, "rb") as f:
        img_dash = MIMEImage(f.read())
        img_dash.add_header("Content-ID", "<dashboard>")
        img_dash.add_header("Content-Disposition", "inline", filename="dashboard.png")
        msg.attach(img_dash)

    # 個別チャート画像埋め込み
    for idx, (c_path, _) in enumerate(chart_files):
        with open(c_path, "rb") as f:
            img_c = MIMEImage(f.read())
            img_c.add_header("Content-ID", f"<chart_{idx}>")
            img_c.add_header("Content-Disposition", "inline", filename=c_path)
            msg.attach(img_c)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(GMAIL_USER, GMAIL_APP_PASS)
        server.send_message(msg)
    print("グラフ付きHTMLメールの送信が完了しました。")

if __name__ == "__main__":
    main()
