import csv
import io
import json
import math
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ==========================================
# 設定エリア
# ==========================================
FUND_CODE = "2083"
FUND_NAME = "NF・日本成長株アクティブETF"
SOURCE_URL = "https://inav.ice.com/pcf-download/2083.csv"

DATA_DIR = Path("data")
HISTORY_CSV = DATA_DIR / "2083_daily_history.csv"
RAW_DIR = DATA_DIR / "raw_2083"
FUND_JSON = DATA_DIR / "fund_2083.json"

NAME_MAP_PATHS = [DATA_DIR / "name_map.json", Path("name_map.json")]
SECTOR_THEME_MAP_PATHS = [DATA_DIR / "sector_theme_map.json", Path("sector_theme_map.json")]

# 期間比較（営業日スナップショット数ベース）
PERIOD_DEFS = [
    ("daily", "前日比", 1),
    ("weekly", "週間比較", 5),
    ("three_weeks", "3週間累計", 15),
    ("monthly", "月間比較", 20),
]

JST = timezone(timedelta(hours=9))


# ==========================================
# ユーティリティ
# ==========================================
def read_text_auto(path: Path) -> str:
    """UTF-8 / Shift_JIS などを自動判定して読み込む"""
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "cp932", "shift_jis"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_date(val) -> str | None:
    """各種日付表記を YYYY-MM-DD に正規化する"""
    if val is None:
        return None
    s = unicodedata.normalize("NFKC", str(val)).strip()
    if not s:
        return None
    m = re.match(r"^(\d{4})[-/年.](\d{1,2})[-/月.](\d{1,2})", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return None


def parse_float(val) -> float | None:
    """カンマ・円・%・全角文字を取り除いて float 化する"""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    s = unicodedata.normalize("NFKC", str(val)).strip()
    if not s or s.lower() in ("-", "--", "nan", "none", "null", "n/a", "na"):
        return None
    s = re.sub(r"(?i)\b(?:jpy|yen)\b", "", s)
    s = re.sub(r"[,，円¥%％\s]", "", s)
    if not s:
        return None
    try:
        f = float(s)
        return f if math.isfinite(f) else None
    except ValueError:
        return None


def norm_code(val) -> str:
    """銘柄コードを正規化（例: 1605.0 -> 1605, 285a -> 285A）"""
    if val is None:
        return ""
    s = unicodedata.normalize("NFKC", str(val)).strip()
    s = re.sub(r"\.0$", "", s)
    s = re.sub(r"(?i)(?:\.T|\.JP|\s+JP|\s+JT)$", "", s)
    s = s.strip().upper()
    if s.isdigit() and len(s) < 4:
        s = s.zfill(4)
    return s


def is_stock_code(code: str) -> bool:
    """現金行や見出し行を弾く簡易コード判定"""
    if not code:
        return False
    if code in ("CASH", "JPY", "USD", "TOTAL", "NAV", "SUM", "FUND"):
        return False
    return bool(re.fullmatch(r"[0-9A-Z]{4,5}", code))


def safe_round(val, ndigits: int = 3):
    if val is None:
        return None
    try:
        f = float(val)
        if not math.isfinite(f):
            return None
        return round(f, ndigits)
    except Exception:
        return None


# ==========================================
# 辞書ファイル読込
# ==========================================
def load_name_map() -> dict[str, str]:
    for path in NAME_MAP_PATHS:
        if path.is_file():
            try:
                raw = json.loads(read_text_auto(path))
                if isinstance(raw, dict):
                    out = {}
                    for k, v in raw.items():
                        ck = norm_code(k)
                        if isinstance(v, str) and v.strip():
                            out[ck] = v.strip()
                        elif isinstance(v, dict):
                            name = v.get("name_ja") or v.get("name") or v.get("jp_name")
                            if name:
                                out[ck] = str(name).strip()
                    print(f"[INFO] 銘柄名辞書を読込: {path} ({len(out)}件)")
                    return out
            except Exception as exc:
                print(f"[WARN] 銘柄名辞書をスキップ ({path}): {exc}")
    return {}


def load_sector_theme_map() -> dict[str, dict]:
    for path in SECTOR_THEME_MAP_PATHS:
        if path.is_file():
            try:
                raw = json.loads(read_text_auto(path))
                if isinstance(raw, dict):
                    out = {}
                    for k, v in raw.items():
                        if isinstance(v, dict):
                            sector = str(v.get("sector") or "未分類").strip() or "未分類"
                            themes = [str(t) for t in v.get("themes", [])] if isinstance(v.get("themes"), list) else []
                            out[norm_code(k)] = {"sector": sector, "themes": themes}
                    print(f"[INFO] 業種・テーマ辞書を読込: {path} ({len(out)}件)")
                    return out
            except Exception as exc:
                print(f"[WARN] 業種・テーマ辞書をスキップ ({path}): {exc}")
    return {}


# ==========================================
# スナップショット正規化
# ==========================================
def finalize_snapshot(
    date_str: str,
    holdings_raw: dict[str, dict],
    cash_jpy: float | None = None,
    reported_total_nav: float | None = None,
    reported_equity: float | None = None,
    reported_cash_ratio: float | None = None,
    shares_outstanding: float | None = None,
    source: str = "unknown",
) -> dict:
    equity_sum = sum(float(h["market_value"]) for h in holdings_raw.values())
    total_equity_value = equity_sum if equity_sum > 0 else float(reported_equity or 0.0)

    # NAV が有効なら優先、なければ株式評価額 + 現金残高で算出
    valid_nav = (
        reported_total_nav is not None
        and reported_total_nav > 0
        and (total_equity_value <= 0 or reported_total_nav >= total_equity_value * 0.5)
    )
    nav_val = float(reported_total_nav) if valid_nav else None

    cash_val = float(cash_jpy) if (cash_jpy is not None and math.isfinite(cash_jpy)) else None
    # NAV と株式評価額の差額で現金残高を安全に補完（NAV >= 株式評価額 の場合のみ）
    if cash_val is None and nav_val is not None and total_equity_value > 0 and nav_val >= total_equity_value:
        cash_val = nav_val - total_equity_value

    if nav_val is not None:
        total_fund_value = nav_val
    else:
        total_fund_value = total_equity_value + (cash_val or 0.0)

    cash_ratio_pct = None
    if cash_val is not None and total_fund_value > 0:
        cash_ratio_pct = round((cash_val / total_fund_value) * 100.0, 3)
    elif reported_cash_ratio is not None:
        cash_ratio_pct = round(float(reported_cash_ratio), 3)

    return {
        "date": date_str,
        "holdings": holdings_raw,
        "total_equity_value": round(total_equity_value, 1),
        "cash_jpy": round(cash_val, 1) if cash_val is not None else None,
        "reported_total_nav": round(nav_val, 1) if nav_val is not None else None,
        "total_fund_value": round(total_fund_value, 1),
        "cash_ratio_pct": cash_ratio_pct,
        "has_cash_data": cash_val is not None,
        "shares_outstanding": round(float(shares_outstanding), 1) if shares_outstanding else None,
        "source": source,
    }


# ==========================================
# 1) data/2083_daily_history.csv（10列）の読込
# ==========================================
def find_col_index(headers: list[str], exact_keys: list[str], partial_keys: list[str]) -> int | None:
    norm_headers = [unicodedata.normalize("NFKC", h).strip().lower() for h in headers]
    for key in exact_keys:
        k = key.lower()
        for i, h in enumerate(norm_headers):
            if h == k:
                return i
    for key in partial_keys:
        k = key.lower()
        for i, h in enumerate(norm_headers):
            if k in h:
                return i
    return None


def load_history_csv(path: Path) -> dict[str, dict]:
    if not path.is_file():
        print(f"[INFO] 履歴CSVが見つからないためスキップ: {path}")
        return {}

    text = read_text_auto(path)
    reader = csv.reader(io.StringIO(text))
    rows = [r for r in reader if any(str(c).strip() for c in r)]
    if not rows:
        return {}

    headers = rows[0]
    idx_date = find_col_index(headers, ["取得日", "日付", "基準日", "date"], ["取得日", "日付", "date"])
    idx_cash = find_col_index(headers, ["現金残高", "現金", "cash"], ["現金残高", "cash"])
    idx_equity = find_col_index(headers, ["総株式評価額", "株式評価額"], ["総株式", "株式評価"])
    idx_nav = find_col_index(headers, ["純資産総額(nav)", "純資産総額", "nav"], ["純資産", "nav"])
    idx_cash_ratio = find_col_index(headers, ["現金比率(%)", "現金比率", "現金保有比率(%)"], ["現金比率", "現金保有比率"])
    idx_code = find_col_index(headers, ["銘柄コード", "コード", "code", "ticker"], ["銘柄コード", "コード", "code"])
    idx_name = find_col_index(headers, ["銘柄名", "name"], ["銘柄名", "name"])
    idx_shares = find_col_index(headers, ["保有株数", "株数", "shares"], ["保有株数", "株数", "shares"])
    idx_price = find_col_index(headers, ["株価", "終値", "price"], ["株価", "price"])
    idx_val = find_col_index(headers, ["個別評価額", "評価額", "market_value"], ["個別評価額", "時価評価"])

    if idx_date is None or idx_code is None or idx_shares is None:
        raise RuntimeError(f"{path} に必須列（取得日・銘柄コード・保有株数）が見つかりません。検出ヘッダー: {headers}")

    def cell(r, i):
        return r[i] if (i is not None and i < len(r)) else ""

    grouped: dict[str, dict] = {}
    for row in rows[1:]:
        d = parse_date(cell(row, idx_date))
        if not d:
            continue

        entry = grouped.setdefault(d, {
            "holdings": {},
            "cash_jpy": None,
            "reported_total_nav": None,
            "reported_equity": None,
            "reported_cash_ratio": None,
        })

        cash_v = parse_float(cell(row, idx_cash))
        if cash_v is not None and entry["cash_jpy"] is None:
            entry["cash_jpy"] = cash_v

        nav_v = parse_float(cell(row, idx_nav))
        if nav_v is not None and nav_v > 0 and entry["reported_total_nav"] is None:
            entry["reported_total_nav"] = nav_v

        eq_v = parse_float(cell(row, idx_equity))
        if eq_v is not None and eq_v > 0 and entry["reported_equity"] is None:
            entry["reported_equity"] = eq_v

        cr_v = parse_float(cell(row, idx_cash_ratio))
        if cr_v is not None and entry["reported_cash_ratio"] is None:
            entry["reported_cash_ratio"] = cr_v

        code = norm_code(cell(row, idx_code))
        if not is_stock_code(code):
            continue

        shares_v = parse_float(cell(row, idx_shares))
        if shares_v is None or shares_v <= 0:
            # 0株（全売却メモ等）の行は保有銘柄には含めない
            continue
        shares_int = int(round(shares_v))

        price_v = parse_float(cell(row, idx_price))
        val_v = parse_float(cell(row, idx_val))
        if val_v is None and price_v is not None:
            val_v = price_v * shares_int
        if price_v is None and val_v is not None and shares_int > 0:
            price_v = val_v / shares_int
        if price_v is None:
            price_v = 0.0
        if val_v is None:
            val_v = 0.0

        raw_name = str(cell(row, idx_name)).strip()
        entry["holdings"][code] = {
            "code": code,
            "raw_name": raw_name,
            "shares": shares_int,
            "price": round(float(price_v), 2),
            "market_value": round(float(val_v), 1),
        }

    snapshots: dict[str, dict] = {}
    for d, e in grouped.items():
        if not e["holdings"]:
            continue
        snapshots[d] = finalize_snapshot(
            date_str=d,
            holdings_raw=e["holdings"],
            cash_jpy=e["cash_jpy"],
            reported_total_nav=e["reported_total_nav"],
            reported_equity=e["reported_equity"],
            reported_cash_ratio=e["reported_cash_ratio"],
            source="history_csv",
        )
    print(f"[INFO] 履歴CSV読込完了: {path} ({len(snapshots)}営業日分)")
    return snapshots


# ==========================================
# 2) data/raw_2083/YYYY-MM-DD.csv（ICE配信CSV）の汎用パース
# ==========================================
def parse_ice_pcf_csv(path: Path, date_str: str) -> dict | None:
    text = read_text_auto(path)
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return None

    cash_jpy = None
    cash_priority = 0
    reported_total_nav = None
    nav_priority = 0
    shares_outstanding = None

    # メタ行（キー・バリュー形式）の探索
    for r in rows[:40]:
        non_empty = [c.strip() for c in r if c.strip()]
        if len(non_empty) < 2:
            continue
        key_l = unicodedata.normalize("NFKC", non_empty[0]).lower()
        val_candidate = parse_float(non_empty[1])
        if val_candidate is None and len(non_empty) >= 3:
            val_candidate = parse_float(non_empty[2])
        if val_candidate is None:
            continue

        # 現金残高（比率行は除外）
        if ("cash" in key_l or "現金" in key_l) and not any(x in key_l for x in ("ratio", "%", "weight", "pct", "比率")):
            prio = 3 if ("total cash" in key_l or "現金残高" in key_l) else (2 if "estimated cash" in key_l else 1)
            if prio >= cash_priority:
                cash_jpy = val_candidate
                cash_priority = prio

        # 純資産総額（1口あたりNAV・IOPVは除外）
        if any(x in key_l for x in ("total net asset", "net asset value", "total nav", "純資産総額")) and not any(
            x in key_l for x in ("per share", "iopv", "unit", "1口")
        ):
            prio = 3 if ("total net asset" in key_l or "total nav" in key_l or "純資産総額" in key_l) else 2
            if prio >= nav_priority and val_candidate > 0:
                reported_total_nav = val_candidate
                nav_priority = prio

        # 発行済口数
        if any(x in key_l for x in ("shares outstanding", "total shares", "発行済", "口数")) and "per " not in key_l:
            if val_candidate > 0 and shares_outstanding is None:
                shares_outstanding = val_candidate

    # 明細テーブルヘッダー行の検出
    header_idx = None
    col_map = {}
    for idx, r in enumerate(rows):
        if len(r) < 3:
            continue
        low = [unicodedata.normalize("NFKC", c).strip().lower() for c in r]
        c_code = c_shares = c_price = c_val = c_name = None
        for ci, h in enumerate(low):
            if c_code is None and (
                h in ("code", "ticker", "local code", "stock code", "security code", "symbol", "銘柄コード", "コード", "sedol")
                or (("code" in h or "コード" in h) and "currency" not in h and "isin" not in h and "sector" not in h)
                or ("ticker" in h and "fund" not in h and "etf" not in h)
            ):
                c_code = ci
            if c_shares is None and (
                h in ("shares", "quantity", "qty", "share", "株数", "保有株数", "数量")
                or (("shares" in h or "株数" in h or "quantity" in h) and "outstanding" not in h)
            ):
                c_shares = ci
            if c_price is None and (
                h in ("price", "close", "share price", "local price", "株価", "終値", "価格")
                or (("price" in h or "株価" in h) and "market" not in h)
            ):
                c_price = ci
            if c_val is None and (
                h in ("market value", "local market value", "value", "notional", "評価額", "個別評価額", "時価評価額")
                or ("market value" in h or "評価額" in h)
            ):
                c_val = ci
            if c_name is None and (
                h in ("name", "security name", "description", "銘柄名", "名称")
                or (("name" in h or "銘柄名" in h) and "fund" not in h and "security code" not in h)
            ):
                c_name = ci

        if c_code is not None and c_shares is not None and (c_price is not None or c_val is not None):
            header_idx = idx
            col_map = {"code": c_code, "shares": c_shares, "price": c_price, "val": c_val, "name": c_name}
            break

    if header_idx is None:
        return None

    def cell(r, key):
        ci = col_map.get(key)
        return r[ci] if (ci is not None and ci < len(r)) else ""

    holdings: dict[str, dict] = {}
    row_cash_sum = 0.0
    saw_cash_row = False

    for r in rows[header_idx + 1 :]:
        raw_code = str(cell(r, "code")).strip()
        raw_name = str(cell(r, "name")).strip()
        code = norm_code(raw_code)
        val_v = parse_float(cell(r, "val"))

        # 明細内の現金（JPY / CASH）行
        if code in ("CASH", "JPY") or raw_name.upper() in ("JPY", "CASH", "JAPANESE YEN"):
            if val_v is not None:
                row_cash_sum += val_v
                saw_cash_row = True
            continue

        if not is_stock_code(code):
            continue

        shares_v = parse_float(cell(r, "shares"))
        if shares_v is None or shares_v <= 0:
            continue
        shares_int = int(round(shares_v))

        price_v = parse_float(cell(r, "price"))
        if val_v is None and price_v is not None:
            val_v = price_v * shares_int
        if price_v is None and val_v is not None and shares_int > 0:
            price_v = val_v / shares_int
        if price_v is None:
            price_v = 0.0
        if val_v is None:
            val_v = 0.0

        holdings[code] = {
            "code": code,
            "raw_name": raw_name,
            "shares": shares_int,
            "price": round(float(price_v), 2),
            "market_value": round(float(val_v), 1),
        }

    if not holdings:
        return None

    if cash_jpy is None and saw_cash_row:
        cash_jpy = row_cash_sum

    return finalize_snapshot(
        date_str=date_str,
        holdings_raw=holdings,
        cash_jpy=cash_jpy,
        reported_total_nav=reported_total_nav,
        shares_outstanding=shares_outstanding,
        source="raw_csv",
    )


def load_raw_csvs(raw_dir: Path) -> dict[str, dict]:
    if not raw_dir.is_dir():
        return {}
    snapshots: dict[str, dict] = {}
    for p in sorted(raw_dir.glob("*.csv")):
        d = parse_date(p.stem)
        if not d:
            continue
        snap = parse_ice_pcf_csv(p, d)
        if snap is not None:
            snapshots[d] = snap
        else:
            print(f"[WARN] raw CSVから明細を検出できなかったためスキップ: {p.name}")
    print(f"[INFO] raw_2083 CSV読込完了: {len(snapshots)}営業日分")
    return snapshots


# ==========================================
# 3) 既存 fund_2083.json（直前に update_2083.py が書いた最新日）の保険読込
# ==========================================
def load_fallback_from_existing_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        obj = json.loads(read_text_auto(path))
        d = parse_date(obj.get("latest_date"))
        raw_list = obj.get("holdings") or []
        if not d or not isinstance(raw_list, list) or not raw_list:
            return None
        holdings = {}
        for h in raw_list:
            code = norm_code(h.get("code"))
            shares = parse_float(h.get("shares"))
            if not is_stock_code(code) or shares is None or shares <= 0:
                continue
            price = parse_float(h.get("price")) or 0.0
            mv = parse_float(h.get("market_value"))
            if mv is None:
                mv = price * shares
            holdings[code] = {
                "code": code,
                "raw_name": str(h.get("name") or "").strip(),
                "shares": int(round(shares)),
                "price": round(float(price), 2),
                "market_value": round(float(mv), 1),
            }
        if not holdings:
            return None
        s = obj.get("summary") or {}
        raw_cash = parse_float(s.get("cash_jpy"))
        # update_2083.py 初期出力のダミー 0.0 は未取得扱いとする
        cash_jpy = raw_cash if (raw_cash is not None and raw_cash > 0) else None
        nav = parse_float(s.get("reported_total_nav"))
        so = parse_float(s.get("shares_outstanding"))
        return finalize_snapshot(
            date_str=d,
            holdings_raw=holdings,
            cash_jpy=cash_jpy,
            reported_total_nav=nav,
            shares_outstanding=so,
            source="existing_json",
        )
    except Exception as exc:
        print(f"[WARN] 既存JSONの保険読込をスキップ ({path}): {exc}")
        return None


# ==========================================
# スナップショット統合 & fund_2083.json 生成
# ==========================================
def merge_same_day(base: dict, incoming: dict) -> dict:
    """同一日の2データを統合（明細は incoming 優先、現金・NAVは有効な値を相互補完）"""
    cash_jpy = incoming["cash_jpy"] if incoming["cash_jpy"] is not None else base["cash_jpy"]
    nav = incoming["reported_total_nav"] if incoming["reported_total_nav"] is not None else base["reported_total_nav"]
    so = incoming["shares_outstanding"] if incoming["shares_outstanding"] is not None else base["shares_outstanding"]
    cash_ratio_fb = incoming["cash_ratio_pct"] if cash_jpy is None else base["cash_ratio_pct"]
    return finalize_snapshot(
        date_str=base["date"],
        holdings_raw=incoming["holdings"] if incoming["holdings"] else base["holdings"],
        cash_jpy=cash_jpy,
        reported_total_nav=nav,
        reported_cash_ratio=cash_ratio_fb if cash_jpy is None else None,
        shares_outstanding=so,
        source=f"{base['source']}+{incoming['source']}",
    )


def enrich_holding(h: dict, total_fund_value: float, name_map: dict, st_map: dict) -> dict:
    code = h["code"]
    name = name_map.get(code) or h.get("raw_name") or code
    st = st_map.get(code) or {}
    sector = st.get("sector") or "未分類"
    themes = list(st.get("themes") or [])
    ratio = (h["market_value"] / total_fund_value * 100.0) if total_fund_value > 0 else 0.0
    return {
        "code": code,
        "name": name,
        "sector": sector,
        "themes": themes,
        "shares": h["shares"],
        "price": round(float(h["price"]), 1),
        "market_value": round(float(h["market_value"]), 1),
        "holding_ratio_pct": round(ratio, 3),
    }


def build_period(
    key: str,
    label: str,
    base_snap: dict,
    latest_snap: dict,
    is_partial: bool,
    name_map: dict,
    st_map: dict,
) -> dict:
    base_h = base_snap["holdings"]
    curr_h = latest_snap["holdings"]
    all_codes = sorted(set(base_h.keys()) | set(curr_h.keys()))

    items = []
    increased_count = decreased_count = unchanged_count = added_count = removed_count = 0
    total_fund_value = latest_snap["total_fund_value"]

    for code in all_codes:
        b = base_h.get(code)
        c = curr_h.get(code)
        prev_shares = b["shares"] if b else 0
        curr_shares = c["shares"] if c else 0
        share_diff = curr_shares - prev_shares

        if prev_shares == 0 and curr_shares > 0:
            status = "added"
            diff_pct = None
            added_count += 1
        elif prev_shares > 0 and curr_shares == 0:
            status = "removed"
            diff_pct = -100.0
            removed_count += 1
        elif share_diff > 0:
            status = "increased"
            diff_pct = round((share_diff / prev_shares) * 100.0, 3)
            increased_count += 1
        elif share_diff < 0:
            status = "decreased"
            diff_pct = round((share_diff / prev_shares) * 100.0, 3)
            decreased_count += 1
        else:
            status = "unchanged"
            diff_pct = 0.0
            unchanged_count += 1

        ref = c if c else b
        name = name_map.get(code) or ref.get("raw_name") or code
        st = st_map.get(code) or {}
        price = round(float(ref["price"]), 1)
        market_value = round(float(c["market_value"]), 1) if c else 0.0
        holding_ratio_pct = round((market_value / total_fund_value) * 100.0, 3) if total_fund_value > 0 else 0.0

        items.append({
            "code": code,
            "name": name,
            "sector": st.get("sector") or "未分類",
            "themes": list(st.get("themes") or []),
            "prev_shares": prev_shares,
            "curr_shares": curr_shares,
            "share_diff": share_diff,
            "diff_pct": diff_pct,
            "price": price,
            "market_value": market_value,
            "holding_ratio_pct": holding_ratio_pct,
            "status": status,
        })

    increases = sorted([x for x in items if x["status"] == "increased"], key=lambda x: (-x["share_diff"], -x["holding_ratio_pct"]))
    decreases = sorted([x for x in items if x["status"] == "decreased"], key=lambda x: (x["share_diff"], x["code"]))
    added = sorted([x for x in items if x["status"] == "added"], key=lambda x: (-x["holding_ratio_pct"], x["code"]))
    removed = sorted([x for x in items if x["status"] == "removed"], key=lambda x: (x["share_diff"], x["code"]))

    prev_cash = base_snap["cash_jpy"]
    curr_cash = latest_snap["cash_jpy"]
    prev_cr = base_snap["cash_ratio_pct"]
    curr_cr = latest_snap["cash_ratio_pct"]

    return {
        "key": key,
        "label": label,
        "base_date": base_snap["date"],
        "latest_date": latest_snap["date"],
        "is_partial": is_partial,
        "summary": {
            "total_holdings": len(curr_h),
            "increased_count": increased_count,
            "decreased_count": decreased_count,
            "unchanged_count": unchanged_count,
            "added_count": added_count,
            "removed_count": removed_count,
            "total_equity_value": latest_snap["total_equity_value"],
            "cash_jpy": curr_cash if curr_cash is not None else 0.0,
            "cash_ratio_pct": curr_cr,
            "reported_total_nav": latest_snap["reported_total_nav"],
            "total_fund_value": latest_snap["total_fund_value"],
            "prev_cash_jpy": prev_cash,
            "cash_diff_jpy": round(curr_cash - prev_cash, 1) if (curr_cash is not None and prev_cash is not None) else None,
            "prev_cash_ratio_pct": prev_cr,
            "cash_ratio_diff_pt": round(curr_cr - prev_cr, 3) if (curr_cr is not None and prev_cr is not None) else None,
            "prev_total_fund_value": base_snap["total_fund_value"],
            "nav_diff_jpy": round(latest_snap["total_fund_value"] - base_snap["total_fund_value"], 1),
        },
        "items": items,
        "increases": increases,
        "decreases": decreases,
        "added": added,
        "removed": removed,
    }


def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    name_map = load_name_map()
    st_map = load_sector_theme_map()

    # 1. 過去全履歴CSV（現金残高・NAV付き）
    snapshots = load_history_csv(HISTORY_CSV)

    # 2. 日次自動取得の raw_2083/*.csv をマージ
    raw_snaps = load_raw_csvs(RAW_DIR)
    for d, r_snap in raw_snaps.items():
        if d in snapshots:
            snapshots[d] = merge_same_day(snapshots[d], r_snap)
        else:
            snapshots[d] = r_snap

    # 3. 保険: update_2083.py 直後に出力された最新日JSONが未反映なら補完
    fb_snap = load_fallback_from_existing_json(FUND_JSON)
    if fb_snap is not None:
        fd = fb_snap["date"]
        if fd not in snapshots:
            print(f"[INFO] 既存 fund_2083.json から最新日を補完: {fd}")
            snapshots[fd] = fb_snap
        else:
            snapshots[fd] = merge_same_day(fb_snap, snapshots[fd])

    if not snapshots:
        raise RuntimeError("有効な2083データが1件も見つかりませんでした。")

    sorted_dates = sorted(snapshots.keys())
    latest_date = sorted_dates[-1]
    latest_snap = snapshots[latest_date]
    total_fund_value = latest_snap["total_fund_value"]

    holdings_list = [
        enrich_holding(h, total_fund_value, name_map, st_map)
        for h in latest_snap["holdings"].values()
    ]
    holdings_list.sort(key=lambda x: (-x["holding_ratio_pct"], -x["market_value"], x["code"]))

    top15 = []
    for idx, h in enumerate(holdings_list[:15], start=1):
        row = dict(h)
        row["rank"] = idx
        top15.append(row)

    # 期間別集計
    periods = {}
    max_idx = len(sorted_dates) - 1
    for key, label, offset in PERIOD_DEFS:
        base_idx = max(0, max_idx - offset)
        is_partial = max_idx < offset
        periods[key] = build_period(
            key=key,
            label=label,
            base_snap=snapshots[sorted_dates[base_idx]],
            latest_snap=latest_snap,
            is_partial=is_partial,
            name_map=name_map,
            st_map=st_map,
        )

    # 全期間履歴配列
    all_codes = sorted({code for s in snapshots.values() for code in s["holdings"].keys()})
    history_stocks = {}
    for code in all_codes:
        latest_name = None
        shares_arr = []
        ratio_arr = []
        price_arr = []
        for d in sorted_dates:
            sn = snapshots[d]
            h = sn["holdings"].get(code)
            if h:
                latest_name = h.get("raw_name") or latest_name
                shares_arr.append(h["shares"])
                ratio_arr.append(round((h["market_value"] / sn["total_fund_value"]) * 100.0, 3) if sn["total_fund_value"] > 0 else 0.0)
                price_arr.append(round(float(h["price"]), 1))
            else:
                shares_arr.append(0)
                ratio_arr.append(0.0)
                price_arr.append(None)

        history_stocks[code] = {
            "name": name_map.get(code) or latest_name or code,
            "shares": shares_arr,
            "holding_ratio_pct": ratio_arr,
            "price": price_arr,
        }

    payload = {
        "schema_version": "1.1",
        "fund_code": FUND_CODE,
        "fund_name": FUND_NAME,
        "source_url": SOURCE_URL,
        "generated_at": datetime.now(JST).isoformat(timespec="seconds"),
        "latest_date": latest_date,
        "snapshot_count": len(sorted_dates),
        "single_snapshot": len(sorted_dates) <= 1,
        "available_dates": sorted_dates,
        "summary": {
            "total_holdings": len(holdings_list),
            "total_equity_value": latest_snap["total_equity_value"],
            "cash_jpy": latest_snap["cash_jpy"] if latest_snap["cash_jpy"] is not None else 0.0,
            "cash_ratio_pct": latest_snap["cash_ratio_pct"],
            "has_cash_data": latest_snap["has_cash_data"],
            "reported_total_nav": latest_snap["reported_total_nav"],
            "total_fund_value": latest_snap["total_fund_value"],
            "shares_outstanding": latest_snap["shares_outstanding"],
        },
        "top15_holdings": top15,
        "holdings": holdings_list,
        "periods": periods,
        "history": {
            "dates": sorted_dates,
            "fund_nav": [snapshots[d]["total_fund_value"] for d in sorted_dates],
            "equity_value": [snapshots[d]["total_equity_value"] for d in sorted_dates],
            "cash_jpy": [snapshots[d]["cash_jpy"] for d in sorted_dates],
            "cash_ratio_pct": [snapshots[d]["cash_ratio_pct"] for d in sorted_dates],
            "stocks": history_stocks,
        },
    }

    FUND_JSON.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )
    print(
        f"[INFO] 統合完了: {FUND_JSON} | 日数={len(sorted_dates)} "
        f"({sorted_dates[0]} 〜 {latest_date}) | 銘柄={len(holdings_list)} | "
        f"株式={latest_snap['total_equity_value']:,.0f}円 | "
        f"現金={latest_snap['cash_jpy'] if latest_snap['cash_jpy'] is not None else '未取得'} | "
        f"NAV={latest_snap['total_fund_value']:,.0f}円 | "
        f"現金比率={latest_snap['cash_ratio_pct']}%"
    )


if __name__ == "__main__":
    main()
