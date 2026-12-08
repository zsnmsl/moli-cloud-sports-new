# -*- coding: utf-8 -*-
"""轨迹勾选：目录里所有 .json 归为一类池子，用户在界面上打勾决定用哪几条。

不再按跑区名分配轨迹——``data/tracks/<学校>/`` 下的每个 ``.json`` 都是一条
独立轨迹；勾了哪几条，跑步时就在哪几条里随机；一条没勾就是没有可用轨迹。

未勾选 = 该场地没有可用轨迹；勾选结果**按学校+场地共享**，存在 ``data/track_selection.json``：
``{"158": {"北操场": ["北操场", "北操场__2"], "南操场": ["南操场"]}}``
（存文件名，不带 .json）。同场地的不同账号共享，北/南操场分开。
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
SELECTION_PATH = ROOT / "data" / "track_selection.json"
_LOCK = threading.RLock()


def pool(tracks_dir: Any) -> list[str]:
    """轨迹目录下全部 .json 的名字（不带后缀，按名称排序）；目录不存在返回空。"""
    try:
        d = Path(tracks_dir)
    except (TypeError, ValueError):
        return []
    if not d.is_dir():
        return []
    try:
        names = [p.stem for p in d.iterdir() if p.is_file() and p.suffix.lower() == ".json"]
    except OSError:
        return []
    return sorted(names, key=str.casefold)


def _load() -> dict[str, Any]:
    try:
        raw = json.loads(SELECTION_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _save(data: dict[str, Any]) -> None:
    SELECTION_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SELECTION_PATH.with_name(f"{SELECTION_PATH.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(SELECTION_PATH)


def _area_key(ra_name: Any) -> str:
    """把跑区名归一到共享场地名，让同场地的不同年级/性别账号共用勾选记忆。"""
    name = str(ra_name or "").strip()
    for prefix in (
        "大一女生跑", "大一男生跑", "大二女生跑", "大二男生跑",
        "大三女生跑", "大三男生跑", "大四女生跑", "大四男生跑",
    ):
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    return name.lstrip("-—_ ：: ").strip() or str(ra_name or "").strip()


def _rows(school_code: Any) -> dict[str, list[str]]:
    """该校的 {跑区: [轨迹名]}；旧版是纯数组（不分跑区），读到就当空。"""
    code = str(school_code or "").strip()
    if not code:
        return {}
    raw = _load().get(code)
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[str]] = {}
    for ra, files in raw.items():
        if not isinstance(files, list):
            continue
        names: list[str] = []
        for name in files:
            text = str(name or "").strip()
            if text and text not in names:
                names.append(text)
        if names:
            out[str(ra)] = names
    return out


def selected(school_code: Any, ra_name: Any = "") -> list[str]:
    """该场地勾选过的轨迹名（不带后缀）；没勾选返回空列表。

    勾选按学校+场地共享：同场地的不同年级/性别账号切账号后自动恢复；
    北操场和南操场仍然分开。旧的精确跑区名记录会兼容读取。
    """
    ra = str(ra_name or "").strip()
    if not ra:
        return []
    rows = _rows(school_code)
    key = _area_key(ra)
    if key in rows:
        return rows[key]
    for old_key, files in rows.items():
        if _area_key(old_key) == key:
            return files
    return []


def set_selected(school_code: Any, ra_name: Any, files: Any,
                 tracks_dir: Any = None) -> list[str]:
    """保存**某个跑区**的勾选（整组覆盖）；空列表等于该跑区取消勾选、退回整个目录。"""
    code = str(school_code or "").strip()
    ra = str(ra_name or "").strip()
    if not code:
        raise ValueError("学校不能为空")
    if not ra:
        raise ValueError("跑区不能为空")
    wanted: list[str] = []
    for raw in (files or []):
        text = Path(str(raw or "").strip()).stem
        if text and text not in wanted:
            wanted.append(text)
    if tracks_dir is not None:
        have = {n.casefold() for n in pool(tracks_dir)}
        wanted = [n for n in wanted if n.casefold() in have]
    key = _area_key(ra)
    with _LOCK:
        data = _load()
        rows = data.get(code)
        if not isinstance(rows, dict):
            rows = {}
        # 统一写到共享场地 key，并移除旧的精确跑区记录，避免两套记忆并存。
        for old_key in [k for k in rows if _area_key(k) == key]:
            rows.pop(old_key, None)
        if wanted:
            rows[key] = wanted
        else:
            rows.pop(key, None)
        if rows:
            data[code] = rows
        else:
            data.pop(code, None)
        _save(data)
        return list(wanted)


def paths_for(school_code: Any, ra_name: Any, tracks_dir: Any) -> list[str]:
    """该跑区本次可用的轨迹：只返回明确勾选且真实存在的文件。

    未勾选 = 无可用轨迹；不再回退整个目录，避免“没勾选却全随机”。
    """
    d = Path(tracks_dir)
    all_names = pool(d)
    if not all_names:
        return []
    chosen = selected(school_code, ra_name)
    if not chosen:
        return []
    by_stem = {n.casefold(): n for n in all_names}
    picked = [by_stem[c.casefold()] for c in chosen if c.casefold() in by_stem]
    return [str(d / f"{n}.json") for n in picked]
