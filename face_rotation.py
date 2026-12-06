# -*- coding: utf-8 -*-
"""刷脸照片轮换：同一组照片里一轮不重复地取，轮完才回到开头。

原来是 `random.choice(池)`：池子里 2~4 张时，一次跑步里录入一次、每个抽查点
再各取一次，很容易连着几次都是同一张——真机是"每次刷脸都是新的一帧"，
连着给同一张不真实，也让多张照片失去意义。

现在的规则：
  - 本轮没用过的照片里随机取（随机顺序，但一轮内绝不重复）；
  - 连着两次提交绝不会是同一张（池里至少两张时）——上一张要等本轮其余都用完才回来；
  - 一轮走完才开新一轮，且新一轮第一张不会等于上一轮最后那张；
  - 状态落在 `data/face_rotation.json`，按“账号+照片池”隔离；重启、换账号、换命令行都接着上一轮走；
  - 池子增删照片自愈：删掉的照片自动从"已用"里清掉，新加的立刻可用；
  - 池里只剩一张时直接返回，不写状态。

并发：进程内用一把 RLock；状态文件走"读-改-写 + 临时文件 replace"。
两个进程同时取片时最坏只是各取一张、偶尔重复一次，不会写坏文件。
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import threading
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent
DEFAULT_STATE_PATH = ROOT / "data" / "face_rotation.json"
# 状态文件只保留最近这么多个池，避免方案建了删、删了建之后文件无限增长。
MAX_POOLS = 50

_LOCK = threading.RLock()


def _items(paths: Iterable[Any]) -> dict[str, str]:
    """照片名 -> 原始路径；同名只留第一条（data/faces 是平铺目录，重名不会发生）。"""
    by_name: dict[str, str] = {}
    for raw in paths or []:
        text = str(raw or "").strip()
        if not text:
            continue
        name = Path(text).name
        if name and name not in by_name:
            by_name[name] = text
    return by_name


def _pool_key(names: list[str], account_key: str = "") -> str:
    # 同一照片方案被多个账号绑定也不能共用“上一轮/上一张”状态。
    return hashlib.sha1((str(account_key) + "\0" + "\n".join(names)).encode("utf-8")).hexdigest()[:16]


def _load(state_path: Path) -> tuple[str, dict[str, Any]]:
    """返回 (上一张提交过的照片名, 各池的已用列表)。文件坏了就当全新开始。"""
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", {}
    if not isinstance(raw, dict):
        return "", {}
    pools = raw.get("pools")
    return str(raw.get("last") or ""), (pools if isinstance(pools, dict) else {})


def _save(state_path: Path, last: str, pools: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_name(f"{state_path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"last": last, "pools": pools}, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(state_path)


def pick_detail(paths: Iterable[Any],
                state_path: Path | str | None = None,
                account_key: str = "") -> tuple[str, int, int]:
    """取一张照片，同时返回 (原始路径, 本轮已用张数, 池大小) —— 日志用得上。

    入参是本次可用的照片路径（调用方已经确认文件存在）。池里只有一张时
    原样返回，不动状态文件。
    """
    by_name = _items(paths)
    if not by_name:
        raise ValueError("没有可用的人脸照片")
    if len(by_name) == 1:
        name = next(iter(by_name))
        return by_name[name], 1, 1

    names = sorted(by_name)
    key = _pool_key(names, account_key)
    target = Path(state_path) if state_path else DEFAULT_STATE_PATH

    with _LOCK:
        # "上一张"存在文件顶层、不按池分开：方案里增删照片会换池指纹，
        # 但"刚才提交的是哪张脸"是同一件事，跨池也要排掉，否则改完方案第一枪
        # 就可能又给同一张。
        last, pools = _load(target)
        row = pools.get(key) if isinstance(pools.get(key), dict) else {}
        used = [str(name) for name in (row.get("used") or []) if isinstance(name, str)]
        # 池里已经删掉的照片不算"已用"，方案换过照片也不会卡住轮换。
        used = [name for name in dict.fromkeys(used) if name in by_name]
        # 上一张刚刚提交过，本轮其余照片都用完时才轮到它——所以每次取片都要排掉它，
        # 保证"连着两次提交同一张"永远不发生（池里至少两张时）。
        avail = [name for name in names if name not in used and name != last]
        if not avail:
            # 本轮走完（或只剩上一张没用）：重开一轮，新一轮第一张不接上一轮最后那张。
            used = []
            avail = [name for name in names if name != last] or list(names)
        chosen = random.choice(avail)
        used.append(chosen)
        pools.pop(key, None)      # 挪到末尾，让 MAX_POOLS 淘汰的是最久没动的旧池
        pools[key] = {"used": used}
        while len(pools) > MAX_POOLS:
            pools.pop(next(iter(pools)), None)
        _save(target, chosen, pools)
        return by_name[chosen], len(used), len(names)


def pick(paths: Iterable[Any], state_path: Path | str | None = None,
         account_key: str = "") -> str:
    """取一张照片的原始路径（只关心结果时用这个）。"""
    return pick_detail(paths, state_path, account_key)[0]
