#!/usr/bin/env python3
"""
野村アクティブファンド（2083: NF・日本成長株アクティブETF）
PCF CSV 自動取得・履歴統合・fund_2083.json 生成スクリプト（統合版）
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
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
RAW_RETENTION_DAYS = 90

NAME_MAP_PATHS = [DATA_DIR / "name_map.json", Path("name_map.json")]
SECTOR_THEME_MAP_PATHS = [DATA_DIR / "sector_theme_map.json", Path("sector_theme_map.json")]

# 期間比較（営業日スナップショット数ベース）
PERIOD_DEFS = [
    ("daily", "前日比", 1),
    ("weekly", "週間比較", 5),
    ("three_weeks", "3週間累計", 15),
    ("monthly", "月間比較", 20),
]

MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

JST = timezone(timedelta(hours=9))


# ==========================================
# ユーティリティ
# ==========================================
def decode_bytes(raw: bytes) -> tuple[str, str]:
    """UTF-8 / Shift_JIS(cp932) を自動判定してデコード"""
    for enc in ("utf-8-sig", "utf-8", "cp932", "shift_jis"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8(replace)"


def read_text_auto(path: Path) -> str:
    return decode_bytes(path.read_bytes())[0]


def norm_label(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(text)).strip().lower())


def parse_date(val) -> str | None:
    """各種日付表記を YYYY-MM-DD に正規化する"""
    if val is None:
        return None
    s = unicodedata.normalize("NFKC", str(val)).strip()
    if not s:
        return None

    # 1) YYYY-MM-DD / YYYY/MM/DD / YYYY.MM.DD / YYYY年MM月DD日
    m = re.search(r"(\d{4})[-/年.](\d{1,2})[-/月.](\d{1,2})", s)
    if m:
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if 2020 <= d.year <= 2100:
                return d.isoformat()
        except ValueError:
            pass

    # 2) DD-Mon-YYYY / DD Mon YYYY
    m = re.search(r"\b(\d{1,2})[-\s/]([A-Za-z]{3,9})[-\s/,]+(\d{4})\b", s)
    if m and m.group(2).lower() in MONTH_MAP:
        try:
            d = date(int(m.group(3)), MONTH_MAP[m.group(2).lower()], int(m.group(1)))
            if 2020 <= d.year <= 2100:
                return d.isoformat()
        except ValueError:
            pass

    # 3) Mon DD, YYYY
    m = re.search(r"\b([A-Za-z]{3,9})[-\s/]+(\d{1,2})[-\s/,]+(\d{4})\b", s)
    if m and m.group(1).lower() in MONTH_MAP:
        try:
            d = date(int(m.group(3)), MONTH_MAP[m.group(1).lower()], int(m.group(2)))
            if 2020 <= d.year <= 2100:
                return d.isoformat()
        except ValueError:
            pass

    # 4) YYYYMMDD
    m = re.search(r"(?<!\d)(\d{4})(\d{2})(\d{2})(?!\d)", s)
    if m:
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if 2020 <= d.year <= 2100:
                return d.isoformat()
        except ValueError:
            pass

    return None


def parse_float(val) -> float | None:
    """カンマ・通貨記号・カッコ負数・%・全角文字を取り除いて float 化する"""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    s = unicodedata.normalize("NFKC", str(val)).strip()
    if not s or s.lower() in ("-", "--", "nan", "none", "null", "n/a", "na"):
        return None
    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative = True
        s = s[1:-1].strip()
    s = re.sub(r"(?i)\b(?:jpy|yen)\b", "", s)
    s = re.sub(r"[,，円¥￥$%％\s]", "", s)
    if not s:
        return None
    try:
        f = float(s)
        if not math.isfinite(f):
            return None
        return -f if negative else f
    except ValueError:
        return None


def norm_code(val) -> str:
    """銘柄コードを正規化（例: 1605.0 -> 1605, 285a.T -> 285A）"""
    if val is None:
        return ""
    s = unicodedata.normalize("NFKC", str(val)).strip()
    s = re.sub(r"\.0$", "", s)
    s = re.sub(r"(?i)(?:\.T|\.JP|\.OS|\s+JP|\s+JT)$", "", s)
    s = s.strip().upper()
    if s.isdigit() and len(s) < 4:
        s = s.zfill(4)
    return s


def is_stock_code(code: str) -> bool:
    """現金行や見出し行を弾くコード判定"""
    if not code:
        return False
    if code in ("CASH", "JPY", "USD", "EUR", "CASH_JPY", "TOTAL", "NAV", "SUM", "FUND"):
        return False
    return bool(re.fullmatch(r"[0-9A-Z]{4,5}", code))


def is_cash_row(code: str, name: str) -> bool:
    cu = code.upper()
    nu = name.upper()
    if cu in ("CASH", "JPY", "USD", "EUR", "CASH_JPY"):
        return True
    if nu in ("JPY", "CASH", "JAPANESE YEN"):
        return True
    return bool(re.match(r"^(CASH|JPY\s*CASH|現金|キャッシュ|預託金|金銭信託)", nu))


def is_total_row(row: list[str]) -> bool:
    first = ""
    for cell in row:
        if str(cell).strip():
            first = norm_label(cell)
            break
    if not first:
        return False
    return (
        first in ("total", "subtotal", "grand total", "合計", "小計", "総計")
        or bool(re.match(r"^(total|subtotal|grand total)\b", first))
        or first.startswith(("合計", "小計", "総計"))
    )


def prune_old_raw_csvs(
    raw_dir: Path,
    retention_days: int = RAW_RETENTION_DAYS,
    dry_run: bool = False,
) -> list[Path]:
    """retention_days より古い data/raw_2083/*.csv を削除する"""
    if retention_days <= 0 or not raw_dir.is_dir():
        return []
    cutoff = datetime.now(JST).date() - timedelta(days=retention_days)
    targets: list[Path] = []
    for p in sorted(raw_dir.glob("*.csv")):
        d_str = parse_date(re.sub(r"^2083[-_\s]+", "", p.stem))
        if not d_str:
            continue
        if date.fromisoformat(d_str) < cutoff:
            targets.append(p)

    for p in targets:
        if dry_run:
            print(f"[INFO] [dry-run] 削除予定 raw CSV: {p.name}", flush=True)
        else:
            p.unlink(missing_ok=True)
            print(f"[INFO] 古い raw CSV を削除: {p.name}", flush=True)
    return targets


# ==========================================
# ICE PCF CSV ダウンロード
# ==========================================
def fetch_csv_bytes(url: str, retries: int = 3, timeout: int = 30) -> bytes:
    """ICEから2083.csvを取得（ブラウザ互換ヘッダー＋リトライ）"""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/128.0.0.0 Safari/537.36"
        ),
        "Accept": "text/csv,text/plain,application/octet-stream,*/*;q=0.8",
        "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
    }
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise RuntimeError(f"HTTP status {status}")
                raw = resp.read()
                if not raw or len(raw) < 50:
                    raise RuntimeError(f"取得データが空または小さすぎます（{len(raw)} bytes）")
                head_text = raw[:1024].decode("utf-8", errors="ignore")
                head_lower = head_text.lower()
                if "<html" in head_lower or "<!doctype html" in head_lower:
                    title_m = re.search(r"<title[^>]*>(.*?)</title>", head_text, flags=re.IGNORECASE | re.DOTALL)
                    hint = (
                        re.sub(r"\s+", " ", title_m.group(1)).strip()[:100]
                        if title_m
                        else re.sub(r"\s+", " ", head_text).strip()[:100]
                    )
                    raise RuntimeError(f"CSVではなくHTMLページが返されました（内容ヒント: {hint}）")
                return raw
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, RuntimeError) as exc:
            last_err = exc
            print(f"[WARN] 取得失敗 ({attempt}/{retries}): {exc}", file=sys.stderr, flush=True)
            if attempt < retries:
                time.sleep(3 * attempt)
    raise RuntimeError(f"PCF CSVの取得に失敗しました: {last_err}")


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
                    print(f"[INFO] 銘柄名辞書を読込: {path} ({len(out)}件)", flush=True)
                    return out
            except Exception as exc:
                print(f"[WARN] 銘柄名辞書をスキップ ({path}): {exc}", flush=True)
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
                    print(f"[INFO] 業種・テーマ辞書を読込: {path} ({len(out)}件)", flush=True)
                    return out
            except Exception as exc:
                print(f"[WARN] 業種・テーマ辞書をスキップ ({path}): {exc}", flush=True)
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

    valid_nav = (
        reported_total_nav is not None
        and reported_total_nav > 0
        and (total_equity_value <= 0 or reported_total_nav >= total_equity_value * 0.5)
    )
    nav_val = float(reported_total_nav) if valid_nav else None

    cash_val = float(cash_jpy) if (cash_jpy is not None and math.isfinite(cash_jpy)) else None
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
    norm_headers = [norm_label(h) for h in headers]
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
        print(f"[INFO] 履歴CSVが見つからないためスキップ: {path}", flush=True)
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
    print(f"[INFO] 履歴CSV読込完了: {path} ({len(snapshots)}営業日分)", flush=True)
    return snapshots


# ==========================================
# 2) ICE配信PCF CSV（横並びメタ行・縦並びメタ行の両対応）
# ==========================================
META_HEADER_KEYWORDS = (
    "etf code", "fund code", "etf name", "fund name",
    "fund cash", "cash component", "estimated cash", "total cash", "現金残高",
    "shares outstanding", "total shares", "発行済", "口数",
    "fund date", "nav date", "trade date", "as of", "基準日", "データ日付",
    "total net asset", "total nav", "net asset value", "純資産総額",
)


def is_meta_header_cell(h: str) -> bool:
    return any(kw in h for kw in META_HEADER_KEYWORDS)


def extract_ice_metadata(meta_rows: list[list[str]]) -> dict:
    as_of_date: str | None = None
    has_explicit_date = False
    cash_jpy: float | None = None
    cash_priority = 0
    reported_total_nav: float | None = None
    nav_priority = 0
    shares_outstanding: float | None = None

    def apply_kv(key_l: str, raw_val: str) -> None:
        nonlocal as_of_date, has_explicit_date, cash_jpy, cash_priority
        nonlocal reported_total_nav, nav_priority, shares_outstanding

        if any(x in key_l for x in ("fund date", "nav date", "trade date", "as of", "基準日", "データ日付")) or (
            key_l in ("date", "日付", "作成日")
        ):
            d = parse_date(raw_val)
            if d and as_of_date is None:
                as_of_date = d
                has_explicit_date = True

        if ("cash" in key_l or "現金" in key_l) and not any(
            x in key_l for x in ("ratio", "%", "weight", "pct", "比率", "per share", "per unit", "1口")
        ):
            val = parse_float(raw_val)
            if val is not None:
                if "fund cash component" in key_l:
                    prio = 4
                elif "total cash" in key_l or "cash component" in key_l or "現金残高" in key_l:
                    prio = 3
                elif "estimated cash" in key_l:
                    prio = 2
                else:
                    prio = 1
                if prio > cash_priority:
                    cash_jpy = val
                    cash_priority = prio

        if any(x in key_l for x in ("total net asset", "net asset value", "total nav", "純資産総額")) and not any(
            x in key_l for x in ("per share", "iopv", "unit", "1口")
        ):
            val = parse_float(raw_val)
            if val is not None and val > 0:
                prio = 3 if ("total net asset" in key_l or "total nav" in key_l or "純資産総額" in key_l) else 2
                if prio > nav_priority:
                    reported_total_nav = val
                    nav_priority = prio

        if any(x in key_l for x in ("shares outstanding", "total shares", "発行済", "口数")) and "per " not in key_l:
            val = parse_float(raw_val)
            if val is not None and val > 0 and shares_outstanding is None:
                shares_outstanding = val

    consumed_rows: set[int] = set()

    for r_idx in range(len(meta_rows) - 1):
        hdr_row = meta_rows[r_idx]
        val_row = meta_rows[r_idx + 1]
        if not any(str(c).strip() for c in val_row):
            continue
        norm_hdr = [norm_label(c) for c in hdr_row]
        hits = sum(1 for h in norm_hdr if h and is_meta_header_cell(h))
        if hits >= 2:
            consumed_rows.add(r_idx)
            consumed_rows.add(r_idx + 1)
            for ci, key_l in enumerate(norm_hdr):
                if key_l and ci < len(val_row):
                    apply_kv(key_l, val_row[ci])

    for r_idx, r in enumerate(meta_rows):
        if r_idx in consumed_rows:
            continue
        non_empty = [str(c).strip() for c in r if str(c).strip()]
        if len(non_empty) < 2:
            continue
        key_l = norm_label(non_empty[0])
        apply_kv(key_l, non_empty[1])
        if len(non_empty) >= 3 and (parse_float(non_empty[1]) is None and parse_date(non_empty[1]) is None):
            apply_kv(key_l, non_empty[2])

    return {
        "as_of_date": as_of_date,
        "has_explicit_date": has_explicit_date,
        "cash_jpy": cash_jpy,
        "reported_total_nav": reported_total_nav,
        "shares_outstanding": shares_outstanding,
    }


def find_holdings_header(rows: list[list[str]]) -> tuple[int | None, dict[str, int | None]]:
    for idx, r in enumerate(rows[:60]):
        if len(r) < 3:
            continue
        low = [norm_label(c) for c in r]
        c_code = c_shares = c_price = c_val = c_name = None
        for ci, h in enumerate(low):
            if c_code is None and (
                h in ("code", "ticker", "local code", "stock code", "security code", "symbol", "銘柄コード", "コード", "sedol")
                or (("code" in h or "コード" in h) and not any(x in h for x in ("currency", "isin", "sector", "etf", "fund")))
                or ("ticker" in h and "fund" not in h and "etf" not in h)
            ):
                c_code = ci
            if c_shares is None and (
                h in ("shares amount", "shares", "quantity", "qty", "share", "株数", "保有株数", "数量")
                or (("shares" in h or "株数" in h or "quantity" in h) and "outstanding" not in h)
            ):
                c_shares = ci
            if c_price is None and (
                h in ("stock price", "price", "close", "share price", "local price", "last price", "close price", "market price", "nav price", "株価", "終値", "価格")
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
                or (("name" in h or "銘柄名" in h) and not any(x in h for x in ("fund", "etf", "security code")))
            ):
                c_name = ci

        if c_code is not None and c_shares is not None and (c_price is not None or c_val is not None):
            return idx, {"code": c_code, "shares": c_shares, "price": c_price, "val": c_val, "name": c_name}

    return None, {}


def parse_ice_pcf_csv_bytes(raw: bytes, fallback_date: str | None = None) -> dict | None:
    text, encoding = decode_bytes(raw)
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return None

    header_idx, col_map = find_holdings_header(rows)
    if header_idx is None:
        return None

    meta = extract_ice_metadata(rows[:header_idx])
    date_str = meta["as_of_date"] or fallback_date

    def cell(r, key):
        ci = col_map.get(key)
        return r[ci] if (ci is not None and ci < len(r)) else ""

    holdings: dict[str, dict] = {}
    row_cash_sum = 0.0
    saw_cash_row = False

    for r in rows[header_idx + 1 :]:
        if not any(str(c).strip() for c in r) or is_total_row(r):
            continue

        raw_code = str(cell(r, "code")).strip()
        raw_name = str(cell(r, "name")).strip()
        code = norm_code(raw_code)
        val_v = parse_float(cell(r, "val"))

        if is_cash_row(code, raw_name):
            shares_v = parse_float(cell(r, "shares"))
            price_v = parse_float(cell(r, "price"))
            cash_val = val_v
            if cash_val is None and shares_v is not None and price_v is not None:
                cash_val = shares_v * price_v
            elif cash_val is None and shares_v is not None:
                cash_val = shares_v
            if cash_val is not None:
                row_cash_sum += cash_val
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

        if code in holdings:
            prev = holdings[code]
            prev["shares"] += shares_int
            prev["market_value"] = round(prev["market_value"] + float(val_v), 1)
            if prev["shares"] > 0:
                prev["price"] = round(prev["market_value"] / prev["shares"], 2)
            if not prev["raw_name"] and raw_name:
                prev["raw_name"] = raw_name
        else:
            holdings[code] = {
                "code": code,
                "raw_name": raw_name,
                "shares": shares_int,
                "price": round(float(price_v), 2),
                "market_value": round(float(val_v), 1),
            }

    if not holdings:
        return None

    cash_jpy = meta["cash_jpy"] if meta["cash_jpy"] is not None else (row_cash_sum if saw_cash_row else None)
    snap = finalize_snapshot(
        date_str=date_str or "",
        holdings_raw=holdings,
        cash_jpy=cash_jpy,
        reported_total_nav=meta["reported_total_nav"],
        shares_outstanding=meta["shares_outstanding"],
        source="raw_csv",
    )
    snap["has_explicit_date"] = meta["has_explicit_date"]
    snap["encoding"] = encoding
    snap["sha256"] = hashlib.sha256(raw).hexdigest()
    return snap


def load_raw_csvs(raw_dir: Path) -> dict[str, dict]:
    if not raw_dir.is_dir():
        return {}
    snapshots: dict[str, dict] = {}
    for p in sorted(raw_dir.glob("*.csv")):
        stem_date = parse_date(re.sub(r"^2083[-_\s]+", "", p.stem))
        snap = parse_ice_pcf_csv_bytes(p.read_bytes(), fallback_date=stem_date)
        if snap is None:
            print(f"[WARN] raw CSVから明細を検出できなかったためスキップ: {p.name}", flush=True)
            continue
        snap_date = stem_date or snap["date"]
        if not snap_date:
            print(f"[WARN] 日付を特定できないraw CSVをスキップ: {p.name}", flush=True)
            continue
        snap["date"] = snap_date
        snapshots[snap_date] = snap
    print(f"[INFO] raw_2083 CSV読込完了: {len(snapshots)}営業日分", flush=True)
    return snapshots


# ==========================================
# スナップショット統合 & fund_2083.json 生成
# ==========================================
def merge_same_day(base: dict, incoming: dict) -> dict:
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


def main() -> None:
    offline = "--offline" in sys.argv
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RAW_DIR.mkdir(parents=True, exist_ok=True)

    # まずは dry_run=True で削除予定を確認し、問題なければ False に変更してください
    prune_old_raw_csvs(RAW_DIR, retention_days=RAW_RETENTION_DAYS, dry_run=True)

    today_jst = datetime.now(JST).date().isoformat()

    if not offline:
        print(f"[INFO] 取得開始: {SOURCE_URL}", flush=True)
        try:
            raw_bytes = fetch_csv_bytes(SOURCE_URL)
            parsed = parse_ice_pcf_csv_bytes(raw_bytes, fallback_date=today_jst)
            if parsed is None:
                raise RuntimeError("取得したCSVから組入銘柄の明細を検出できませんでした。")

            target_date = parsed["date"] or today_jst
            existing_files = sorted(RAW_DIR.glob("*.csv"))
            skip_save = False
            if not parsed["has_explicit_date"] and existing_files:
                latest_existing = existing_files[-1]
                existing_hash = hashlib.sha256(latest_existing.read_bytes()).hexdigest()
                if existing_hash == parsed["sha256"]:
                    print(
                        f"[INFO] 直近ファイル（{latest_existing.name}）と完全に同一内容のため、"
                        "重複日付での新規保存をスキップしました。",
                        flush=True,
                    )
                    skip_save = True

            if not skip_save:
                out_csv = RAW_DIR / f"{target_date}.csv"
                out_csv.write_bytes(raw_bytes)
                cash_log = f"{parsed['cash_jpy']:,.0f}円" if parsed["cash_jpy"] is not None else "未取得"
                so_log = f"{parsed['shares_outstanding']:,.0f}口" if parsed["shares_outstanding"] else "未取得"
                print(
                    f"[INFO] CSV保存完了: {out_csv} "
                    f"(基準日={target_date}, 文字コード={parsed['encoding']}, "
                    f"銘柄数={len(parsed['holdings'])}, 現金={cash_log}, 発行済口数={so_log})",
                    flush=True,
                )
        except Exception as exc:
            print(
                f"[WARN] 最新CSVの取得をスキップし、保存済みCSVからJSONを再生成します: {exc}",
                file=sys.stderr,
                flush=True,
            )
    else:
        print("[INFO] オフラインモード: 保存済みCSVからJSONを再生成します。", flush=True)

    name_map = load_name_map()
    st_map = load_sector_theme_map()

    snapshots = load_history_csv(HISTORY_CSV)
    raw_snaps = load_raw_csvs(RAW_DIR)
    for d, r_snap in raw_snaps.items():
        if d in snapshots:
            snapshots[d] = merge_same_day(snapshots[d], r_snap)
        else:
            snapshots[d] = r_snap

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
                ratio_arr.append(
                    round((h["market_value"] / sn["total_fund_value"]) * 100.0, 3)
                    if sn["total_fund_value"] > 0 else 0.0
                )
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
    cash_str = f"{latest_snap['cash_jpy']:,.0f}円" if latest_snap["cash_jpy"] is not None else "未取得"
    print(
        f"[INFO] 統合完了: {FUND_JSON} | 日数={len(sorted_dates)} "
        f"({sorted_dates[0]} 〜 {latest_date}) | 銘柄={len(holdings_list)} | "
        f"株式={latest_snap['total_equity_value']:,.0f}円 | "
        f"現金={cash_str} | "
        f"NAV={latest_snap['total_fund_value']:,.0f}円 | "
        f"現金比率={latest_snap['cash_ratio_pct']}%",
        flush=True,
    )


if __name__ == "__main__":
    main()
