# -*- coding: utf-8 -*-
"""exporter.py —— 把本学期运动记录导出成本机文件（CSV / JSON）

上游 /run/crsReocordInfoList 返回的是"按月分组"的结构：

    {"data": {"sumKm": "12.50", "sumNumber": 5,
              "rank": [{"year": "2026", "month": "11", "monthKm": "12.50",
                        "rankList": [{"id": "...", "raName": "蔚然运动场",
                                      "recordMileage": "2.10", "isQualified": "1",
                                      "endTime": "2026-11-19 07:12:33", ...}]}]}}

这里把它摊平成"一行一条记录"，再落成两种文件：

    data/exports/records_<学号>_<时间戳>.csv    Excel 直接双击能开（带 BOM，中文不乱码）
    data/exports/records_<学号>_<时间戳>.json   原始结构 + 摊平后的 rows，给脚本用

只读上游数据、只写本机文件，不改任何服务端状态。
"""
from __future__ import annotations

import csv
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from services import AppError

ROOT = Path(__file__).resolve().parent
EXPORT_DIR = ROOT / "data" / "exports"

CSV_HEADER = ["日期", "跑区", "里程(km)", "是否达标", "用时(秒)", "记录ID"]

_SAFE_RE = re.compile(r"[^0-9A-Za-z_\-\u4e00-\u9fff]+")


def _safe(text: Any, limit: int = 40) -> str:
    out = _SAFE_RE.sub("_", str(text or "").strip())
    return out[:limit].strip("_") or "unknown"


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def _pick(item: dict, *keys: str) -> Any:
    for key in keys:
        if item.get(key) not in (None, ""):
            return item[key]
    return ""


_DATE_ISO = re.compile(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})")
_DATE_DAY_CN = re.compile(r"(\d{1,2})\s*日")
_DATE_MD = re.compile(r"^\s*(\d{1,2})\s*[-/.]\s*(\d{1,2})(?!\d)")


def record_date(item: dict[str, Any], year: str = "", month: str = "", when: str = "") -> str:
    """把平台各式各样的日期写法归一成 YYYY-MM-DD。

    同一个平台不同学校给的格式不一样：
      - "2026-12-06 16:35:22"（ISO，最常见）
      - "06日 16:35"（只有日，年/月在按月分组的 year/month 里）
      - "12-06 16:35"（月-日）
    以前只拿 `when[:10]` 跟今天比，后两种写法**永远**对不上，于是"今天明明跑了"也显示未跑。
    """
    texts = [str(when or "")]
    for key in ("endTime", "recordEndTime", "recordStartTime", "startTime",
                "createTime", "recordDate", "day", "date"):
        value = item.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            texts.append(str(value))
    for text in texts:
        match = _DATE_ISO.search(text)
        if match:
            return "%04d-%02d-%02d" % (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    mon_num = int(month) if str(month).isdigit() else 0
    year_txt = str(year or "").strip()
    if year_txt.isdigit() and mon_num:
        for text in texts:
            match = _DATE_DAY_CN.search(text)
            if match:
                return "%04d-%02d-%02d" % (int(year_txt), mon_num, int(match.group(1)))
    if year_txt.isdigit():
        for text in texts:
            match = _DATE_MD.match(text)
            if match:
                return "%04d-%02d-%02d" % (int(year_txt), int(match.group(1)), int(match.group(2)))
    head = str(when or "").strip()[:10]
    return head if head.count("-") == 2 else ""


def extract_rows(records: Any) -> list[dict[str, Any]]:
    """把按月分组结构摊平；对缺字段、类型怪的数据一律容错。"""
    data = records.get("data") if isinstance(records, dict) else None
    if not isinstance(data, dict):
        data = records if isinstance(records, dict) else {}
    months = data.get("rank") or []
    rows: list[dict[str, Any]] = []
    if not isinstance(months, list):
        return rows
    for month in months:
        if not isinstance(month, dict):
            continue
        year = str(month.get("year") or "").strip()
        mon = str(month.get("month") or "").strip()
        items = month.get("rankList") or []
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            when = str(_pick(item, "endTime", "recordEndTime", "recordStartTime") or "").strip()
            if not when and year and mon:
                when = f"{year}-{int(mon):02d}" if mon.isdigit() else f"{year}-{mon}"
            km = _num(_pick(item, "recordMileage", "mileage"))
            qualified = str(_pick(item, "isQualified", "qualified")).strip() in ("1", "Y", "y", "true", "True")
            rows.append({
                "when": when,
                "date": record_date(item, year, mon, when),
                "ra_name": str(_pick(item, "raName", "raId") or "").strip(),
                "km": round(km, 2),
                "qualified": qualified,
                "duration": int(_num(_pick(item, "duration", "recordDuration"))),
                "record_id": str(_pick(item, "id", "recordId") or "").strip(),
                "year": year,
                "month": mon,
            })
    rows.sort(key=lambda r: r["when"])
    return rows


def summarize(records: Any, rows: list[dict[str, Any]]) -> dict[str, Any]:
    data = (records.get("data") if isinstance(records, dict) else None) or {}
    total_km = _num(data.get("sumKm")) or round(sum(r["km"] for r in rows), 2)
    qualified = sum(1 for r in rows if r["qualified"])
    months = sorted({(r["year"], r["month"]) for r in rows if r["year"] and r["month"]})
    return {
        "runs": len(rows),
        "qualified": qualified,
        "total_km": round(total_km, 2),
        "sum_number": data.get("sumNumber"),
        "months": len(months),
        "first": rows[0]["when"] if rows else "",
        "last": rows[-1]["when"] if rows else "",
    }


def _target_path(school_code: str, user: str, kind: str, out_dir: Path | None) -> Path:
    folder = Path(out_dir) if out_dir else EXPORT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    who = _safe(user or school_code or "moli", 20)
    path = folder / f"records_{who}_{stamp}.{kind}"
    if not path.exists():
        return path
    # 同一秒里连点两次导出：加序号，别把上一份盖掉
    for idx in range(2, 100):
        alt = folder / f"records_{who}_{stamp}_{idx}.{kind}"
        if not alt.exists():
            return alt
    return path


def write_csv(rows: Iterable[dict[str, Any]], path: Path) -> int:
    rows = list(rows)
    # utf-8-sig：Excel 双击打开中文表头不亂碼
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(CSV_HEADER)
        for row in rows:
            def safe(value):
                text = str(value or "")
                # Excel/表格软件会把 = + - @ 开头当公式执行，统一前置单引号。
                return "'" + text if text.startswith(("=", "+", "-", "@")) else text
            writer.writerow([
                safe(row["when"]), safe(row["ra_name"]), f'{row["km"]:.2f}',
                "达标" if row["qualified"] else "不达标",
                safe(row["duration"]), safe(row["record_id"]),
            ])
    return len(rows)


def export(records: Any, kind: str = "csv", out_dir: Path | str | None = None,
           school_code: str = "", user: str = "") -> dict[str, Any]:
    """导出一次，返回 {path, dir, rows, summary}；没有记录时抛 AppError。"""
    kind = "json" if str(kind).lower() == "json" else "csv"
    rows = extract_rows(records)
    summary = summarize(records, rows)
    if not rows:
        raise AppError("本学期还没有运动记录，暂无可导出的内容")
    path = _target_path(school_code, user, kind,
                        Path(out_dir) if out_dir else None)
    if kind == "json":
        path.write_text(json.dumps(
            {"exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
             "summary": summary, "rows": rows, "raw": records},
            ensure_ascii=False, indent=2,
        ), encoding="utf-8")
    else:
        write_csv(rows, path)
    return {"path": str(path), "dir": str(path.parent), "kind": kind,
            "rows": len(rows), "summary": summary}


# ── 自测：python exporter.py --demo ───────────────────────────────────────

if __name__ == "__main__":
    import sys

    for stream in (sys.stdout, sys.stderr):
        if stream.encoding and stream.encoding.lower().replace("-", "") != "utf8":
            stream.reconfigure(encoding="utf-8")

    demo = {"code": 200, "msg": "操作成功", "data": {
        "sumKm": "6.42", "sumNumber": 3,
        "rank": [
            {"year": "2026", "month": "10", "monthKm": "2.10", "rankList": [
                {"id": "R2", "raName": "蔚然运动场", "recordMileage": "2.10", "isQualified": "1",
                 "endTime": "2026-10-28 07:02:11", "duration": "860"},
            ]},
            {"year": "2026", "month": "11", "monthKm": "4.32", "rankList": [
                {"id": "R1", "raName": "蔚然运动场", "recordMileage": "2.20", "isQualified": "1",
                 "endTime": "2026-11-19 07:12:33", "duration": "905"},
                {"id": "R3", "raName": "南操场", "recordMileage": "2.12", "isQualified": "0",
                 "endTime": "2026-11-20 06:50:02", "duration": "0"},
                {"raName": "缺字段的一条", "recordMileage": "怪值"},
            ]},
        ]}}
    out = Path(__file__).resolve().parent / "data" / "exports"
    for k in ("csv", "json"):
        r = export(demo, kind=k, out_dir=out, school_code="106", user="20230001")
        print(k, "->", r["path"])
        print("   行数", r["rows"], "摘要", r["summary"])
    csv_path = sorted(out.glob("*.csv"))[-1]
    print("\nCSV 预览:")
    print(csv_path.read_text(encoding="utf-8-sig"))
