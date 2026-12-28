#!/usr/bin/env python3
"""
野村アクティブファンド（2083: NF・日本成長株アクティブETF）PCF CSV 自動取得＆JSON生成スクリプト

機能:
- https://inav.ice.com/pcf-download/2083.csv を取得（リトライ＆文字コード自動判定）
- data/raw_2083/ フォルダを自動作成し、日付付きCSV（YYYY-MM-DD.csv）として保存
- 過去の保存CSVと比較して 前日比・週間比較・3週間累計・新規/除外・保有比率トップ15・推移履歴 を算出
- data/fund_2083.json を出力（日本語銘柄名・小数点3桁対応）
- オプションで data/name_map.json / data/sector_theme_map.json があれば自動適用（なくても動作）
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

PCF_URL = "https://inav.ice.com/pcf-download/2083.csv"
FUND_CODE = "2083"
FUND_NAME = "NF・日本成長株アクティブETF"
JST = timezone(timedelta(hours=9))

DATA_DIR = Path("data")
RAW_DIR = DATA_DIR / "raw_2083"
OUTPUT_JSON = DATA_DIR / "fund_2083.json"
MAX_HISTORY_DAYS = 60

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

# 列ヘッダー検出用のキーワード（優先度順）
COL_KEYWORDS = {
    "code": [
        ["銘柄コード", "証券コード", "ローカルコード", "local code", "stock code", "ticker", "symbol", "コード", "code"],
        ["sedol", "isin"],
    ],
    "name": [
        ["銘柄名", "名称", "security name", "issue name", "instrument name", "name", "description"],
    ],
    "shares": [
        ["保有株数", "組入株数", "株数", "数量", "口数", "shares", "quantity", "qty", "units"],
    ],
    "price": [
        ["評価単価", "終値", "株価", "単価", "last price", "close price", "market price", "nav price", "price", "close"],
    ],
    "market_value": [
        ["時価評価額", "評価額", "時価", "market value", "local value", "valuation", "notional", "value"],
    ],
    "currency": [
        ["通貨", "currency", "ccy"],
    ],
}


def fetch_csv_bytes(url: str, retries: int = 3, timeout: int = 30) -> bytes:
    """ICEから2083.csvを取得（ブラウザ互換ヘッダー＋簡易リトライ）"""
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
    last_err: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise RuntimeError(f"HTTP status {status}")
                raw = resp.read()
                if not raw or len(raw) < 50:
                    raise RuntimeError(f"取得データが空または極端に小さすぎます（{len(raw)} bytes）")
                head_lower = raw[:256].decode("utf-8", errors="ignore").lower()
                if "<html" in head_lower or "<!doctype html" in head_lower:
                    raise RuntimeError("CSVではなくHTMLページが返されました（アクセス制限またはメンテナンスの可能性）")
                return raw
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, RuntimeError) as exc:
            last_err = exc
            print(f"[WARN] 取得失敗 ({attempt}/{retries}): {exc}", file=sys.stderr)
            if attempt < retries:
                time.sleep(3 * attempt)
    raise RuntimeError(f"PCF CSVの取得に失敗しました: {last_err}")


def decode_text(raw: bytes) -> tuple[str, str]:
    """UTF-8 / Shift_JIS(cp932) を自動判定してデコード"""
    for enc in ("utf-8-sig", "utf-8", "cp932", "shift_jis"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8(replace)"


def parse_number(val: Any) -> Optional[float]:
    """カンマ・通貨記号・カッコ負数などを含む数値文字列をfloatへ変換"""
    if val is None:
        return None
    s = str(val).strip()
    if not s or s in ("-", "--", "N/A", "n/a", "NA", "null", "NULL", "nan", "NaN"):
        return None
    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative = True
        s = s[1:-1].strip()
    s = (
        s.replace(",", "")
        .replace("\u3000", "")
        .replace(" ", "")
        .replace("¥", "")
        .replace("￥", "")
        .replace("$", "")
        .replace("%", "")
    )
    if not s:
        return None
    try:
        num = float(s)
        return -num if negative else num
    except ValueError:
        return None


def to_clean_num(val: float) -> int | float:
    """整数の株数などはintに丸め、小数は小数点3桁に整える"""
    if abs(val - round(val)) < 1e-6:
        return int(round(val))
    return round(val, 3)


def parse_date_str(text: str) -> Optional[date]:
    """複数の日付フォーマットからdateオブジェクトを抽出"""
    if not text:
        return None
    s = text.strip()

    # 1) YYYY-MM-DD / YYYY/MM/DD / YYYY.MM.DD / YYYY年MM月DD日
    m = re.search(r"(\d{4})[-/年.](\d{1,2})[-/月.](\d{1,2})", s)
    if m:
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if 2020 <= d.year <= 2100:
                return d
        except ValueError:
            pass

    # 2) DD-Mon-YYYY / DD Mon YYYY
    m = re.search(r"\b(\d{1,2})[-\s/]([A-Za-z]{3,9})[-\s/,]+(\d{4})\b", s)
    if m and m.group(2).lower() in MONTH_MAP:
        try:
            d = date(int(m.group(3)), MONTH_MAP[m.group(2).lower()], int(m.group(1)))
            if 2020 <= d.year <= 2100:
                return d
        except ValueError:
            pass

    # 3) Mon DD, YYYY
    m = re.search(r"\b([A-Za-z]{3,9})[-\s/]+(\d{1,2})[-\s/,]+(\d{4})\b", s)
    if m and m.group(1).lower() in MONTH_MAP:
        try:
            d = date(int(m.group(3)), MONTH_MAP[m.group(1).lower()], int(m.group(2)))
            if 2020 <= d.year <= 2100:
                return d
        except ValueError:
            pass

    # 4) YYYYMMDD
    m = re.search(r"(?<!\d)(\d{4})(\d{2})(\d{2})(?!\d)", s)
    if m:
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if 2020 <= d.year <= 2100:
                return d
        except ValueError:
            pass

    return None


def extract_date_from_filename(path: Path) -> Optional[date]:
    """ファイル名（2026-12-28.csv / 2083_20261228.csv 等）から日付を抽出"""
    stem = re.sub(r"^2083[-_\s]+", "", path.stem)
    return parse_date_str(stem)


def normalize_code(raw: str) -> str:
    """東証銘柄コードを正規化（8001.T / 8001 JP → 8001, 130A.T → 130A）"""
    s = str(raw).strip().upper()
    s = re.sub(r"(\.T|\.JP|\.OS|\s+JP|\s+JT)$", "", s)
    s = s.strip()
    return s


def find_col_idx(headers: list[str], priority_groups: list[list[str]], used: set[int]) -> Optional[int]:
    """優先キーワード順で列インデックスを特定（完全一致優先→部分一致）"""
    norm_headers = [re.sub(r"\s+", " ", h.strip().lower()) for h in headers]
    for group in priority_groups:
        # 完全一致を優先
        for kw in group:
            kw_l = kw.lower()
            for idx, h in enumerate(norm_headers):
                if idx in used or not h:
                    continue
                if h == kw_l:
                    return idx
        # 部分一致
        for kw in group:
            kw_l = kw.lower()
            for idx, h in enumerate(norm_headers):
                if idx in used or not h:
                    continue
                if kw_l in h:
                    return idx
    return None


def detect_header_row(rows: list[list[str]]) -> tuple[int, dict[str, Optional[int]]]:
    """CSV上部のメタデータ行を読み飛ばし、明細テーブルのヘッダー行を特定"""
    best_row = -1
    best_cols: dict[str, Optional[int]] = {}
    best_score = -1

    scan_limit = min(len(rows), 60)
    for r_idx in range(scan_limit):
        row = rows[r_idx]
        if len(row) < 3:
            continue
        used: set[int] = set()
        cols: dict[str, Optional[int]] = {}
        for key in ("code", "shares", "name", "price", "market_value", "currency"):
            found = find_col_idx(row, COL_KEYWORDS[key], used)
            cols[key] = found
            if found is not None:
                used.add(found)

        if cols["code"] is None or cols["shares"] is None:
            continue

        score = sum(1 for v in cols.values() if v is not None)
        if cols["name"] is not None:
            score += 1
        if cols["price"] is not None:
            score += 1
        if score > best_score:
            best_score = score
            best_row = r_idx
            best_cols = cols

    if best_row == -1:
        raise ValueError("明細テーブルのヘッダー行（銘柄コード／株数）を特定できませんでした。")
    return best_row, best_cols


def extract_metadata(meta_rows: list[list[str]]) -> dict[str, Any]:
    """テーブル上部のメタデータから基準日・純資産総額・現金等を抽出"""
    parsed_date: Optional[date] = None
    fallback_meta_date: Optional[date] = None
    reported_total_nav: Optional[float] = None
    cash_meta: float = 0.0
    shares_outstanding: Optional[float] = None

    for row in meta_rows:
        cleaned = [c.strip() for c in row if c.strip()]
        if not cleaned:
            continue
        label = cleaned[0].lower()
        row_rest = " ".join(cleaned[1:]) if len(cleaned) > 1 else ""

        # 日付抽出
        if any(k in label for k in ("as of", "nav date", "trade date", "基準日", "データ日付")):
            d = parse_date_str(row_rest) or parse_date_str(cleaned[0])
            if d and parsed_date is None:
                parsed_date = d
        elif any(k in label for k in ("date", "日付", "作成日")):
            d = parse_date_str(row_rest) or parse_date_str(cleaned[0])
            if d and fallback_meta_date is None:
                fallback_meta_date = d

        # 純資産総額（NAV / Total Net Assets）
        if len(cleaned) >= 2 and any(
            k in label for k in ("total net assets", "net asset value", "fund net asset", "純資産総額", "資産総額")
        ) and not any(k in label for k in ("per share", "一口", "1口", "単位")):
            val = parse_number(cleaned[1])
            if val is not None and val > 0:
                reported_total_nav = val

        # 現金成分（Cash Component）
        if len(cleaned) >= 2 and any(
            k in label for k in ("estimated cash", "cash component", "cash amount", "現金")
        ) and "per" not in label:
            val = parse_number(cleaned[1])
            if val is not None:
                cash_meta = val

        # 発行済口数
        if len(cleaned) >= 2 and any(
            k in label for k in ("shares outstanding", "total shares", "発行済口数", "発行済")
        ):
            val = parse_number(cleaned[1])
            if val is not None and val > 0:
                shares_outstanding = val

    return {
        "as_of_date": parsed_date or fallback_meta_date,
        "reported_total_nav": reported_total_nav,
        "cash_meta": cash_meta,
        "shares_outstanding": shares_outstanding,
    }


def is_cash_row(code: str, name: str) -> bool:
    cu = code.upper()
    nu = name.upper()
    if cu in ("CASH", "JPY", "USD", "EUR", "CASH_JPY"):
        return True
    if re.match(r"^(CASH|JPY\s*CASH|現金|キャッシュ|預託金|金銭信託)", nu):
        return True
    return False


def is_total_row(row: list[str]) -> bool:
    first = ""
    for cell in row:
        if cell.strip():
            first = cell.strip().lower()
            break
    if not first:
        return False
    return (
        first in ("total", "subtotal", "grand total", "合計", "小計", "総計")
        or bool(re.match(r"^(total|subtotal|grand total)\b", first))
        or first.startswith(("合計", "小計", "総計"))
    )


def parse_pcf_csv(raw_bytes: bytes, fallback_date: Optional[date] = None) -> dict[str, Any]:
    """PCF CSVバイト列を解析し、1日分のスナップショット辞書を返す"""
    text, encoding = decode_text(raw_bytes)
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        raise ValueError("CSVが空です。")

    header_idx, cols = detect_header_row(rows)
    meta = extract_metadata(rows[:header_idx])
    as_of_date: Optional[date] = meta["as_of_date"] or fallback_date
    has_explicit_date = meta["as_of_date"] is not None

    aggregated: dict[str, dict[str, Any]] = {}
    cash_from_rows = 0.0

    for row in rows[header_idx + 1 :]:
        if not any(c.strip() for c in row):
            continue
        if is_total_row(row):
            continue

        def get_cell(col_key: str) -> str:
            idx = cols.get(col_key)
            if idx is None or idx >= len(row):
                return ""
            return row[idx].strip()

        raw_code = get_cell("code")
        name = get_cell("name")
        code = normalize_code(raw_code)
        shares = parse_number(get_cell("shares"))
        price = parse_number(get_cell("price"))
        market_value = parse_number(get_cell("market_value"))

        if is_cash_row(code, name):
            cash_val = market_value
            if cash_val is None and shares is not None and price is not None:
                cash_val = shares * price
            elif cash_val is None and shares is not None:
                cash_val = shares
            if cash_val is not None:
                cash_from_rows += cash_val
            continue

        if not code or shares is None:
            continue

        if market_value is None and price is not None:
            market_value = shares * price
        if price is None and market_value is not None and shares != 0:
            price = market_value / shares
        if market_value is None:
            market_value = 0.0
        if price is None:
            price = 0.0

        if code in aggregated:
            prev = aggregated[code]
            prev["shares"] += shares
            prev["market_value"] += market_value
            if prev["shares"] != 0:
                prev["price"] = prev["market_value"] / prev["shares"]
            if not prev["name"] and name:
                prev["name"] = name
        else:
            aggregated[code] = {
                "code": code,
                "name": name or code,
                "shares": shares,
                "price": price,
                "market_value": market_value,
            }

    if not aggregated:
        raise ValueError("有効な組入銘柄行を1件も抽出できませんでした。")

    total_equity_value = sum(h["market_value"] for h in aggregated.values())
    cash_jpy = cash_from_rows if cash_from_rows != 0.0 else meta["cash_meta"]
    reported_total_nav = meta["reported_total_nav"]

    # 保有比率算出の分母: 株式＋現金（現金行がない場合で純資産総額が取れていれば純資産総額を採用）
    if cash_jpy > 0 and total_equity_value > 0:
        total_fund_value = total_equity_value + cash_jpy
    elif reported_total_nav and reported_total_nav >= total_equity_value:
        total_fund_value = reported_total_nav
    else:
        total_fund_value = total_equity_value

    holdings: dict[str, dict[str, Any]] = {}
    for code, item in aggregated.items():
        mv = item["market_value"]
        ratio = round((mv / total_fund_value) * 100.0, 3) if total_fund_value > 0 else 0.0
        holdings[code] = {
            "code": code,
            "name": item["name"],
            "shares": to_clean_num(item["shares"]),
            "price": round(item["price"], 3),
            "market_value": round(mv, 2),
            "holding_ratio_pct": ratio,
        }

    return {
        "date": as_of_date.isoformat() if as_of_date else None,
        "has_explicit_date": has_explicit_date,
        "encoding": encoding,
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "total_equity_value": round(total_equity_value, 2),
        "cash_jpy": round(cash_jpy, 2),
        "reported_total_nav": round(reported_total_nav, 2) if reported_total_nav else None,
        "total_fund_value": round(total_fund_value, 2),
        "shares_outstanding": to_clean_num(meta["shares_outstanding"]) if meta["shares_outstanding"] else None,
        "holdings": holdings,
    }


def load_optional_json(candidates: list[Path]) -> dict[str, Any]:
    """任意の補助辞書JSONを読み込む（存在しない場合は空辞書を返す）"""
    for path in candidates:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    print(f"[INFO] 補助辞書を読み込みました: {path}")
                    return data
            except Exception as exc:
                print(f"[WARN] 補助辞書の読み込みをスキップ ({path}): {exc}", file=sys.stderr)
    return {}


def get_display_name(code: str, raw_name: str, name_map: dict[str, Any]) -> str:
    mapped = name_map.get(code)
    if isinstance(mapped, str) and mapped.strip():
        return mapped.strip()
    return raw_name or code


def get_sector_themes(code: str, sector_map: dict[str, Any]) -> tuple[str, list[str]]:
    entry = sector_map.get(code)
    if isinstance(entry, dict):
        sector = str(entry.get("sector") or "未分類")
        raw_themes = entry.get("themes")
        themes = [str(t) for t in raw_themes] if isinstance(raw_themes, list) else []
        return sector, themes
    if isinstance(entry, str) and entry.strip():
        return entry.strip(), []
    return "未分類", []


def load_all_snapshots(raw_dir: Path) -> list[dict[str, Any]]:
    """data/raw_2083/ 配下の全CSVを読み込み、日付昇順でスナップショット一覧を返す"""
    by_date: dict[str, dict[str, Any]] = {}
    csv_files = sorted(raw_dir.glob("*.csv"))
    for path in csv_files:
        try:
            file_date = extract_date_from_filename(path)
            raw = path.read_bytes()
            snap = parse_pcf_csv(raw, fallback_date=file_date)
            # ファイル名に明示日付がある場合はそれを優先（過去手動投入ファイル対応）
            snap_date = file_date.isoformat() if file_date else snap["date"]
            if not snap_date:
                print(f"[WARN] 日付を特定できないCSVをスキップ: {path}", file=sys.stderr)
                continue
            snap["date"] = snap_date
            snap["source_file"] = path.name
            by_date[snap_date] = snap
        except Exception as exc:
            print(f"[WARN] CSV解析に失敗したためスキップ ({path.name}): {exc}", file=sys.stderr)

    return [by_date[d] for d in sorted(by_date.keys())]


def compare_snapshots(
    latest: dict[str, Any],
    base: dict[str, Any],
    period_key: str,
    period_label: str,
    is_partial: bool,
    name_map: dict[str, Any],
    sector_map: dict[str, Any],
) -> dict[str, Any]:
    """2時点のスナップショットを比較し、増減ランキング・新規/除外・トップ15等を生成"""
    curr_map = latest["holdings"]
    prev_map = base["holdings"]
    all_codes = sorted(set(curr_map.keys()) | set(prev_map.keys()))

    items: list[dict[str, Any]] = []
    increased_count = 0
    decreased_count = 0
    unchanged_count = 0
    added_count = 0
    removed_count = 0

    for code in all_codes:
        curr = curr_map.get(code)
        prev = prev_map.get(code)

        curr_shares = float(curr["shares"]) if curr else 0.0
        prev_shares = float(prev["shares"]) if prev else 0.0
        if curr_shares == 0.0 and prev_shares == 0.0:
            continue

        share_diff = curr_shares - prev_shares
        diff_pct = round((share_diff / prev_shares) * 100.0, 3) if prev_shares > 0 else None

        raw_name = (curr or prev)["name"]
        display_name = get_display_name(code, raw_name, name_map)
        sector, themes = get_sector_themes(code, sector_map)

        if prev_shares == 0.0 and curr_shares > 0.0:
            status = "new"
            added_count += 1
        elif curr_shares == 0.0 and prev_shares > 0.0:
            status = "removed"
            removed_count += 1
        elif share_diff > 0:
            status = "increased"
            increased_count += 1
        elif share_diff < 0:
            status = "decreased"
            decreased_count += 1
        else:
            status = "unchanged"
            unchanged_count += 1

        items.append(
            {
                "code": code,
                "name": display_name,
                "sector": sector,
                "themes": themes,
                "prev_shares": to_clean_num(prev_shares),
                "curr_shares": to_clean_num(curr_shares),
                "share_diff": to_clean_num(share_diff),
                "diff_pct": diff_pct,
                "price": curr["price"] if curr else prev["price"],
                "market_value": curr["market_value"] if curr else 0.0,
                "holding_ratio_pct": curr["holding_ratio_pct"] if curr else 0.0,
                "status": status,
            }
        )

    increases = sorted(
        [i for i in items if i["share_diff"] > 0],
        key=lambda x: (-x["share_diff"], x["code"]),
    )
    decreases = sorted(
        [i for i in items if i["share_diff"] < 0],
        key=lambda x: (x["share_diff"], x["code"]),
    )
    added = sorted([i for i in items if i["status"] == "new"], key=lambda x: (-x["market_value"], x["code"]))
    removed = sorted([i for i in items if i["status"] == "removed"], key=lambda x: (x["share_diff"], x["code"]))

    return {
        "key": period_key,
        "label": period_label,
        "base_date": base["date"],
        "latest_date": latest["date"],
        "is_partial": is_partial,
        "summary": {
            "total_holdings": len(curr_map),
            "increased_count": increased_count,
            "decreased_count": decreased_count,
            "unchanged_count": unchanged_count,
            "added_count": added_count,
            "removed_count": removed_count,
            "total_equity_value": latest["total_equity_value"],
            "cash_jpy": latest["cash_jpy"],
            "total_fund_value": latest["total_fund_value"],
        },
        "items": items,
        "increases": increases,
        "decreases": decreases,
        "added": added,
        "removed": removed,
    }


def pick_base_snapshot(snapshots: list[dict[str, Any]], days_ago: int) -> tuple[dict[str, Any], bool]:
    """指定日数前以前の最新スナップショットを選択（履歴不足時は最古を採用しis_partial=True）"""
    if len(snapshots) == 1:
        return snapshots[0], True
    latest = snapshots[-1]
    latest_dt = date.fromisoformat(latest["date"])
    target_dt = latest_dt - timedelta(days=days_ago)

    earlier = [s for s in snapshots[:-1]]
    on_or_before = [s for s in earlier if date.fromisoformat(s["date"]) <= target_dt]
    if on_or_before:
        return on_or_before[-1], False
    return earlier[0], True


def build_history(snapshots: list[dict[str, Any]], name_map: dict[str, Any]) -> dict[str, Any]:
    """注目銘柄トレース用の時系列データを構築（直近MAX_HISTORY_DAYS件）"""
    recent = snapshots[-MAX_HISTORY_DAYS:]
    dates = [s["date"] for s in recent]
    all_codes = sorted({code for s in recent for code in s["holdings"].keys()})

    stocks: dict[str, dict[str, Any]] = {}
    for code in all_codes:
        shares_series: list[int | float] = []
        ratio_series: list[float] = []
        price_series: list[float] = []
        last_raw_name = code
        for s in recent:
            h = s["holdings"].get(code)
            if h:
                shares_series.append(h["shares"])
                ratio_series.append(h["holding_ratio_pct"])
                price_series.append(h["price"])
                last_raw_name = h["name"]
            else:
                shares_series.append(0)
                ratio_series.append(0.0)
                price_series.append(0.0)
        stocks[code] = {
            "name": get_display_name(code, last_raw_name, name_map),
            "shares": shares_series,
            "holding_ratio_pct": ratio_series,
            "price": price_series,
        }

    return {"dates": dates, "stocks": stocks}


def build_output_payload(
    snapshots: list[dict[str, Any]],
    name_map: dict[str, Any],
    sector_map: dict[str, Any],
) -> dict[str, Any]:
    """フロントエンドが読み込む fund_2083.json の最終ペイロードを構築"""
    latest = snapshots[-1]
    prev_day = snapshots[-2] if len(snapshots) >= 2 else latest
    prev_day_partial = len(snapshots) < 2

    week_base, week_partial = pick_base_snapshot(snapshots, days_ago=7)
    three_week_base, three_week_partial = pick_base_snapshot(snapshots, days_ago=21)

    periods = {
        "daily": compare_snapshots(latest, prev_day, "daily", "前日比", prev_day_partial, name_map, sector_map),
        "weekly": compare_snapshots(latest, week_base, "weekly", "週間比較", week_partial, name_map, sector_map),
        "three_weeks": compare_snapshots(
            latest, three_week_base, "three_weeks", "3週間累計", three_week_partial, name_map, sector_map
        ),
    }

    # 最新保有銘柄一覧（保有比率降順）＋ トップ15
    holdings_list = []
    for code, h in latest["holdings"].items():
        sector, themes = get_sector_themes(code, sector_map)
        holdings_list.append(
            {
                "code": code,
                "name": get_display_name(code, h["name"], name_map),
                "sector": sector,
                "themes": themes,
                "shares": h["shares"],
                "price": h["price"],
                "market_value": h["market_value"],
                "holding_ratio_pct": h["holding_ratio_pct"],
            }
        )
    holdings_list.sort(key=lambda x: (-x["holding_ratio_pct"], -x["market_value"], x["code"]))

    top15 = []
    for rank, item in enumerate(holdings_list[:15], start=1):
        entry = dict(item)
        entry["rank"] = rank
        top15.append(entry)

    return {
        "schema_version": "1.0",
        "fund_code": FUND_CODE,
        "fund_name": FUND_NAME,
        "source_url": PCF_URL,
        "generated_at": datetime.now(JST).isoformat(timespec="seconds"),
        "latest_date": latest["date"],
        "snapshot_count": len(snapshots),
        "single_snapshot": len(snapshots) < 2,
        "available_dates": [s["date"] for s in snapshots],
        "summary": {
            "total_holdings": len(latest["holdings"]),
            "total_equity_value": latest["total_equity_value"],
            "cash_jpy": latest["cash_jpy"],
            "reported_total_nav": latest["reported_total_nav"],
            "total_fund_value": latest["total_fund_value"],
            "shares_outstanding": latest["shares_outstanding"],
        },
        "top15_holdings": top15,
        "holdings": holdings_list,
        "periods": periods,
        "history": build_history(snapshots, name_map),
    }


def main() -> None:
    offline = "--offline" in sys.argv
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RAW_DIR.mkdir(parents=True, exist_ok=True)

    today_jst = datetime.now(JST).date()

    if not offline:
        print(f"[INFO] 取得開始: {PCF_URL}")
        raw_bytes = fetch_csv_bytes(PCF_URL)
        parsed = parse_pcf_csv(raw_bytes, fallback_date=today_jst)
        target_date = parsed["date"] or today_jst.isoformat()
        new_hash = parsed["sha256"]

        # 日付がCSV内に明示されていない場合に、直近CSVと同一内容なら重複保存しない
        existing_files = sorted(RAW_DIR.glob("*.csv"))
        skip_save = False
        if not parsed["has_explicit_date"] and existing_files:
            latest_existing = existing_files[-1]
            existing_hash = hashlib.sha256(latest_existing.read_bytes()).hexdigest()
            if existing_hash == new_hash:
                print(
                    f"[INFO] 直近ファイル（{latest_existing.name}）と完全に同一内容のため、"
                    "重複日付での新規保存をスキップしました。"
                )
                skip_save = True

        if not skip_save:
            out_csv = RAW_DIR / f"{target_date}.csv"
            out_csv.write_bytes(raw_bytes)
            print(
                f"[INFO] CSV保存完了: {out_csv} "
                f"(基準日={target_date}, 文字コード={parsed['encoding']}, 銘柄数={len(parsed['holdings'])})"
            )
    else:
        print("[INFO] オフラインモード: 保存済みCSVからJSONを再生成します。")

    snapshots = load_all_snapshots(RAW_DIR)
    if not snapshots:
        raise RuntimeError(f"{RAW_DIR} に有効なCSVが1件も存在しません。")

    name_map = load_optional_json([DATA_DIR / "name_map.json", Path("name_map.json")])
    sector_map = load_optional_json([DATA_DIR / "sector_theme_map.json", Path("sector_theme_map.json")])

    payload = build_output_payload(snapshots, name_map, sector_map)
    OUTPUT_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    daily_s = payload["periods"]["daily"]["summary"]
    print(
        f"[INFO] JSON出力完了: {OUTPUT_JSON} "
        f"(最新日={payload['latest_date']}, 比較日数={payload['snapshot_count']}, "
        f"保有={daily_s['total_holdings']}銘柄, 増加={daily_s['increased_count']}, "
        f"減少={daily_s['decreased_count']}, 新規={daily_s['added_count']}, 除外={daily_s['removed_count']})"
    )


if __name__ == "__main__":
    main()
