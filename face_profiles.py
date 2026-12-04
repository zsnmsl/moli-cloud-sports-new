# -*- coding: utf-8 -*-
"""人脸方案库：多个命名方案，各方案一组照片，账号之间共享并可随时切换。"""
from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
PROFILES_PATH = ROOT / "data" / "face_profiles.json"
_LOCK = threading.RLock()
_NAME_RE = re.compile(r"^[^\\/:*?\"<>|\r\n]{1,40}$")


def _name(value: Any) -> str:
    text = str(value or "").strip()
    if not text or not _NAME_RE.match(text) or text in (".", ".."):
        raise ValueError("方案名不能为空，且不能包含路径或特殊字符")
    return text


def _photo_name(value: Any) -> str:
    text = Path(str(value or "")).name
    if not text or text != str(value or "").strip():
        raise ValueError("照片名不合法")
    return text


def _load() -> dict[str, Any]:
    if not PROFILES_PATH.is_file():
        return {"active": "", "profiles": []}
    try:
        raw = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {"active": "", "profiles": []}
        return {"active": str(raw.get("active") or ""),
                "profiles": raw.get("profiles") if isinstance(raw.get("profiles"), list) else []}
    except (OSError, ValueError):
        return {"active": "", "profiles": []}


def _save(data: dict[str, Any]) -> None:
    PROFILES_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PROFILES_PATH.with_name(f"{PROFILES_PATH.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(PROFILES_PATH)


def _public(data: dict[str, Any]) -> dict[str, Any]:
    # 首次使用：已有照片自动归入默认方案，不移动、不删除原文件。
    if not data.get("profiles") and not PROFILES_PATH.is_file():
        faces = ROOT / "data" / "faces"
        photos = [p.name for p in sorted(faces.glob("*.jpg"))] if faces.is_dir() else []
        if photos:
            data = {"active": "方案一", "profiles": [{"name": "方案一", "photos": photos}]}
            _save(data)

    names: list[str] = []
    rows = []
    for row in data.get("profiles", []):
        if not isinstance(row, dict):
            continue
        try:
            name = _name(row.get("name"))
        except ValueError:
            continue
        if name in names:
            continue
        photos = []
        for raw in row.get("photos", []) if isinstance(row.get("photos"), list) else []:
            try:
                photo = _photo_name(raw)
            except ValueError:
                continue
            if photo not in photos:
                photos.append(photo)
        rows.append({"name": name, "photos": photos})
        names.append(name)
    active = str(data.get("active") or "")
    if active not in names:
        active = names[0] if names else ""
    return {"active": active, "profiles": rows}


def status() -> dict[str, Any]:
    with _LOCK:
        return _public(_load())


def add_profile(name: Any) -> dict[str, Any]:
    name = _name(name)
    with _LOCK:
        raw = _load()
        data = _public(raw)
        if any(row["name"] == name for row in data["profiles"]):
            raise ValueError("方案名已存在")
        data["profiles"].append({"name": name, "photos": []})
        data["active"] = name
        _save(data)
        return data


def select_profile(name: Any) -> dict[str, Any]:
    name = _name(name)
    with _LOCK:
        data = _public(_load())
        if not any(row["name"] == name for row in data["profiles"]):
            raise ValueError("人脸方案不存在")
        data["active"] = name
        _save(data)
        return data


def rename_profile(old: Any, new: Any) -> dict[str, Any]:
    old, new = _name(old), _name(new)
    with _LOCK:
        data = _public(_load())
        row = next((r for r in data["profiles"] if r["name"] == old), None)
        if row is None:
            raise ValueError("人脸方案不存在")
        if any(r["name"] == new for r in data["profiles"] if r is not row):
            raise ValueError("方案名已存在")
        row["name"] = new
        if data["active"] == old:
            data["active"] = new
        _save(data)
        return data


def remove_profile(name: Any) -> dict[str, Any]:
    name = _name(name)
    with _LOCK:
        data = _public(_load())
        before = len(data["profiles"])
        data["profiles"] = [row for row in data["profiles"] if row["name"] != name]
        if len(data["profiles"]) == before:
            raise ValueError("人脸方案不存在")
        if data["active"] == name:
            data["active"] = ""
        _save(data)
        return data


def add_photo(profile: Any, photo: Any) -> dict[str, Any]:
    profile, photo = _name(profile), _photo_name(photo)
    with _LOCK:
        data = _public(_load())
        row = next((r for r in data["profiles"] if r["name"] == profile), None)
        if row is None:
            raise ValueError("人脸方案不存在")
        if photo not in row["photos"]:
            row["photos"].append(photo)
        data["active"] = profile
        _save(data)
        return data


def remove_photo(profile: Any, photo: Any) -> dict[str, Any]:
    profile, photo = _name(profile), _photo_name(photo)
    with _LOCK:
        data = _public(_load())
        row = next((r for r in data["profiles"] if r["name"] == profile), None)
        if row is None:
            raise ValueError("人脸方案不存在")
        row["photos"] = [name for name in row["photos"] if name != photo]
        _save(data)
        return data


def paths_for(profile: Any) -> list[str]:
    """指定方案里真实存在的照片；方案不存在或没照片就返回空。"""
    name = str(profile or "").strip()
    if not name:
        return []
    data = status()
    row = next((row for row in data["profiles"] if row["name"] == name), None)
    if row is None:
        return []
    return [str(ROOT / "data" / "faces" / photo)
            for photo in row["photos"] if (ROOT / "data" / "faces" / photo).is_file()]


def active_paths() -> list[str]:
    """只返回当前方案且真实存在的照片；空方案不会误用其他照片。"""
    data = status()
    return paths_for(data["active"])
