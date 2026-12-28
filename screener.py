import os
import re
import io
import html
import json
import math
import smtplib
from pathlib import Path
from collections import Counter
from urllib.parse import urljoin
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage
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
PRE_BREAK_MAX_PCT = 3.0     # 予備軍: 現在値から何%以内の上昇で離脱するかを対象とするか

# 環境変数 SEND_EMAIL で制御（daily_screen.yml 側と連動。未指定時は False）
SEND_EMAIL = os.environ.get("SEND_EMAIL", "false").strip().lower() in ("1", "true", "yes", "on")

DATA_DIR = Path("data")
SIGNALS_JSON = DATA_DIR / "signals.json"
SECTOR_THEME_MAP_PATHS = [DATA_DIR / "sector_theme_map.json", Path("sector_theme_map.json")]

# JSONサイズ肥大化防止用のチャート履歴付与上限（全銘柄のサマリー行は保持）
CHART_TAIL_DAYS = 45
MAX_CHART_EXIT = 100
MAX_CHART_PRE_BREAK = 60
MAX_CHART_NEW_RED = 60
MAX_CHART_TREND = 30


# ==========================================
# 1-2. JSON出力用ユーティリティ
# ==========================================
def safe_round(val, ndigits=1):
    """NaN/InfをNoneに変換し、有効なJSON数値を返す"""
    try:
        f = float(val)
        if not math.isfinite(f):
            return None
        return round(f, ndigits)
    except Exception:
        return None


def load_sector_theme_map():
    """data/sector_theme_map.json を読み込む（なければ空辞書）"""
    for path in SECTOR_THEME_MAP_PATHS:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    print(f"[INFO] 補助辞書を読み込みました: {path} ({len(data)}件)")
                    return data
            except Exception as exc:
                print(f"[WARN] 補助辞書の読み込みをスキップ ({path}): {exc}")
    return {}


def calc_days_in_red(sig_series):
    """直近の連続レッドゾーン滞在営業日数を返す"""
    days = 0
    for val in reversed(sig_series.values):
        if pd.notna(val) and int(val) >= RED_ZONE_THRESHOLD:
            days += 1
        else:
            break
    return days


def build_history_fields(df, sig_series, tail_n=CHART_TAIL_DAYS):
    """チャート描画用の直近時系列フィールドを生成（必要な銘柄のみ移動平均を算出）"""
    ma20_series = df["Close"].rolling(20).mean()
    ma60_series = df["Close"].rolling(60).mean()
    sub_df = df.iloc[-tail_n:]
    sub_ma20 = ma20_series.iloc[-tail_n:]
    sub_ma60 = ma60_series.iloc[-tail_n:]
    sub_sig = sig_series.iloc[-tail_n:]
    return {
        "hist_dates": [d.strftime("%m/%d") for d in sub_df.index],
        "hist_close": [safe_round(v, 1) for v in sub_df["Close"].values],
        "hist_ma20": [safe_round(v, 1) for v in sub_ma20.values],
        "hist_ma60": [safe_round(v, 1) for v in sub_ma60.values],
        "hist_sig": [int(v) if pd.notna(v) else 0 for v in sub_sig.values],
    }


# ==========================================
# 2. JPX公式サイトから東証全銘柄リスト＋33業種区分を自動取得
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

    # 33業種区分の列を特定（33業種コードと誤認しないよう除外）
    sector_cols = [c for c in df.columns if "33業種区分" in str(c)]
    if not sector_cols:
        sector_cols = [c for c in df.columns if "33業種" in str(c) and "コード" not in str(c)]
    if not sector_cols:
        sector_cols = [c for c in df.columns if "業種" in str(c) and "コード" not in str(c)]
    sector_col = sector_cols[0] if sector_cols else None

    df_stocks = df[df[market_col].astype(str).str.contains("内国株式", na=False)].copy()

    ticker_map = {}
    for _, row in df_stocks.iterrows():
        raw_code = str(row[code_col]).strip().replace(".0", "")
        code = raw_code.zfill(4) if raw_code.isdigit() else raw_code
        name = str(row[name_col]).strip()
        market = str(row[market_col]).replace("（内国株式）", "")

        raw_sector = str(row[sector_col]).strip() if sector_col is not None else ""
        sector = "その他" if raw_sector in ("", "nan", "None", "-") else raw_sector

        ticker_map[f"{code}.T"] = {
            "code": code,
            "name": name,
            "market": market,
            "sector": sector,
        }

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
# 3-2. 翌営業日にシグナル抜けする「トリガー価格」のシミュレーション
# ==========================================
def calc_next_day_trigger(df, current_price, max_pct=PRE_BREAK_MAX_PCT):
    """
    明日、現在値から max_pct% 以内の終値（高値・安値も同水準と仮定）になったとき
    警戒シグナルが RED_ZONE_THRESHOLD 未満（離脱）になる最小の価格と上昇率を返す。
    該当しなければ None を返す。
    """
    steps = [p * 0.5 for p in range(0, int(max_pct * 2) + 1)]
    last_date = df.index[-1]
    next_date = last_date + timedelta(days=1)

    for pct in steps:
        test_price = current_price * (1.0 + pct / 100.0)
        sim_row = pd.DataFrame({
            "Open": [test_price],
            "High": [test_price],
            "Low": [test_price],
            "Close": [test_price],
            "Volume": [df["Volume"].iloc[-1]]
        }, index=[next_date])
        sim_df = pd.concat([df.iloc[-105:], sim_row])
        next_sig = int(calc_signal_series(sim_df).iloc[-1])

        if next_sig < RED_ZONE_THRESHOLD:
            return {
                "trigger_price": int(round(test_price)),
                "trigger_pct": round(pct, 1),
                "next_sig": next_sig
            }
    return None


# ==========================================
# 4. グラフ画像生成処理（メール送信時のみ matplotlib を遅延読込）
# ==========================================
def create_summary_chart(today_str, exit_inst_hits, exit_only_hits, trend_inst_hits, pre_break_hits, new_red_hits):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager

    # 日本語フォント設定（Noto Sans CJK JP）
    jp_fonts = [f.fname for f in font_manager.fontManager.ttflist if "Noto Sans CJK" in f.name or "NotoSansCJK" in f.name]
    if jp_fonts:
        font_prop = font_manager.FontProperties(fname=jp_fonts[0])
        plt.rcParams["font.family"] = font_prop.get_name()
    plt.rcParams["axes.unicode_minus"] = False

    chart_candidates = exit_inst_hits if len(exit_inst_hits) > 0 else exit_only_hits
    featured_stocks = chart_candidates[:4]
    has_subcharts = len(featured_stocks) > 0

    if has_subcharts:
        fig = plt.figure(figsize=(12, 9.0), dpi=130)
        gs = fig.add_gridspec(3, 2, height_ratios=[1.1, 1.0, 1.0], hspace=0.48, wspace=0.28)
    else:
        fig = plt.figure(figsize=(12, 4.6), dpi=130)
        gs = fig.add_gridspec(1, 2, wspace=0.28)

    fig.patch.set_facecolor("#ffffff")

    # --- 上段左：カテゴリー別ヒット件数 ---
    ax1 = fig.add_subplot(gs[0, 0])
    labels = ["本命\n(離脱＋機関)", "離脱済み\n(15日以内)", "明日予備軍\n(離脱直前)", "新規警戒入り\n(4以下→5+)", "完全上昇\n(参考＋機関)"]
    counts = [len(exit_inst_hits), len(exit_only_hits), len(pre_break_hits), len(new_red_hits), len(trend_inst_hits)]
    colors = ["#d93025", "#e8710a", "#1a73e8", "#7b1fa2", "#188038"]

    bars = ax1.bar(labels, counts, color=colors, width=0.55)
    ax1.set_title("本日の抽出銘柄数サマリー (" + today_str + ")", fontsize=11, fontweight="bold", pad=10)
    ax1.set_ylabel("銘柄数", fontsize=9.5)
    ax1.grid(axis="y", linestyle="--", alpha=0.4)
    ax1.set_ylim(0, max(counts + [5]) * 1.25)
    ax1.tick_params(axis="x", labelsize=8.5)

    for bar, cnt in zip(bars, counts):
        ax1.text(
            bar.get_x() + bar.get_width() / 2,
            bar.get_height() + (max(counts + [5]) * 0.03),
            str(cnt) + "銘柄",
            ha="center",
            va="bottom",
            fontsize=9.0,
            fontweight="bold"
        )

    # --- 上段右：注目銘柄の売買代金トップ10（億円） ---
    ax2 = fig.add_subplot(gs[0, 1])
    top_stocks = sorted(chart_candidates, key=lambda x: x["turnover"], reverse=True)[:10]

    if top_stocks:
        top_stocks = list(reversed(top_stocks))
        y_labels = [s["code"] + " " + s["name"][:6] + " (" + s["sector"][:4] + ")" for s in top_stocks]
        turnovers = [s["turnover"] for s in top_stocks]
        bar_colors = ["#d93025" if s["inst_buying"] else "#f28b82" for s in top_stocks]

        hbars = ax2.barh(y_labels, turnovers, color=bar_colors, height=0.6)
        ax2.set_title("シグナル抜け銘柄 売買代金トップ10（億円）", fontsize=11, fontweight="bold", pad=10)
        ax2.set_xlabel("売買代金（億円）", fontsize=9.5)
        ax2.grid(axis="x", linestyle="--", alpha=0.4)
        ax2.set_xlim(0, max(turnovers) * 1.28)
        ax2.tick_params(axis="y", labelsize=8.5)

        for bar, val, s in zip(hbars, turnovers, top_stocks):
            ax2.text(
                bar.get_width() + (max(turnovers) * 0.02),
                bar.get_y() + bar.get_height() / 2,
                str(val) + "億 (" + str(s["vol_ratio"]) + "倍)",
                va="center",
                ha="left",
                fontsize=8.5
            )
    else:
        ax2.text(0.5, 0.5, "本日のシグナル抜け銘柄はありません", ha="center", va="center", fontsize=11, color="#666666")
        ax2.set_axis_off()

    # --- 中・下段：上位4銘柄の株価推移＆レッドゾーン（赤色背景）チャート ---
    if has_subcharts:
        positions = [(1, 0), (1, 1), (2, 0), (2, 1)]
        for idx, s in enumerate(featured_stocks):
            r, c = positions[idx]
            ax = fig.add_subplot(gs[r, c])

            hist_close = s["hist_close"]
            hist_ma20 = s["hist_ma20"]
            hist_sig = s["hist_sig"]
            x_vals = list(range(len(hist_close)))
            dates = s["hist_dates"]

            in_red = False
            start_x = 0
            for x_i, sig_val in enumerate(hist_sig):
                if sig_val >= RED_ZONE_THRESHOLD and not in_red:
                    in_red = True
                    start_x = x_i
                elif sig_val < RED_ZONE_THRESHOLD and in_red:
                    in_red = False
                    ax.axvspan(start_x - 0.5, x_i - 0.5, color="#ff0000", alpha=0.18, lw=0)
            if in_red:
                ax.axvspan(start_x - 0.5, len(hist_sig) - 0.5, color="#ff0000", alpha=0.18, lw=0)

            ax.axvspan(-1, -1, color="#ff0000", alpha=0.22, label="レッドゾーン(警戒)")
            ax.plot(x_vals, hist_close, color="#202124", linewidth=1.8, label="終値")
            ax.plot(x_vals, hist_ma20, color="#1a73e8", linewidth=1.1, linestyle="--", label="20日線")

            exit_idx = len(hist_close) - 1 - (s["exit_days"] - 1)
            if 0 <= exit_idx < len(hist_close):
                ax.scatter([exit_idx], [hist_close[exit_idx]], color="#d93025", s=45, zorder=5, label="離脱日")

            title_str = (
                "[" + s["code"] + "] " + s["name"][:7] + " (" + s["sector"][:4] + ") | 離脱"
                + str(s["exit_days"]) + "日 | 出来高:" + str(s["vol_ratio"]) + "倍"
            )
            ax.set_title(title_str, fontsize=9.5, fontweight="bold", color="#b31412")
            ax.set_xlim(-0.5, len(hist_close) - 0.5)
            ax.grid(True, linestyle=":", alpha=0.4)

            tick_indices = [0, len(dates) // 3, (len(dates) * 2) // 3, len(dates) - 1]
            ax.set_xticks(tick_indices)
            ax.set_xticklabels([dates[ti] for ti in tick_indices], fontsize=8)
            ax.tick_params(axis="y", labelsize=8)
            ax.legend(loc="upper left", fontsize=7.5, framealpha=0.85)

    buf = io.BytesIO()
    plt.savefig(buf, format="png", bbox_inches="tight")
    plt.close(fig)
    buf.seek(0)
    return buf.read()


# ==========================================
# 4-2. data/signals.json 書き出し処理
# ==========================================
def export_signals_json(
    latest_date_str,
    scanned_count,
    eligible_count,
    active_red_total,
    active_red_sector_counts,
    active_red_theme_counts,
    exit_inst_hits,
    exit_only_hits,
    trend_inst_hits,
    pre_break_hits,
    new_red_hits,
):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    jst = timezone(timedelta(hours=9))

    records_by_code = {}

    def ensure_record(s, default_status):
        code = s["code"]
        if code not in records_by_code:
            records_by_code[code] = {
                "code": code,
                "name": s["name"],
                "market": s["market"],
                "sector": s["sector"],
                "themes": list(s.get("themes") or []),
                "close": s["close"],
                "pct_change": s.get("pct_change"),
                "prev_sig": s.get("prev_sig"),
                "sig": s["sig"],
                "turnover": s["turnover"],
                "vol_ratio": s["vol_ratio"],
                "inst_buying": bool(s.get("inst_buying", False)),
                "in_red_zone": s["sig"] >= RED_ZONE_THRESHOLD,
                "days_in_red": int(s.get("days_in_red", 0)),
                "exit_days": s.get("exit_days"),
                "trigger_price": s.get("trigger_price"),
                "trigger_pct": s.get("trigger_pct"),
                "next_sig": s.get("next_sig"),
                "status": default_status,
                "is_exit": False,
                "is_exit_inst": False,
                "is_new_red": False,
                "is_pre_break": False,
                "is_trend_inst": False,
                "has_chart": False,
            }
        return records_by_code[code]

    def attach_chart(rec, s):
        if not rec["has_chart"] and s.get("hist_dates"):
            rec["hist_dates"] = s["hist_dates"]
            rec["hist_close"] = s["hist_close"]
            rec["hist_ma20"] = s["hist_ma20"]
            rec["hist_ma60"] = s["hist_ma60"]
            rec["hist_sig"] = s["hist_sig"]
            rec["has_chart"] = True

    # 1銘柄1レコードで全カテゴリーのフラグを統合（新規入り∩予備軍の重複計上を防止）
    for idx, s in enumerate(exit_only_hits):
        rec = ensure_record(s, "exited")
        rec["is_exit"] = True
        rec["in_red_zone"] = False
        rec["status"] = "exited"
        rec["exit_days"] = s.get("exit_days")
        rec["inst_buying"] = bool(s.get("inst_buying", False))
        if idx < MAX_CHART_EXIT or rec["inst_buying"]:
            attach_chart(rec, s)

    for s in exit_inst_hits:
        rec = ensure_record(s, "exited")
        rec["is_exit"] = True
        rec["is_exit_inst"] = True
        rec["inst_buying"] = True
        rec["in_red_zone"] = False
        rec["status"] = "exited"
        attach_chart(rec, s)

    for idx, s in enumerate(new_red_hits):
        rec = ensure_record(s, "red_zone")
        rec["is_new_red"] = True
        rec["in_red_zone"] = True
        rec["status"] = "red_zone"
        rec["days_in_red"] = int(s.get("days_in_red", 1))
        rec["prev_sig"] = s.get("prev_sig")
        rec["pct_change"] = s.get("pct_change")
        if idx < MAX_CHART_NEW_RED:
            attach_chart(rec, s)

    for idx, s in enumerate(pre_break_hits):
        rec = ensure_record(s, "red_zone")
        rec["is_pre_break"] = True
        rec["in_red_zone"] = True
        rec["status"] = "red_zone"
        rec["days_in_red"] = int(s.get("days_in_red", rec["days_in_red"]))
        rec["trigger_price"] = s.get("trigger_price")
        rec["trigger_pct"] = s.get("trigger_pct")
        rec["next_sig"] = s.get("next_sig")
        if idx < MAX_CHART_PRE_BREAK:
            attach_chart(rec, s)

    for idx, s in enumerate(trend_inst_hits):
        rec = ensure_record(s, "uptrend")
        rec["is_trend_inst"] = True
        rec["inst_buying"] = True
        if idx < MAX_CHART_TREND:
            attach_chart(rec, s)

    items = sorted(
        records_by_code.values(),
        key=lambda x: (
            not x["is_exit_inst"],
            not x["is_exit"],
            not x["is_new_red"],
            not x["is_pre_break"],
            -(x["turnover"] or 0.0),
            x["code"],
        ),
    )

    # セクター別集計（東証33業種ベース）
    exit_sec = Counter(s["sector"] for s in exit_only_hits)
    inst_sec = Counter(s["sector"] for s in exit_inst_hits)
    pre_sec = Counter(s["sector"] for s in pre_break_hits)
    new_red_sec = Counter(s["sector"] for s in new_red_hits)
    trend_sec = Counter(s["sector"] for s in trend_inst_hits)

    all_sectors = (
        set(active_red_sector_counts.keys())
        | set(exit_sec.keys())
        | set(pre_sec.keys())
        | set(new_red_sec.keys())
        | set(trend_sec.keys())
    )
    sector_summary = []
    for sec in all_sectors:
        active_cnt = active_red_sector_counts.get(sec, 0)
        exit_cnt = exit_sec.get(sec, 0)
        denom = active_cnt + exit_cnt
        sector_summary.append({
            "sector": sec,
            "active_red_count": active_cnt,
            "new_red_count": new_red_sec.get(sec, 0),
            "pre_break_count": pre_sec.get(sec, 0),
            "exit_count": exit_cnt,
            "exit_inst_count": inst_sec.get(sec, 0),
            "trend_inst_count": trend_sec.get(sec, 0),
            "exit_rate_pct": round((exit_cnt / denom) * 100.0, 1) if denom > 0 else 0.0,
        })
    sector_summary.sort(key=lambda x: (-(x["exit_count"] + x["active_red_count"]), -x["exit_count"], x["sector"]))

    # テーマ別集計（sector_theme_map.json 登録銘柄ベース）
    def count_themes(hit_list):
        c = Counter()
        for s in hit_list:
            for th in (s.get("themes") or []):
                c[th] += 1
        return c

    exit_th = count_themes(exit_only_hits)
    inst_th = count_themes(exit_inst_hits)
    pre_th = count_themes(pre_break_hits)
    new_red_th = count_themes(new_red_hits)
    trend_th = count_themes(trend_inst_hits)

    all_themes = (
        set(active_red_theme_counts.keys())
        | set(exit_th.keys())
        | set(pre_th.keys())
        | set(new_red_th.keys())
        | set(trend_th.keys())
    )
    theme_summary = []
    for th in all_themes:
        active_cnt = active_red_theme_counts.get(th, 0)
        exit_cnt = exit_th.get(th, 0)
        denom = active_cnt + exit_cnt
        theme_summary.append({
            "theme": th,
            "active_red_count": active_cnt,
            "new_red_count": new_red_th.get(th, 0),
            "pre_break_count": pre_th.get(th, 0),
            "exit_count": exit_cnt,
            "exit_inst_count": inst_th.get(th, 0),
            "trend_inst_count": trend_th.get(th, 0),
            "exit_rate_pct": round((exit_cnt / denom) * 100.0, 1) if denom > 0 else 0.0,
        })
    theme_summary.sort(key=lambda x: (-(x["exit_count"] + x["active_red_count"]), -x["exit_count"], x["theme"]))

    payload = {
        "schema_version": "1.0",
        "generated_at": datetime.now(jst).isoformat(timespec="seconds"),
        "latest_date": latest_date_str,
        "params": {
            "red_zone_threshold": RED_ZONE_THRESHOLD,
            "min_turnover_oku": MIN_TURNOVER_OKU,
            "volume_surge_ratio": VOLUME_SURGE_RATIO,
            "max_exit_days": MAX_EXIT_DAYS,
            "pre_break_max_pct": PRE_BREAK_MAX_PCT,
        },
        "summary": {
            "total_scanned_tickers": scanned_count,
            "eligible_turnover_count": eligible_count,
            "active_red_zone_count": active_red_total,
            "exit_inst_count": len(exit_inst_hits),
            "exit_only_count": len(exit_only_hits),
            "pre_break_count": len(pre_break_hits),
            "new_red_count": len(new_red_hits),
            "trend_inst_count": len(trend_inst_hits),
            "total_unique_items": len(items),
        },
        "sector_summary": sector_summary,
        "theme_summary": theme_summary,
        "lists": {
            "exit_inst": [s["code"] for s in exit_inst_hits],
            "exit_only": [s["code"] for s in exit_only_hits],
            "pre_break": [s["code"] for s in pre_break_hits],
            "new_red": [s["code"] for s in new_red_hits],
            "trend_inst": [s["code"] for s in trend_inst_hits],
        },
        "items": items,
    }

    SIGNALS_JSON.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )
    print(
        f"[INFO] JSON出力完了: {SIGNALS_JSON} "
        f"(最新取引日={latest_date_str}, ユニーク銘柄={len(items)}, "
        f"本命={len(exit_inst_hits)}, 離脱={len(exit_only_hits)}, "
        f"予備軍={len(pre_break_hits)}, 新規警戒={len(new_red_hits)}, "
        f"滞在合計={active_red_total})"
    )


# ==========================================
# 5. 全銘柄スクリーニング実行
# ==========================================
def run_screening():
    print("Fetching TSE tickers...")
    ticker_map = get_all_tse_tickers()
    sector_theme_map = load_sector_theme_map()
    tickers = list(ticker_map.keys())
    print("Total tickers:", len(tickers))

    chunk_size = 500
    exit_inst_hits = []
    exit_only_hits = []
    trend_inst_hits = []
    pre_break_hits = []
    new_red_hits = []

    scanned_count = 0
    eligible_count = 0
    active_red_total = 0
    active_red_sector_counts = Counter()
    active_red_theme_counts = Counter()
    latest_market_date = None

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
                if ticker not in data:
                    continue
                df = data[ticker].dropna()
                if len(df) < 105:
                    continue

                scanned_count += 1
                bar_date = df.index[-1]
                bar_date_obj = bar_date.date() if hasattr(bar_date, "date") else bar_date
                if latest_market_date is None or bar_date_obj > latest_market_date:
                    latest_market_date = bar_date_obj

                today = df.iloc[-1]
                close_price = float(today["Close"])
                open_price = float(today["Open"])
                high_price = float(today["High"])
                low_price = float(today["Low"])
                volume = float(today["Volume"])
                prev_close = float(df["Close"].iloc[-2])
                pct_change = ((close_price - prev_close) / prev_close * 100.0) if prev_close > 0 else 0.0

                turnover_oku = (close_price * volume) / 1e8
                if turnover_oku < MIN_TURNOVER_OKU:
                    continue
                eligible_count += 1

                sig_series = calc_signal_series(df)
                current_sig = int(sig_series.iloc[-1])
                prev_sig = int(sig_series.iloc[-2])

                avg_vol_20 = df["Volume"].iloc[-21:-1].mean()
                vol_ratio = (volume / avg_vol_20) if avg_vol_20 > 0 else 0.0

                info = ticker_map[ticker]
                mapped = sector_theme_map.get(info["code"])
                if info["sector"] == "その他" and isinstance(mapped, dict) and mapped.get("sector"):
                    sector = str(mapped["sector"])
                else:
                    sector = info["sector"]
                themes = (
                    [str(t) for t in mapped.get("themes", [])]
                    if isinstance(mapped, dict) and isinstance(mapped.get("themes"), list)
                    else []
                )

                # --- 現在レッドゾーン（シグナル5以上）にいる銘柄 ---
                if current_sig >= RED_ZONE_THRESHOLD:
                    active_red_total += 1
                    active_red_sector_counts[sector] += 1
                    for th in themes:
                        active_red_theme_counts[th] += 1

                    is_new_red = prev_sig < RED_ZONE_THRESHOLD
                    trigger = calc_next_day_trigger(df, close_price, PRE_BREAK_MAX_PCT)

                    if is_new_red or trigger is not None:
                        days_in_red = calc_days_in_red(sig_series)
                        hist_fields = build_history_fields(df, sig_series)

                        # 1) 新規レッドゾーン入り（前日4以下 → 本日5以上）
                        if is_new_red:
                            new_red_hits.append({
                                "code": info["code"],
                                "name": info["name"],
                                "market": info["market"],
                                "sector": sector,
                                "themes": themes,
                                "close": int(round(close_price)),
                                "pct_change": safe_round(pct_change, 1),
                                "prev_sig": prev_sig,
                                "sig": current_sig,
                                "days_in_red": days_in_red,
                                "turnover": safe_round(turnover_oku, 1),
                                "vol_ratio": safe_round(vol_ratio, 2),
                                **hist_fields,
                            })

                        # 2) 明日抜ける可能性がある予備軍
                        if trigger is not None:
                            pre_break_hits.append({
                                "code": info["code"],
                                "name": info["name"],
                                "market": info["market"],
                                "sector": sector,
                                "themes": themes,
                                "close": int(round(close_price)),
                                "pct_change": safe_round(pct_change, 1),
                                "prev_sig": prev_sig,
                                "sig": current_sig,
                                "days_in_red": days_in_red,
                                "next_sig": trigger["next_sig"],
                                "trigger_price": trigger["trigger_price"],
                                "trigger_pct": trigger["trigger_pct"],
                                "turnover": safe_round(turnover_oku, 1),
                                "vol_ratio": safe_round(vol_ratio, 2),
                                **hist_fields,
                            })
                    continue

                # --- すでにレッドゾーン離脱済みの銘柄 ---
                days_since_exit = None
                recent_sigs = sig_series.iloc[-31:-1]
                for offset, val in enumerate(reversed(recent_sigs.values), start=1):
                    if val >= RED_ZONE_THRESHOLD:
                        days_since_exit = offset
                        break

                day_range = high_price - low_price
                close_pos = (close_price - low_price) / day_range if day_range > 0 else 0.5
                is_bullish_close = (close_price >= open_price) and (close_pos >= 0.6)

                has_inst_buying = (
                    vol_ratio >= VOLUME_SURGE_RATIO and
                    is_bullish_close
                )

                is_recent_exit = days_since_exit is not None and days_since_exit <= MAX_EXIT_DAYS
                is_trend_inst = (not is_recent_exit) and has_inst_buying and current_sig <= 2
                if not (is_recent_exit or is_trend_inst):
                    continue

                hist_fields = build_history_fields(df, sig_series)

                record = {
                    "code": info["code"],
                    "name": info["name"],
                    "market": info["market"],
                    "sector": sector,
                    "themes": themes,
                    "close": int(round(close_price)),
                    "pct_change": safe_round(pct_change, 1),
                    "prev_sig": prev_sig,
                    "sig": current_sig,
                    "exit_days": days_since_exit,
                    "turnover": safe_round(turnover_oku, 1),
                    "vol_ratio": safe_round(vol_ratio, 2),
                    "inst_buying": has_inst_buying,
                    **hist_fields,
                }

                if is_recent_exit:
                    exit_only_hits.append(record)
                    if has_inst_buying:
                        exit_inst_hits.append(record)
                else:
                    trend_inst_hits.append(record)

            except Exception:
                continue

    exit_inst_hits.sort(key=lambda x: x["vol_ratio"] or 0.0, reverse=True)
    trend_inst_hits.sort(key=lambda x: x["vol_ratio"] or 0.0, reverse=True)
    exit_only_hits.sort(key=lambda x: (x["exit_days"], -(x["turnover"] or 0.0)))
    pre_break_hits.sort(key=lambda x: (x["trigger_pct"], -(x["turnover"] or 0.0)))
    new_red_hits.sort(key=lambda x: (-(x["turnover"] or 0.0), -(x["vol_ratio"] or 0.0)))

    jst = timezone(timedelta(hours=9))
    today_now = datetime.now(jst)
    today_str = today_now.strftime("%Y/%m/%d")
    latest_date_str = latest_market_date.isoformat() if latest_market_date else today_now.strftime("%Y-%m-%d")

    export_signals_json(
        latest_date_str=latest_date_str,
        scanned_count=scanned_count,
        eligible_count=eligible_count,
        active_red_total=active_red_total,
        active_red_sector_counts=active_red_sector_counts,
        active_red_theme_counts=active_red_theme_counts,
        exit_inst_hits=exit_inst_hits,
        exit_only_hits=exit_only_hits,
        trend_inst_hits=trend_inst_hits,
        pre_break_hits=pre_break_hits,
        new_red_hits=new_red_hits,
    )

    if SEND_EMAIL:
        chart_bytes = create_summary_chart(
            today_str, exit_inst_hits, exit_only_hits, trend_inst_hits, pre_break_hits, new_red_hits
        )

        send_gmail(today_str, exit_inst_hits, exit_only_hits, trend_inst_hits, pre_break_hits, new_red_hits, chart_bytes)
    else:
        print("[INFO] SEND_EMAIL=false のため、フォント/matplotlib読込・グラフ生成・メール送信をスキップしました。")


# ==========================================
# 6. Gmail送信処理（グラフ画像付きHTMLメール）
# ==========================================
def send_gmail(today_str, exit_inst_hits, exit_only_hits, trend_inst_hits, pre_break_hits, new_red_hits, chart_bytes):
    gmail_user = os.environ["GMAIL_USER"]
    gmail_pass = os.environ["GMAIL_APP_PASSWORD"]
    to_email = os.environ.get("TO_EMAIL") or gmail_user

    subject = "【東証全銘柄】シグナル抜け・予備軍・新規警戒レポート (" + today_str + ")"

    # セクター別件数の集計
    exit_sector_counts = Counter(s["sector"] for s in exit_only_hits)
    inst_sector_counts = Counter(s["sector"] for s in exit_inst_hits)
    pre_sector_counts = Counter(s["sector"] for s in pre_break_hits)
    new_red_sector_counts = Counter(s["sector"] for s in new_red_hits)

    lines = []
    lines.append("東証全銘柄スクリーニング結果 (" + today_str + ")")
    lines.append("共通条件: 売買代金 " + str(MIN_TURNOVER_OKU) + "億円以上 / 赤背景=レッドゾーン(シグナル5以上)")
    lines.append("=" * 60)
    lines.append("")
    lines.append("■【セクター別】本日のシグナル抜け件数ランキング（離脱" + str(MAX_EXIT_DAYS) + "日以内）")
    lines.append("")

    if not exit_sector_counts:
        lines.append("該当銘柄はありませんでした。")
    else:
        for rank, (sec, cnt) in enumerate(exit_sector_counts.most_common(), start=1):
            inst_cnt = inst_sector_counts.get(sec, 0)
            pre_cnt = pre_sector_counts.get(sec, 0)
            red_cnt = new_red_sector_counts.get(sec, 0)
            lines.append(
                f"・{rank:>2}位 {sec}: {cnt}銘柄 (本命:{inst_cnt} / 予備軍:{pre_cnt} / 新規警戒:{red_cnt})"
            )

    if pre_sector_counts:
        top_pre = " / ".join(f"{sec}({cnt})" for sec, cnt in pre_sector_counts.most_common(5))
        lines.append("")
        lines.append("  ※明日予備軍が多い業種TOP5: " + top_pre)

    lines.append("")
    lines.append("-" * 60)
    lines.append("")
    lines.append("▼【セクター別】新規レッドゾーン入り件数ランキング（前日4以下 → 本日5以上 / 全" + str(len(new_red_hits)) + "銘柄）")
    lines.append("")

    if not new_red_sector_counts:
        lines.append("本日、新規でレッドゾーン入りした銘柄はありませんでした。")
    else:
        for rank, (sec, cnt) in enumerate(new_red_sector_counts.most_common(), start=1):
            exit_cnt = exit_sector_counts.get(sec, 0)
            lines.append(
                f"・{rank:>2}位 {sec}: {cnt}銘柄 (同業種の離脱済み:{exit_cnt})"
            )

    lines.append("")
    lines.append("=" * 60)
    lines.append("")
    lines.append("★【本命】レッドゾーン離脱 ＋ 機関買い (" + str(len(exit_inst_hits)) + "銘柄)")
    lines.append("")

    if not exit_inst_hits:
        lines.append("該当銘柄はありませんでした。")
    else:
        for s in exit_inst_hits:
            row = (
                "・[" + s["code"] + "] " + s["name"] + " (" + s["market"] + " / " + s["sector"] + ") | "
                "終値:" + str(s["close"]) + "円 | "
                "離脱後" + str(s["exit_days"]) + "日目 (現シグナル:" + str(s["sig"]) + "/10) | "
                "売買代金:" + str(s["turnover"]) + "億 | 出来高:" + str(s["vol_ratio"]) + "倍"
            )
            lines.append(row)

    lines.append("")
    lines.append("=" * 60)
    lines.append("")
    lines.append("◇【明日注目】レッドゾーン離脱 予備軍（+" + str(PRE_BREAK_MAX_PCT) + "%以内で抜け） (" + str(len(pre_break_hits)) + "銘柄)")
    lines.append("※現在レッドゾーン（警戒5以上）ですが、明日この価格を超えると4以下に離脱予定")
    lines.append("")

    if not pre_break_hits:
        lines.append("該当銘柄はありませんでした。")
    else:
        for s in pre_break_hits[:40]:
            row = (
                "・[" + s["code"] + "] " + s["name"] + " (" + s["market"] + " / " + s["sector"] + ") | "
                "現在:" + str(s["close"]) + "円 → 目安:" + str(s["trigger_price"]) + "円 (+" + str(s["trigger_pct"]) + "%) | "
                "シグナル:" + str(s["sig"]) + "→" + str(s["next_sig"]) + " | "
                "代金:" + str(s["turnover"]) + "億 | 出来高:" + str(s["vol_ratio"]) + "倍"
            )
            lines.append(row)

    lines.append("")
    lines.append("=" * 60)
    lines.append("")
    lines.append("▼【警戒アラート】新規レッドゾーン入り銘柄（前日4以下 → 本日5以上 / 全" + str(len(new_red_hits)) + "銘柄・売買代金上位40件）")
    lines.append("")

    if not new_red_hits:
        lines.append("該当銘柄はありませんでした。")
    else:
        for s in new_red_hits[:40]:
            row = (
                f"・[{s['code']}] {s['name']} ({s['market']} / {s['sector']}) | "
                f"終値:{s['close']}円 ({s['pct_change']:+.1f}%) | "
                f"シグナル:{s['prev_sig']}→{s['sig']} | "
                f"代金:{s['turnover']}億 | 出来高:{s['vol_ratio']}倍"
            )
            lines.append(row)

    lines.append("")
    lines.append("=" * 60)
    lines.append("")
    lines.append("◎【シグナル抜け一覧】離脱後 " + str(MAX_EXIT_DAYS) + "日以内 (全" + str(len(exit_only_hits)) + "銘柄)")
    lines.append("")

    if not exit_only_hits:
        lines.append("該当銘柄はありませんでした。")
    else:
        for s in exit_only_hits:
            mark = " ★機関買い" if s["inst_buying"] else ""
            row = (
                "・[" + s["code"] + "] " + s["name"] + " (" + s["market"] + " / " + s["sector"] + ") | "
                "離脱後" + str(s["exit_days"]) + "日目 (現シグナル:" + str(s["sig"]) + "/10) | "
                "終値:" + str(s["close"]) + "円 | 売買代金:" + str(s["turnover"]) + "億 | 出来高:" + str(s["vol_ratio"]) + "倍" + mark
            )
            lines.append(row)

    lines.append("")
    lines.append("=" * 60)
    lines.append("")
    lines.append("◆【参考】完全上昇トレンド(0〜2) ＋ 機関買い (" + str(len(trend_inst_hits)) + "銘柄)")
    lines.append("")

    if not trend_inst_hits:
        lines.append("該当銘柄はありませんでした。")
    else:
        for s in trend_inst_hits[:30]:
            row = (
                "・[" + s["code"] + "] " + s["name"] + " (" + s["market"] + " / " + s["sector"] + ") | "
                "終値:" + str(s["close"]) + "円 | シグナル:" + str(s["sig"]) + "/10 | "
                "売買代金:" + str(s["turnover"]) + "億 | 出来高:" + str(s["vol_ratio"]) + "倍"
            )
            lines.append(row)

    text_body = "\n".join(lines)
    html_body = (
        "<html><body style='font-family: sans-serif; line-height: 1.5;'>"
        "<div style='margin-bottom: 16px;'>"
        "<img src='cid:summary_chart' style='max-width: 100%; height: auto; border: 1px solid #ddd; border-radius: 6px;'>"
        "</div>"
        "<pre style='font-family: monospace; font-size: 13px; white-space: pre-wrap;'>"
        + html.escape(text_body) +
        "</pre></body></html>"
    )

    msg = MIMEMultipart("related")
    msg["Subject"] = subject
    msg["From"] = gmail_user
    msg["To"] = to_email

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(text_body, "plain", "utf-8"))
    alt.attach(MIMEText(html_body, "html", "utf-8"))
    msg.attach(alt)

    img = MIMEImage(chart_bytes, _subtype="png")
    img.add_header("Content-ID", "<summary_chart>")
    img.add_header("Content-Disposition", "inline", filename="summary_chart.png")
    msg.attach(img)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(gmail_user, gmail_pass)
        server.send_message(msg)
    print("Gmail sent successfully with Sector Ranking & New Red-Zone Alerts!")


if __name__ == "__main__":
    run_screening()
