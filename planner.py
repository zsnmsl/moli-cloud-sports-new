# -*- coding: utf-8 -*-
"""planner.py —— 自动跑步计划（本机定时，不依赖前台界面）

界面只负责写入配置；真正的"到点开跑"活在一条后台线程里，每 20 秒看一次表，
时间到了就把一次跑步交给 services 的业务层执行。计划本身和执行记录都落在
data/plan.json，关掉界面再打开仍在；进程退出计时即停（不做开机自启）。

三种模式：

    daily    每天都跑：在 times 里每个时刻各跑一次，一天最多 max_per_day 次
    quota    补到目标：本学期已完成次数 < 目标次数就排一次（目标优先取计划里填的，
             没填就用平台下发的 raTargetNum）
    catchup  一次补 N 次：连续补 catchup_count 次，两次之间至少隔 min_gap_minutes，
             补满自动关闭

四条硬约束（都是为了不把上游打成筛子、也不把本机跑崩）：

1. 只有本机有登录态（plan["session"] 里带 token）时才执行；没有就提示一次，
   5 分钟内不再重复尝试。
2. 失败进冷却：连续异常（token 失效、上游 500、成绩不合格）后等 30 分钟，
   不连续重试；冷却期内界面仍可手动「立即跑一次」（手动触发不受冷却限制，
   但仍受"同一时间只跑一个"约束）。
3. 同一次跑步不会并发：正在跑时 tick 直接返回。
4. 每个执行过的时刻都会记账（state["days"][日期]["fired"]），慢速模式跑到一半
   重启也不会把同一个时刻再触发一遍；错过超过 SLOT_GRACE_MIN 分钟的时刻只记账、
   不补跑（否则晚上才开客户端会一次连跑好几趟）。

调用方（bridge.py）需要：

    planner.attach(loop)                 # 把桥接层的事件循环交给它
    planner.start()                      # 起后台线程（重复调用无副作用）
    planner.set_session(登录返回的那份 dict)
    planner.configure({...})             # 界面保存计划
    planner.status()                     # 界面轮询状态
    planner.run_now()                    # 界面「立即跑一次」
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import random
import re
import threading
from pathlib import Path
from typing import Any

import accounts
import services
import secure_store
from services import AppError

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent
PLAN_PATH = ROOT / "data" / "plan.json"

TICK_SECONDS = 20.0          # 看表间隔
MAX_TIMES = 6                # 每天最多几个时刻
SLOT_GRACE_MIN = 120         # 到点后多久内还算这一班；超过就只记账、不补跑
MAX_DAYS_KEPT = 45           # 执行记录保留天数
RUN_ERROR_HOLD_MIN = 30      # 失败后的冷却
NO_SESSION_HOLD_MIN = 5      # 没登录态时的提示间隔
SUBMIT_TIMEOUT_S = 900.0     # 提交一次跑步（快速模式同步跑完，给足时间）
LOGIN_TIMEOUT_S = 120.0      # 自动重登一次登录的超时
TASK_TIMEOUT_S = 5400.0      # 慢速模式等任务跑完的总上限
TASK_POLL_S = 8.0            # 慢速任务轮询间隔

MODES = ("daily", "quota", "catchup")
MODE_LABEL = {"daily": "按时间", "quota": "补到目标次数", "catchup": "一次补 N 次"}

_TIME_RE = re.compile(r"^\s*([01]?\d|2[0-3])\s*[:：]\s*([0-5]?\d)\s*$")

DEFAULT: dict[str, Any] = {
    "enabled": False,
    "mode": "daily",
    "times": ["06:30"],        # daily 模式的时刻表 HH:MM
    "weekdays": [1, 2, 3, 4, 5, 6, 7],   # 1=周一 … 7=周日
    "distance": 2000,          # 每次目标距离（米）
    "ra_name": "",             # 留空 = 用登录时的第一个跑区
    "fast": False,             # False = 慢速（模拟真实时长，刷脸抽查更贴近真机）
    "max_per_day": 2,
    "min_gap_minutes": 90,     # 两次之间至少隔多久
    "jitter_minutes": 8,       # 兼容旧配置：只有它时按 ±N 分钟
    "jitter_min_minutes": -8,  # 浮动下限（分钟，负数=提前）
    "jitter_max_minutes": 8,   # 浮动上限（分钟，正数=推迟）
    "catchup_count": 1,        # catchup 模式总共补几次
    "target_count": 0,         # quota 模式的目标次数；0 = 读平台
    "auto_relogin": False,     # 登录态失效时用本机保存的凭据自动重登
    "multi_gap_min_seconds": 10,   # 多账号自动计划错峰区间（10~30 秒）
    "multi_gap_max_seconds": 30,
    "session": None,           # 登录态快照（含 token，只存本机）
    "state": {},
}

_lock = threading.RLock()
_plan: dict[str, Any] | None = None
_loop: asyncio.AbstractEventLoop | None = None
_thread: threading.Thread | None = None
_stop = threading.Event()
_busy: dict[str, Any] = {"running": False, "since": "", "reason": "", "progress": ""}


# ── 小工具 ────────────────────────────────────────────────────────────────


def _now() -> dt.datetime:
    return dt.datetime.now()


def _iso(t: dt.datetime | None = None) -> str:
    return (t or _now()).strftime("%Y-%m-%d %H:%M:%S")


def _parse_iso(text: str) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(str(text), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _clamp(value: Any, low: int, high: int, default: int) -> int:
    n = _to_int(value, default)
    return max(low, min(high, n))


def _clean_times(raw: Any) -> list[str]:
    """时刻表规范化：接受 ["6:30","18:00"] 或 "6:30,18:00"，去重排序。"""
    items: list[Any]
    if isinstance(raw, str):
        items = re.split(r"[,，;；\s]+", raw)
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        items = []
    out: list[str] = []
    for item in items:
        m = _TIME_RE.match(str(item or ""))
        if not m:
            continue
        hhmm = f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"
        if hhmm not in out:
            out.append(hhmm)
    out.sort()
    return out[:MAX_TIMES] or list(DEFAULT["times"])


def _clean_weekdays(raw: Any) -> list[int]:
    items = raw if isinstance(raw, (list, tuple)) else re.split(r"[,，\s]+", str(raw or ""))
    days: list[int] = []
    for item in items:
        n = _to_int(item, 0)
        if 1 <= n <= 7 and n not in days:
            days.append(n)
    return sorted(days) or list(DEFAULT["weekdays"])


def _clean_session(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    token = str(raw.get("token") or "").strip()
    if not token:
        return None
    areas = raw.get("run_areas") or []
    names: list[str] = []
    for a in areas:
        if isinstance(a, dict):
            names.append(str(a.get("raName") or ""))
        elif isinstance(a, str):
            names.append(a)
    return {
        "user": str(raw.get("user") or ""),
        "school_code": str(raw.get("school_code") or ""),
        "uuid": str(raw.get("uuid") or ""),
        "device_name": str(raw.get("device_name") or ""),
        "token": token,
        "real_name": str(raw.get("realName") or raw.get("real_name") or ""),
        "run_areas": [n for n in names if n][:30],
        "saved_at": str(raw.get("saved_at") or _iso()),
    }


def _clean_state(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    days_in = raw.get("days") if isinstance(raw.get("days"), dict) else {}
    days: dict[str, dict[str, Any]] = {}
    for day, row in list(days_in.items())[-MAX_DAYS_KEPT:]:
        if not isinstance(row, dict):
            continue
        fired = row.get("fired") if isinstance(row.get("fired"), list) else []
        days[str(day)] = {
            "count": _clamp(row.get("count"), 0, 99, 0),
            "last_at": str(row.get("last_at") or ""),
            "fired": [str(t) for t in fired][:MAX_TIMES],
        }
    last = raw.get("last") if isinstance(raw.get("last"), dict) else {}
    return {
        "days": days,
        "last": {
            "at": str(last.get("at") or ""),
            "ok": bool(last.get("ok")),
            "msg": str(last.get("msg") or ""),
            "mode": str(last.get("mode") or ""),
            "distance": _to_int(last.get("distance")),
        } if last else {},
        "total_ok": _clamp(raw.get("total_ok"), 0, 9999, 0),
        "total_fail": _clamp(raw.get("total_fail"), 0, 9999, 0),
        "catchup_done": _clamp(raw.get("catchup_done"), 0, 999, 0),
        "hold_until": str(raw.get("hold_until") or ""),
        "relogin_error": str(raw.get("relogin_error") or ""),
        "last_relogin_at": str(raw.get("last_relogin_at") or ""),
        "remain": raw.get("remain") if isinstance(raw.get("remain"), int) else None,
        "target": raw.get("target") if isinstance(raw.get("target"), int) else None,
        "force": False,
    }


def _normalize(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    plan = json.loads(json.dumps(DEFAULT))
    if "enabled" in raw:
        plan["enabled"] = bool(raw.get("enabled"))
    mode = str(raw.get("mode") or plan["mode"]).strip().lower()
    plan["mode"] = mode if mode in MODES else "daily"
    plan["times"] = _clean_times(raw.get("times", plan["times"]))
    plan["weekdays"] = _clean_weekdays(raw.get("weekdays", plan["weekdays"]))
    plan["distance"] = _clamp(raw.get("distance"), 1, 5000, DEFAULT["distance"])
    plan["ra_name"] = str(raw.get("ra_name") or "")[:80]
    plan["fast"] = bool(raw.get("fast", DEFAULT["fast"]))
    plan["max_per_day"] = _clamp(raw.get("max_per_day"), 1, MAX_TIMES, DEFAULT["max_per_day"])
    plan["min_gap_minutes"] = _clamp(raw.get("min_gap_minutes"), 0, 1440, DEFAULT["min_gap_minutes"])
    plan["jitter_minutes"] = _clamp(raw.get("jitter_minutes"), 0, 30, DEFAULT["jitter_minutes"])
    # 浮动上下限：优先取 min/max；只给了 jitter_minutes 的老配置就按 ±N 展开
    jmin_raw = raw.get("jitter_min_minutes")
    jmax_raw = raw.get("jitter_max_minutes")
    if jmin_raw is None and jmax_raw is None:
        jmin, jmax = -plan["jitter_minutes"], plan["jitter_minutes"]
    else:
        jmin = _clamp(jmin_raw if jmin_raw is not None else -plan["jitter_minutes"], -60, 60, -8)
        jmax = _clamp(jmax_raw if jmax_raw is not None else plan["jitter_minutes"], -60, 60, 8)
        if jmin > jmax:
            jmin, jmax = jmax, jmin
    plan["jitter_min_minutes"] = int(jmin)
    plan["jitter_max_minutes"] = int(jmax)
    plan["catchup_count"] = _clamp(raw.get("catchup_count"), 1, 60, DEFAULT["catchup_count"])
    plan["target_count"] = _clamp(raw.get("target_count"), 0, 300, 0)
    plan["auto_relogin"] = bool(raw.get("auto_relogin", DEFAULT["auto_relogin"]))
    gap_min = _clamp(raw.get("multi_gap_min_seconds"), 10, 30, DEFAULT["multi_gap_min_seconds"])
    gap_max = _clamp(raw.get("multi_gap_max_seconds"), 10, 30, DEFAULT["multi_gap_max_seconds"])
    if gap_min > gap_max:
        gap_min, gap_max = gap_max, gap_min
    plan["multi_gap_min_seconds"] = gap_min
    plan["multi_gap_max_seconds"] = gap_max
    plan["session"] = _clean_session(raw.get("session"))
    plan["state"] = _clean_state(raw.get("state"))
    return plan


# ── 落盘 ──────────────────────────────────────────────────────────────────


def _load() -> dict[str, Any]:
    """读一次本机计划；文件坏了就当默认计划，并把坏文件留个 .bak。"""
    global _plan
    with _lock:
        if _plan is None:
            raw: Any = {}
            if PLAN_PATH.is_file():
                try:
                    raw = json.loads(PLAN_PATH.read_text(encoding="utf-8"))
                except Exception as e:  # noqa: BLE001 - 坏文件不该挡住启动
                    logger.warning("[plan] data/plan.json 读取失败(%s)，按默认计划启动", e)
                    try:
                        PLAN_PATH.replace(PLAN_PATH.with_suffix(".bak.json"))
                    except OSError:
                        pass
                    raw = {}
            _plan = _normalize(raw)
        return _plan


def _save() -> None:
    """原子写：先写 .tmp 再替换，避免断电留下半个 JSON。"""
    plan = _plan
    if plan is None:
        return
    PLAN_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PLAN_PATH.with_suffix(".tmp")
    payload = dict(plan)
    payload["state"] = dict(plan["state"])
    payload["state"]["force"] = False   # 手动触发是一次性的，不落盘
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(PLAN_PATH)


def _day(plan: dict[str, Any], day: str) -> dict[str, Any]:
    days = plan["state"]["days"]
    row = days.setdefault(day, {"count": 0, "last_at": "", "fired": []})
    # 只留最近 MAX_DAYS_KEPT 天，避免文件无限长
    if len(days) > MAX_DAYS_KEPT:
        for old in sorted(days)[: len(days) - MAX_DAYS_KEPT]:
            days.pop(old, None)
    return row


# ── 对外：配置 / 状态 / 会话 ──────────────────────────────────────────────

CONFIG_KEYS = (
    "enabled", "mode", "times", "weekdays", "distance", "ra_name", "fast",
    "max_per_day", "min_gap_minutes", "jitter_minutes",
    "jitter_min_minutes", "jitter_max_minutes",
    "catchup_count", "target_count", "auto_relogin",
    "multi_gap_min_seconds", "multi_gap_max_seconds",
)


def configure(payload: Any) -> dict[str, Any]:
    """界面保存计划：只覆盖传进来的字段，其余保持原样。返回最新状态。"""
    payload = payload if isinstance(payload, dict) else {}
    with _lock:
        plan = _load()
        before_enabled = plan["enabled"]
        merged = dict(plan)
        for key in CONFIG_KEYS:
            if key in payload:
                merged[key] = payload[key]
        new = _normalize(merged)
        # 从「关」变「开」：清冷却、重置补跑进度，让这次开启真的会跑
        if new["enabled"] and not before_enabled:
            new["state"]["hold_until"] = ""
            if new["mode"] == "catchup":
                new["state"]["catchup_done"] = 0
        # 手动改补跑次数，等于重新排一轮
        if "catchup_count" in payload and _to_int(payload.get("catchup_count"), 0) != plan["catchup_count"]:
            new["state"]["catchup_done"] = 0
        new["session"] = new["session"] or plan["session"]
        _plan_assign(new)
        logger.info(
            "[plan] 配置已保存 开启=%s 模式=%s 时刻=%s 距离=%dm 每日上限=%d 间隔=%d分 "
            "补跑=%d/%d 目标=%d 跑区=%s",
            new["enabled"], MODE_LABEL.get(new["mode"], new["mode"]), ",".join(new["times"]),
            new["distance"], new["max_per_day"], new["min_gap_minutes"],
            new["state"]["catchup_done"], new["catchup_count"], new["target_count"],
            new["ra_name"] or "（第一个跑区）",
        )
    return status()


def _plan_assign(new: dict[str, Any]) -> None:
    global _plan
    _plan = new
    _save()


def set_session(data: Any) -> dict[str, Any]:
    """登录成功后把当前会话写给计划用（只存本机 data/plan.json）。"""
    sess = _clean_session(data if isinstance(data, dict) else {})
    if not sess:
        return {"ok": False, "message": "会话缺少 token，计划未更新"}
    with _lock:
        plan = _load()
        old_user = (plan["session"] or {}).get("user", "")
        plan["session"] = sess
        if old_user and old_user != sess["user"]:
            # 换账号：补跑进度归零，免得拿新账号的额度去抵旧账号的计划
            plan["state"]["catchup_done"] = 0
            plan["state"]["hold_until"] = ""
        _save()
    logger.info("[plan] 会话已同步 user=%s 跑区=%d 个", sess["user"], len(sess["run_areas"]))
    return {"ok": True, "user": sess["user"], "run_areas": sess["run_areas"]}


def get_session() -> dict[str, Any] | None:
    with _lock:
        return dict(_load()["session"] or {}) or None


def clear_session() -> dict[str, Any]:
    """退出登录时调用：抹掉本机保存的登录态，并顺手把计划关掉。"""
    with _lock:
        plan = _load()
        had = bool((plan["session"] or {}).get("token"))
        plan["session"] = None
        plan["enabled"] = False
        plan["state"]["hold_until"] = ""
        _save()
    if had:
        logger.info("[plan] 登录态已清除，计划自动关闭")
    return {"ok": True, "message": "计划里的登录态已清除" if had else "本来就没有登录态"}


def reset_state() -> dict[str, Any]:
    """清空执行记录与计数（计划配置和登录态保留）。"""
    with _lock:
        plan = _load()
        plan["state"] = _clean_state({})
        _save()
    logger.info("[plan] 执行记录已清空")
    return status()


def status() -> dict[str, Any]:
    """界面轮询用：配置 + 今天跑了几个 + 下次什么时候 + 最近一次结果。"""
    with _lock:
        plan = _load()
        st = plan["state"]
        day = st["days"].get(_now().strftime("%Y-%m-%d"), {})
        sess = plan["session"] or {}
        hold = _parse_iso(st.get("hold_until", ""))
        holding = bool(hold and hold > _now())
        return {
            "enabled": plan["enabled"],
            "mode": plan["mode"],
            "mode_label": MODE_LABEL.get(plan["mode"], plan["mode"]),
            "times": list(plan["times"]),
            "weekdays": list(plan["weekdays"]),
            "distance": plan["distance"],
            "ra_name": plan["ra_name"],
            "fast": plan["fast"],
            "max_per_day": plan["max_per_day"],
            "min_gap_minutes": plan["min_gap_minutes"],
            "jitter_minutes": plan["jitter_minutes"],
            "jitter_min_minutes": plan["jitter_min_minutes"],
            "jitter_max_minutes": plan["jitter_max_minutes"],
            "catchup_count": plan["catchup_count"],
            "target_count": plan["target_count"],
            "auto_relogin": bool(plan.get("auto_relogin")),
            "multi_gap_min_seconds": plan["multi_gap_min_seconds"],
            "multi_gap_max_seconds": plan["multi_gap_max_seconds"],
            "selected_accounts": len(accounts.selected_ids()),
            "relogin_error": str(st.get("relogin_error") or ""),
            "last_relogin_at": str(st.get("last_relogin_at") or ""),
            "today_count": _to_int(day.get("count")),
            "today_fired": list(day.get("fired") or []),
            "today_last_at": str(day.get("last_at") or ""),
            "catchup_done": st["catchup_done"],
            "total_ok": st["total_ok"],
            "total_fail": st["total_fail"],
            "last": dict(st.get("last") or {}),
            "remain": st.get("remain"),
            "target": st.get("target"),
            "holding": holding,
            "hold_until": st.get("hold_until") if holding else "",
            "has_session": bool(sess.get("token")),
            "session_user": sess.get("user", ""),
            "session_saved_at": sess.get("saved_at", ""),
            "running": bool(_busy["running"]),
            "running_since": _busy["since"],
            "progress": _busy["progress"],
            "next_at": _next_run_label(plan, holding),
            "path": str(PLAN_PATH),
            "tick_seconds": int(TICK_SECONDS),
            "slot_grace_minutes": SLOT_GRACE_MIN,
        }


def _next_run_label(plan: dict[str, Any], holding: bool) -> str:
    if holding:
        return f"冷却至 {plan['state'].get('hold_until', '')[11:16]}"
    if not plan["enabled"]:
        return "计划未开启"
    now = _now()
    day = plan["state"]["days"].get(now.strftime("%Y-%m-%d"), {})
    if _to_int(day.get("count")) >= plan["max_per_day"]:
        for offset in range(1, 8):
            probe = now + dt.timedelta(days=offset)
            if probe.isoweekday() in plan["weekdays"]:
                return f"{probe.strftime('%m-%d')} {plan['times'][0]}（今天已满 {plan['max_per_day']} 次）"
        return "下周再看"
    gap_end = _parse_iso(day.get("last_at", ""))
    gap_until = (gap_end + dt.timedelta(minutes=plan["min_gap_minutes"])) if gap_end else None
    if plan["mode"] == "daily":
        for offset in range(0, 8):
            probe = now + dt.timedelta(days=offset)
            if probe.isoweekday() not in plan["weekdays"]:
                continue
            for hhmm in plan["times"]:
                cand = probe.replace(hour=int(hhmm[:2]), minute=int(hhmm[3:]), second=0, microsecond=0)
                actual = _slot_actual(plan, hhmm, probe)      # 含当天的随机浮动
                fired = day.get("fired") or [] if offset == 0 else []
                if actual <= now or hhmm in fired:
                    continue
                if gap_until and actual < gap_until:
                    continue
                if _to_int(plan.get("jitter_min_minutes")) or _to_int(plan.get("jitter_max_minutes")):
                    return f"{actual.strftime('%m-%d %H:%M')}（设定 {hhmm}）"
                return actual.strftime("%m-%d %H:%M")
        return "下周再看"
    if gap_until and gap_until > now:
        return gap_until.strftime("%m-%d %H:%M")
    return "随时（下一轮检查）"


def run_now(payload: Any = None) -> dict[str, Any]:
    """界面「立即跑一次」：只挂个标记，由后台线程真正执行，不阻塞界面。"""
    with _lock:
        plan = _load()
        if not (plan["session"] or {}).get("token"):
            return {"ok": False, "message": "本机没有登录态，请先在界面登录一次"}
        if not accounts.selected_ids():
            return {"ok": False, "message": "还没有勾选账号，请先在「设置 → 多账号管理」勾选"}
        if _busy["running"]:
            return {"ok": False, "message": f"正在跑：{_busy['progress'] or '提交中'}"}
        plan["state"]["force"] = True
        _save()
    logger.info("[plan] 收到手动触发，等后台线程接手")
    return {"ok": True, "message": "已排队，最多 20 秒内开始"}


# ── 后台线程 ──────────────────────────────────────────────────────────────


def attach(loop: asyncio.AbstractEventLoop) -> None:
    global _loop
    _loop = loop


def start() -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_ticker, name="moli-plan", daemon=True)
    _thread.start()
    logger.info("[plan] 定时线程已启动（每 %.0f 秒检查一次）", TICK_SECONDS)


def stop() -> None:
    _stop.set()


def _ticker() -> None:
    _stop.wait(3.0)   # 等桥接层的循环真正跑起来
    while not _stop.is_set():
        try:
            _tick()
        except Exception:  # noqa: BLE001 - 线程不能死
            logger.exception("[plan] 本轮检查异常")
        _stop.wait(TICK_SECONDS)


def _call(coro, timeout: float):
    loop = _loop
    if loop is None or loop.is_closed():
        raise AppError("本地服务循环不可用，请重启应用")
    return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout)


def _hold(plan: dict[str, Any], minutes: int, why: str) -> None:
    plan["state"]["hold_until"] = _iso(_now() + dt.timedelta(minutes=minutes))
    _save()
    logger.warning("[plan] 冷却 %d 分钟：%s", minutes, why)


def _hold_active(plan: dict[str, Any]) -> bool:
    until = _parse_iso(plan["state"].get("hold_until", ""))
    return bool(until and until > _now())


def _tick() -> None:
    """一轮检查。锁只用来读写计划本身：网络请求（取达标进度）放在锁外面，
    否则界面轮询 status() 会被一次上游请求卡住十几秒。"""
    with _lock:
        plan = _load()
        force = bool(plan["state"].get("force"))
        if force:
            plan["state"]["force"] = False
            _save()
        if _busy["running"]:
            return
        if not plan["enabled"] and not force:
            return
        if not force and _hold_active(plan):
            return
        sess = dict(plan["session"] or {})
        saved_creds = secure_store.load()
        account_creds = accounts.credentials(sess.get("user", ""), sess.get("school_code", ""))
        can_relogin = bool(plan.get("auto_relogin")) and (saved_creds is not None or account_creds is not None)
        if not sess.get("token") and not can_relogin:
            if not _hold_active(plan):
                plan["state"]["last"] = {"at": _iso(), "ok": False, "mode": "",
                                         "distance": 0,
                                         "msg": "等待登录：计划需要一份可用的登录态"}
                _hold(plan, NO_SESSION_HOLD_MIN, "计划已开启但没有登录态，先在界面登录一次")
            return
        if not accounts.selected_ids():
            last = plan["state"].get("last") or {}
            if last.get("msg") != "等待勾选：自动计划只跑多账号管理里勾选的账号":
                plan["state"]["last"] = {"at": _iso(), "ok": False, "mode": "",
                                         "distance": 0,
                                         "msg": "等待勾选：自动计划只跑多账号管理里勾选的账号"}
                _save()
            return
    decision = _decide(plan, force)
    if decision:
        _execute(plan, sess, decision)


def _slot_offset_s(plan: dict[str, Any], slot: str, day: str) -> int:
    """这一班实际开跑相对设定时刻偏移多少秒（负=早到，正=晚到）。

    真人不会 06:30:00 准点站上跑道：可能 06:27 就动了，也可能 06:41 才出门。
    浮动范围由用户自己定：``jitter_min_minutes`` ~ ``jitter_max_minutes``
    （负数=提前，正数=推迟；只给旧的 ``jitter_minutes`` 就按 ±N）。

    偏移按「日期 + 时刻 + 距离 + 跑区」做确定性随机——同一天同一班永远同一个偏移，
    刷新界面、重启进程都不会变；换一天就是新的偏移。

    区间取值规则（避免出现大量“只差几十秒”的假浮动）：
    - 区间不含 0（比如 3~12）→ 区间内均匀取；
    - 区间含 0 → 先按两侧宽度加权选早/晚，再在那一侧取 30%~100% 的幅度。
    """
    lo = _to_int(plan.get("jitter_min_minutes"), -_to_int(plan.get("jitter_minutes"), 0))
    hi = _to_int(plan.get("jitter_max_minutes"), _to_int(plan.get("jitter_minutes"), 0))
    if lo > hi:
        lo, hi = hi, lo
    if lo == 0 and hi == 0:
        return 0
    seed_src = f"{day}|{slot}|{plan.get('distance')}|{plan.get('ra_name')}|moli-jitter"
    rnd = random.Random(seed_src)

    if lo >= 0 or hi <= 0:
        # 单侧区间：直接均匀取
        minutes = rnd.uniform(lo, hi)
    else:
        early_span, late_span = -lo, hi          # 两侧各有多宽
        late = rnd.random() < late_span / (early_span + late_span)
        if late:
            mag = rnd.uniform(0.3, 1.0) * late_span
            minutes = mag
        else:
            mag = rnd.uniform(0.3, 1.0) * early_span
            minutes = -mag
    return int(round(minutes * 60))


def _slot_actual(plan: dict[str, Any], slot: str, now: dt.datetime) -> dt.datetime:
    """设定时刻 + 当天那次偏移 = 实际开跑时间。"""
    base = now.replace(hour=int(slot[:2]), minute=int(slot[3:]), second=0, microsecond=0)
    return base + dt.timedelta(seconds=_slot_offset_s(plan, slot, now.strftime("%Y-%m-%d")))


def _decide(plan: dict[str, Any], force: bool):
    """判断这一轮要不要跑；返回理由字符串或 None。"""
    now = _now()
    today = now.strftime("%Y-%m-%d")
    with _lock:
        day = _day(plan, today)
        if force:
            day["fired"] = list(day.get("fired") or [])
            return "手动触发"

        if _to_int(day.get("count")) >= plan["max_per_day"]:
            if plan["mode"] == "daily":
                # 今天额度用完了，把剩余时刻一并记账，免得明天凌晨补触发
                day["fired"] = list(plan["times"])
                _save()
            return None

        last_at = _parse_iso(day.get("last_at", ""))
        if last_at and plan["min_gap_minutes"] > 0:
            if now < last_at + dt.timedelta(minutes=plan["min_gap_minutes"]):
                return None

        if plan["mode"] == "daily":
            if now.isoweekday() not in plan["weekdays"]:
                return None
            hhmm = now.strftime("%H:%M")
            fired = list(day.get("fired") or [])
            due: list[str] = []
            for slot in plan["times"]:
                if slot in fired:
                    continue
                slot_at = now.replace(hour=int(slot[:2]), minute=int(slot[3:]),
                                      second=0, microsecond=0)
                actual = _slot_actual(plan, slot, now)
                if now < actual:
                    # 还没到"这一班真人会开跑"的随机时刻，继续等
                    continue
                if now - slot_at > dt.timedelta(minutes=SLOT_GRACE_MIN):
                    # 这一班早就过了（比如早上 6:30 的计划，晚上 22:00 才开客户端）：
                    # 只记账不补跑，不然一开客户端就连着跑好几次
                    fired.append(slot)
                    continue
                due.append(slot)
            if not due:
                day["fired"] = fired
                _save()
                return None
            fired.append(due[0])
            day["fired"] = fired
            _save()
            actual = _slot_actual(plan, due[0], now)
            drift = int((actual - now.replace(hour=int(due[0][:2]), minute=int(due[0][3:]),
                                              second=0, microsecond=0)).total_seconds() // 60)
            logger.info("[plan] 到点 %s（实际 %s，浮动 %+d 分钟），准备开跑",
                        due[0], actual.strftime("%H:%M"), drift)
            return f"定时 {due[0]}（{actual.strftime('%H:%M')} 开跑）"

    if plan["mode"] == "quota":
        try:
            got, target = _quota_progress(plan)          # 网络：锁外面做
        except AppError as e:
            with _lock:
                _hold(plan, RUN_ERROR_HOLD_MIN, f"取达标进度失败：{e.detail}")
            return None
        except Exception as e:  # noqa: BLE001 - 网络抖动
            with _lock:
                _hold(plan, RUN_ERROR_HOLD_MIN, f"取达标进度异常：{e}")
            return None
        with _lock:
            plan["state"]["remain"] = max(0, target - got)
            plan["state"]["target"] = target
            _save()
        if target <= 0:
            with _lock:
                _hold(plan, RUN_ERROR_HOLD_MIN, "平台没下发目标次数，且计划里也没填目标次数")
            return None
        if got >= target:
            logger.info("[plan] 已达标 %d/%d，计划保持开启但不再触发", got, target)
            return None
        return f"补目标：已完成 {got}/{target}"

    with _lock:
        if plan["mode"] == "catchup":
            done = _to_int(plan["state"].get("catchup_done"))
            if done >= plan["catchup_count"]:
                plan["enabled"] = False
                _save()
                logger.info("[plan] 补跑 %d 次已走完，计划自动关闭", done)
                return None
            return f"补跑第 {done + 1}/{plan['catchup_count']} 次"

    return None


def _quota_progress(plan: dict[str, Any]) -> tuple[int, int]:
    sess = plan["session"] or {}
    req = services.HaveYdInfoRequest(
        school_code=sess.get("school_code", ""),
        uuid=sess.get("uuid", ""),
        device_name=sess.get("device_name", ""),
        token=sess.get("token", ""),
    )
    raw = _call(services.api_sport_info(req), timeout=120.0)
    stat = (raw or {}).get("stat") or {}
    if not stat and isinstance(raw, dict):
        stat = raw.get("data") or {}
    got = _to_int(stat.get("qualifiedCount"))
    target = plan["target_count"] or _to_int(stat.get("raTargetNum"))
    return got, target


_TOKEN_DEAD_WORDS = ("登录", "token", "Token", "失效", "过期", "未授权", "401", "重新登陆")


def _token_alive(sess: dict[str, Any]) -> bool:
    """轻探一次登录态：能用就返回 True。

    - 探活失败但像是网络问题（超时、5xx）→ 当作还活着，免得为抖动白重登一次；
    - 明确是"token 失效/请重新登录"→ False，交给自动重登。
    """
    token = str(sess.get("token") or "")
    if not token:
        return False
    try:
        url = _call(services.resolve_school_url(sess.get("school_code", "")), timeout=30.0)
        info = _call(services.get_student_info(
            school_url=url, uuid=sess.get("uuid", ""),
            device_name=sess.get("device_name", ""), token=token,
        ), timeout=90.0)
        if not isinstance(info, dict) or not (info.get("realName") or info.get("studentId")):
            logger.info("[plan] 登录态探活未返回学生信息，按失效处理")
            return False
        return True
    except AppError as e:
        detail = str(getattr(e, "detail", "") or e)
        if any(word in detail for word in _TOKEN_DEAD_WORDS):
            logger.info("[plan] 登录态已失效：%s", detail)
            return False
        return True
    except Exception as e:  # noqa: BLE001 - 探活只是加分项，别把计划搞停
        logger.info("[plan] 登录态探活异常（按有效处理）：%s", e)
        return True


def _do_login(creds: dict[str, Any], sess: dict[str, Any]) -> dict[str, Any]:
    """用本机保存的凭据登录一次，拿一份新的会话（测试里直接替换这个函数）。"""
    return _call(services.api_login(services.LoginRequest(
        user=creds["user"],
        password=creds["password"],
        school_code=creds.get("school_code") or sess.get("school_code", ""),
        uuid=sess.get("uuid") or None,
        device_name=sess.get("device_name") or None,
    )), timeout=LOGIN_TIMEOUT_S)


def _ensure_session(plan: dict[str, Any], sess: dict[str, Any]) -> dict[str, Any]:
    """到点开跑前确保登录态可用：失效就用本机加密保存的凭据重登一次。"""
    sess = dict(sess or {})
    if _token_alive(sess):
        return sess
    if not plan.get("auto_relogin"):
        plan.setdefault("state", {})["relogin_error"] = "登录态失效，计划里没开「自动重登」"
        return sess
    creds = accounts.credentials(sess.get("user", ""), sess.get("school_code", ""))
    if creds is None:
        legacy = secure_store.load()
        if (legacy and legacy.get("user") == sess.get("user")
                and str(legacy.get("school_code", "")) == str(sess.get("school_code", ""))):
            creds = legacy
    if not creds:
        plan["state"]["relogin_error"] = (
            "登录态失效，本机没有可用的凭据：重新登录时勾上「记住密码」"
        )
        return sess
    try:
        fresh = _do_login(creds, sess)
    except Exception as e:  # noqa: BLE001 - 重登失败也要把原因写进计划状态
        plan["state"]["relogin_error"] = f"自动重登失败：{e}"
        logger.warning("[plan] 自动重登失败：%s", e)
        return sess
    token = str((fresh or {}).get("token") or "")
    if not token:
        plan["state"]["relogin_error"] = "自动重登没有拿到 token"
        return sess
    with _lock:
        cur = _load()
        session = dict(cur.get("session") or {})
        accounts.remember_session(fresh)
        for key in ("token", "uuid", "device_name", "run_areas", "user", "school_code"):
            if fresh.get(key):
                session[key] = fresh[key]
        session = _clean_session({**session, **fresh, "login_at": _iso()}) or session
        cur["session"] = session
        cur.setdefault("state", {})["relogin_error"] = ""
        cur["state"]["last_relogin_at"] = _iso()
        _save()
        sess = dict(session)
    logger.info("[plan] 登录态已自动刷新（DPAPI 凭据重登）")
    return sess


def _execute(plan: dict[str, Any], sess: dict[str, Any], reason: str) -> None:
    """真正跑一次：多账号同步启动 → （慢速）等各自任务 → 汇总记账。"""
    ids = accounts.selected_ids()
    ra_name = plan["ra_name"] or ""
    started = _now()
    _busy.update(running=True, since=_iso(started), reason=reason, progress="提交中…")
    logger.info("[plan] 开始执行：%s · %d 个账号 · %s · %dm · %s",
                reason, len(ids), ra_name or "（各账号默认跑区）", plan["distance"],
                "快速" if plan["fast"] else "慢速")

    results: list[tuple[str, bool, str]] = []
    try:
        sess = _ensure_session(plan, sess)
        if plan.get("state", {}).get("relogin_error") or not sess.get("token"):
            raise AppError(
                plan.get("state", {}).get("relogin_error")
                or "登录态失效，请先在界面重新登录一次"
            )
        if not ids:
            raise AppError("自动计划没有勾选账号")
        req = services.MultiRunRequest(
            ids=ids,
            target_distance=plan["distance"],
            ra_name=ra_name,
            fast=bool(plan["fast"]),
            gap_min_seconds=plan["multi_gap_min_seconds"],
            gap_max_seconds=plan["multi_gap_max_seconds"],
        )
        _busy["progress"] = f"同步启动 {len(ids)} 个账号…"
        result = _call(services.api_multi_run(req), timeout=SUBMIT_TIMEOUT_S)
        items = (result or {}).get("items") if isinstance(result, dict) else []
        if isinstance(result, dict) and result.get("gap_seconds") is not None:
            logger.info("[plan] 本次随机错峰 %.0f 秒（设置 %.0f~%.0f 秒）",
                        result["gap_seconds"], plan["multi_gap_min_seconds"],
                        plan["multi_gap_max_seconds"])
        if not isinstance(items, list) or not items:
            raise AppError("后台没有返回任何账号结果")
        for item in items:
            user = str(item.get("user") or item.get("id") or "账号")
            if not item.get("ok"):
                results.append((user, False, str(item.get("error") or "启动失败")))
                continue
            if plan["fast"]:
                payload = item.get("result")
                ok = not (isinstance(payload, dict) and payload.get("qualified") is False)
                results.append((user, ok, _describe(payload)))
            else:
                task_id = str(item.get("task_id") or "")
                if not task_id:
                    results.append((user, False, "没有返回任务号"))
                    continue
                _busy["progress"] = f"{user} 等待任务完成…"
                ok, msg = _wait_task(task_id)
                results.append((user, ok, msg))
    except AppError as e:
        results.append(("计划", False, e.detail))
    except Exception as e:  # noqa: BLE001 - requests 异常、超时都归一
        results.append(("计划", False, f"{type(e).__name__}: {e}"))
    finally:
        _busy.update(running=False, progress="")

    ok_count = sum(1 for _, ok, _ in results if ok)
    fail_count = len(results) - ok_count
    ok = ok_count > 0
    message = f"{ok_count}/{len(results)} 个账号成功" if results else "没有执行任何账号"
    if fail_count:
        details = "；".join(f"{user}：{msg}" for user, good, msg in results if not good)
        message += f"；失败 {fail_count} 个：{details[:300]}"

    with _lock:
        plan = _load()
        today = started.strftime("%Y-%m-%d")
        day = _day(plan, today)
        day["count"] = _to_int(day.get("count")) + 1
        day["last_at"] = _iso(_now())
        st = plan["state"]
        st["total_ok"] = _to_int(st.get("total_ok")) + ok_count
        st["total_fail"] = _to_int(st.get("total_fail")) + fail_count
        if ok and fail_count == 0 and plan["mode"] == "catchup":
            st["catchup_done"] = _to_int(st.get("catchup_done")) + 1
        st["last"] = {"at": _iso(), "ok": ok, "msg": message,
                      "mode": plan["mode"], "distance": plan["distance"]}
        if ok:
            st["hold_until"] = ""
        else:
            _hold(plan, RUN_ERROR_HOLD_MIN, message)
        if plan["mode"] == "catchup" and _to_int(st.get("catchup_done")) >= plan["catchup_count"]:
            plan["enabled"] = False
            logger.info("[plan] 补跑完成，计划自动关闭")
        _save()

    logger.info("[plan] 本次结束 ok=%s 账号成功=%d/%d 用时=%.1fs 结果=%s",
                ok, ok_count, len(results), (_now() - started).total_seconds(), message)


def _wait_task(task_id: str) -> tuple[bool, str]:
    deadline = _now().timestamp() + TASK_TIMEOUT_S
    last = ""
    while _now().timestamp() < deadline:
        row = _call(services.api_get_task(task_id), timeout=120.0) or {}
        state = str(row.get("status") or "")
        if state != last:
            logger.info("[plan] 任务 %s… 状态=%s", task_id[:8], state)
            _busy["progress"] = {"pending": "排队中", "running": "执行中"}.get(state, state)
            last = state
        if state == "done":
            return True, str(row.get("result") or "完成")
        if state == "failed":
            return False, str(row.get("result") or "失败")
        _stop.wait(TASK_POLL_S)
    return False, f"任务 {task_id[:8]}… 等待超时"


def _describe(payload: Any) -> str:
    if isinstance(payload, dict):
        if payload.get("qualified"):
            return str(payload.get("msg") or "合格")
        return f"不合格：{payload.get('reason') or payload.get('msg') or '平台未给出原因'}"
    return str(payload or "完成")


# ── 自测：python planner.py --demo ────────────────────────────────────────

if __name__ == "__main__":
    import sys

    for stream in (sys.stdout, sys.stderr):
        if stream.encoding and stream.encoding.lower().replace("-", "") != "utf8":
            stream.reconfigure(encoding="utf-8")

    demo = {
        "enabled": True, "mode": "daily", "times": "6:30, 18:00, 25:99",
        "distance": 9999, "max_per_day": 9, "weekdays": [1, 3, 3, 9],
        "catchup_count": 3,
    }
    print("会话:", set_session({
        "user": "20230001", "school_code": "106", "uuid": "u" * 8,
        "device_name": "vivo(V2366GA)", "token": "t" * 36,
        "run_areas": [{"raName": "蔚然运动场"}],
    }))
    configure(demo)
    s = status()
    print(json.dumps({k: s[k] for k in (
        "enabled", "mode", "times", "weekdays", "distance", "max_per_day",
        "catchup_count", "has_session", "session_user", "next_at", "today_count",
        "holding", "progress")}, ensure_ascii=False, indent=2))
    print("计划文件:", s["path"])
