# -*- coding: utf-8 -*-
"""JS ↔ Python 调用层；出错返回 {"__error": msg}。"""
from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import json
import re
import threading
import time
from pathlib import Path

import accounts
import api
import exporter
import face_check
import face_profiles
import services
import takeover
import upstream
from services import AppError

FACES_DIR = Path(__file__).resolve().parent / "data" / "faces"
LOG_DIR = Path(__file__).resolve().parent / "logs"

VERSION_BASELINE: str = upstream.VERSION
_VERSION_RE = re.compile(r"^\d+\.\d+(?:\.\d+)?$")

_SESSION_CODE: str = ""
_SESSION_STALE: str = ""

def _note_school_change(cache: dict | None) -> None:
    global _SESSION_STALE
    if not isinstance(cache, dict) or not _SESSION_CODE:
        return
    if _SESSION_CODE in (cache.get("moved") or []):
        _SESSION_STALE = f"学校 {_SESSION_CODE} 的接口地址已变更"
        services.logger.warning("[bridge] %s", _SESSION_STALE)

def _clear_school_stale(code: str) -> None:
    global _SESSION_CODE, _SESSION_STALE
    _SESSION_CODE = code or ""
    _SESSION_STALE = ""

_LOOP = asyncio.new_event_loop()
_READY = threading.Event()

def _loop_worker() -> None:
    async def _serve() -> None:
        # 先把 _READY 放行：启动阶段要联网刷学校列表（最长 30 秒），
        # 以前这里要等它跑完才 set，界面就会"白着卡几秒才开始渲染"。
        _READY.set()
        try:
            await api.startup()
        except Exception as e:      # noqa: BLE001 - 启动阶段出问题不该把整个事件循环带走
            services.logger.exception("[bridge] 启动失败：%s", e)
        try:
            await asyncio.Event().wait()
        finally:
            await api.shutdown()

    try:
        _LOOP.run_until_complete(_serve())
    except Exception:
        _READY.set()

threading.Thread(target=_loop_worker, daemon=True, name="moli-loop").start()

def _read_tail(path: Path, lines: int, max_bytes: int = 512 * 1024) -> list[str]:
    """按字节从文件尾往前读，日志涨到几十 MB 也不整文件载入。"""
    with path.open("rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        chunk = min(size, max_bytes)
        fh.seek(size - chunk)
        data = fh.read()
    rows = data.decode("utf-8", "replace").splitlines()
    if chunk < size and rows:
        rows = rows[1:]      # 首个可能是被切断的半行
    return rows[-lines:]

class Bridge:
    def __init__(self) -> None:
        _READY.wait(timeout=5)

    @staticmethod
    def _payload(payload) -> dict:
        if payload is None:
            return {}
        if isinstance(payload, str):
            try:
                return json.loads(payload or "{}")
            except Exception:
                return {}
        if isinstance(payload, dict):
            return dict(payload)
        return {}

    @staticmethod
    def _err(msg) -> dict:
        return {"__error": str(msg)}

    def _sync(self, fn, *args, **kwargs):
        """跑一个同步函数：出问题返回 {"__error": ...}，别让界面悬挂。"""
        try:
            return fn(*args, **kwargs)
        except Exception as e:      # noqa: BLE001
            services.logger.exception("[bridge] 调用失败：%s", e)
            return {"__error": str(e)}

    def _call(self, coro, timeout: float | None = 60):
        """等一个协程的结果。

        默认只等 60 秒：这个值以前是 1800，于是一个卡住的网络请求会把线程池里的一个
        线程占满半小时——池子一共只有 CPU 核数那么多线程，攒够几个之后连"打开日志"
        这种纯本地调用都要排队，界面上就是"点按钮没反应、过几秒才出来"。
        真正需要长时间等待的（同步跑完一次步）在调用处显式传大一点的 timeout。
        """
        if not _LOOP.is_running():
            return self._err("本地服务循环未运行，请重启应用")
        future = asyncio.run_coroutine_threadsafe(coro, _LOOP)
        try:
            return future.result(timeout)
        except AppError as e:
            return self._err(e.detail)
        except TimeoutError:
            return self._err(f"操作超时（{timeout:.0f} 秒）：上游没有响应，稍后再试")
        except concurrent.futures.TimeoutError:
            return self._err(f"操作超时（{timeout:.0f} 秒）：上游没有响应，稍后再试")
        except Exception as e:
            # 以前这里只把 str(e) 抛给界面，日志里一点痕迹都没有，
            # 出现 [WinError 87] 这种系统错误时根本没法追。现在留完整栈。
            services.logger.exception("[bridge] 调用失败：%s", e)
            detail = getattr(e, "message", None) or e or type(e).__name__
            name = type(e).__name__
            text = str(detail)
            return self._err(text if name in ("AppError", "ValueError") else f"{name}: {text}")

    def _call_strict(self, coro, timeout: float):
        """与 _call 的区别：出错就抛（校验类逻辑要能区分"调用失败"和"结果是否定"）。"""
        if not _LOOP.is_running():
            raise AppError("本地服务循环未运行，请重启应用")
        return asyncio.run_coroutine_threadsafe(coro, _LOOP).result(timeout)

    def status(self, payload=None):
        d = self._call(api.status())
        if isinstance(d, dict):
            d["cache"] = services.school_cache_status()
            d["stale"] = _SESSION_STALE
            d["version"] = upstream.VERSION
        return d

    def schools(self, payload=None):
        d = self._call(api.schools())
        if isinstance(d, dict):
            _note_school_change(d.get("cache"))
            d["stale"] = _SESSION_STALE
        return d

    def set_app_version(self, payload=None):
        p = self._payload(payload)
        v = str(p.get("version", "")).strip().lstrip("vV")
        if not v:
            old, upstream.VERSION = upstream.VERSION, VERSION_BASELINE
            services.logger.info("[version] 上报版本恢复内置基线 %s（原 %s）", VERSION_BASELINE, old)
            return {"version": VERSION_BASELINE, "warning": ""}
        if not _VERSION_RE.match(v):
            return self._err(f"版本号格式不对，应形如 3.6.7（收到 {v!r}）")
        old = upstream.VERSION
        upstream.VERSION = v
        services.logger.warning("[version] 上报版本 %s → %s（来源: 设置页手改）", old, v)
        warning = ""
        if v.split(".")[0] != VERSION_BASELINE.split(".")[0]:
            warning = (f"与内置基线 {VERSION_BASELINE} 不同大版本，协议可能一起变了；"
                       f"跑不通就点「恢复默认」")
        return {"version": v, "previous": old, "warning": warning}

    def device_models(self, payload=None):
        """内置机型列表：登录页的设备下拉用它，前端不另抄一份。"""
        return {"models": list(upstream.DEVICE_MODELS), "version": upstream.VERSION}

    def device_uuid(self, payload=None):
        """登录页「随机生成」设备 ID：与留空时后台自己算的是同一个算法。"""
        value = services.gen_device_id()
        return {"uuid": value, "length": len(value), "device_name": upstream.have_device_name()}

    # ── 跑步参数：配速 / 步频 / 步幅 + 拟真风格（掉速、浮动、圈间路径差异） ──
    def run_options_get(self, payload=None):
        p = self._payload(payload)
        return services.load_run_options(str(p.get("school_code") or ""))

    def run_options_save(self, payload=None):
        p = self._payload(payload)
        try:
            school_code = str(p.pop("school_code", "") or "")
            return services.save_run_options(p, school_code)
        except AppError as e:
            return self._err(e.detail)
        except Exception as e:  # noqa: BLE001 - 写盘失败之类
            return self._err(f"保存失败：{e}")

    def login(self, payload=None):
        p = self._payload(payload)
        try:
            req = api.LoginRequest(**p)
        except Exception as e:
            return self._err(f"登录参数错误: {e}")
        d = self._call(api.login(req), timeout=180)
        if isinstance(d, dict) and d.get("token"):
            accounts.remember_session(d, req.password if req.remember else None)
            _clear_school_stale(str(d.get("school_code") or req.school_code))
        return d

    def sport_info(self, payload=None):
        p = self._payload(payload)
        try:
            req = services.HaveYdInfoRequest(**p)
        except Exception as e:
            return self._err(f"参数错误: {e}")
        return self._call(services.api_sport_info(req), timeout=90)

    def have_yd_info(self, payload=None):
        p = self._payload(payload)
        try:
            req = services.HaveYdInfoRequest(**p)
        except Exception as e:
            return self._err(f"参数错误: {e}")
        return self._call(services.api_have_yd_info(req), timeout=90)

    def yun_run(self, payload=None):
        p = self._payload(payload)
        try:
            req = services.YunRunRequest(**p)
        except Exception as e:
            return self._err(f"参数错误: {e}")
        # 快速模式会在调用里同步跑完整场，必须给足时间
        return self._call(services.api_yun_run(req), timeout=1800)

    def multi_preflight(self, payload=None):
        """批量预检：逐账号检查 token、跑区、人脸和轨迹，不发跑步请求。"""
        p = self._payload(payload)
        try:
            req = services.MultiPreflightRequest(**p)
        except Exception as e:
            return self._err(f"参数错误: {e}")
        return self._call(services.api_multi_preflight(req), timeout=120)

    def multi_run(self, payload=None):
        """主页「开始跑步」：一次拉起多个已勾选账号，后台按几秒错开。"""
        p = self._payload(payload)
        try:
            req = services.MultiRunRequest(**p)
        except Exception as e:
            return self._err(f"参数错误: {e}")
        return self._call(services.api_multi_run(req), timeout=300)

    def record_list(self, payload=None):
        """列出我自己的运动记录（用于挑一条来校准）。"""
        body = payload if isinstance(payload, dict) else {}
        return self._call(services.api_record_list(services.RecordListRequest(**body)),
                          timeout=120)

    def record_import(self, payload=None):
        """导入某条真实记录：存成跑区轨迹 + 返回校准建议。"""
        body = payload if isinstance(payload, dict) else {}
        return self._call(services.api_record_import(services.RecordImportRequest(**body)),
                          timeout=120)

    def preflight(self, payload=None):
        """跑前自检：本机生成一次并按平台口径核对，不发包。"""
        body = payload if isinstance(payload, dict) else {}
        return self._call(services.api_preflight(services.PreflightRequest(**body)),
                          timeout=120)

    def route_health(self, *_args):
        # api_route_health 是同步函数（只扫本地轨迹文件），别丢进事件循环
        return self._sync(services.api_route_health)

    def task(self, payload=None):
        p = self._payload(payload)
        return self._call(services.api_get_task(str(p.get("task_id", ""))), timeout=20)

    def run_record_detail(self, payload=None):
        p = self._payload(payload)
        try:
            req = services.RunRecordDetailRequest(**p)
        except Exception as e:
            return self._err(f"参数错误: {e}")
        return self._call(services.api_run_record_detail(req), timeout=120)

    # ── 多账号：会话与可选密码均在 data/accounts.json 中 DPAPI 加密 ──
    def account_list(self, payload=None):
        return {"accounts": accounts.list_accounts()}

    def account_switch(self, payload=None):
        p = self._payload(payload)
        try:
            key = str(p.get("id") or p.get("user") or "")
            session = accounts.get_session(key)
            password = session.get("password") or accounts.get_password(key)
            if password:
                # 切换账号优先用本机保存的账号密码重新登录，拿新 token。
                # 旧 token 可能过期或被平台挤掉，不能作为切换依据。
                d = self._call(api.login(api.LoginRequest(
                    user=session["user"], password=password,
                    school_code=session["school_code"],
                    uuid=session["uuid"], device_name=session["device_name"],
                    remember=True,
                )), timeout=180)
            else:
                # 兼容没有保存密码的旧账号：只能尝试原 token 接管。
                d = self._call(api.login(api.LoginRequest(
                    user=session["user"], school_code=session["school_code"],
                    token=session["token"], uuid=session["uuid"],
                    device_name=session["device_name"],
                )), timeout=120)
            if isinstance(d, dict) and d.get("__error"):
                return d
            # 刷新后的 token/跑区立即回写账号库，避免下次换回旧会话
            accounts.remember_session(d, password)
            if password:
                secure = services.secure_store.save(d["user"], d["school_code"], password)
                d["credentials"] = secure
            _clear_school_stale(d["school_code"])
            # 同一账号的登录态和人脸绑定必须一起切换；前端据此同步界面方案。
            bound = accounts.get_session(key).get("face_profile") or ""
            available = {str(row.get("name") or "") for row in face_profiles.status().get("profiles", [])}
            if bound and bound not in available:
                accounts.set_face_profile(key, "")
                bound = ""
            if bound:
                face_profiles.select_profile(bound)
            d["face_profile"] = bound
            return d
        except (ValueError, OSError) as e:
            return self._err(str(e))
        except Exception as e:
            return self._err(f"切换账号失败：{e}")

    def account_delete(self, payload=None):
        """删掉本机账号记录。

        以前这里引用了不存在的 `current`（NameError）：账号已经从账号库删掉了，
        但凭据没清、界面还收到一条"删除失败"——看起来像没删，实际删了一半。
        现在改成用界面传来的 user/school_code 与当前会话比对。
        """
        p = self._payload(payload)
        try:
            key = str(p.get("id") or p.get("user") or "")
            old = accounts.get_session(key)
            result = accounts.remove(key)
            active_user = str(p.get("active_user") or "").strip()
            active_code = str(p.get("active_school_code") or _SESSION_CODE or "").strip()
            if (old.get("user") == active_user and old.get("school_code") == active_code) or (
                    not active_user and old.get("school_code") == active_code):
                services.secure_store.clear()
                result["logged_out"] = True
            return result
        except ValueError as e:
            return self._err(str(e))
        except Exception as e:  # noqa: BLE001 - 删号失败要把真实原因给界面
            return self._err(f"删除账号失败：{e}")

    def account_face_bind(self, payload=None):
        """账号绑定人脸方案；profile 为空表示解绑。"""
        p = self._payload(payload)
        key = str(p.get("id") or p.get("user") or "")
        profile = str(p.get("profile") or "").strip()
        try:
            if profile:
                names = {str(row.get("name") or "") for row in face_profiles.status().get("profiles", [])}
                if profile not in names:
                    raise ValueError("人脸方案不存在")
            accounts.set_face_profile(key, profile)
            return {"ok": True, "accounts": accounts.list_accounts()}
        except (ValueError, OSError) as e:
            return self._err(str(e))

    def account_run_config(self, payload=None):
        """账号级跑区 + 单次距离：空跑区/0 距离表示跟随批量设置。"""
        p = self._payload(payload)
        try:
            accounts.set_run_config(
                str(p.get("id") or ""),
                str(p.get("ra_name") or ""),
                int(p.get("distance_m") or 0),
            )
            return {"ok": True, "accounts": accounts.list_accounts()}
        except (OSError, ValueError) as e:
            return self._err(str(e))

    def account_sync_save(self, payload=None):
        """保存多账号同步跑的勾选集合。"""
        p = self._payload(payload)
        ids = p.get("ids")
        if not isinstance(ids, list):
            return self._err("ids 必须是数组")
        try:
            selected = accounts.set_selected([str(x) for x in ids if str(x)])
            return {"ok": True, "selected": selected, "accounts": accounts.list_accounts()}
        except (OSError, ValueError) as e:
            return self._err(str(e))

    # ── 界面报错回流：JS 异常写进 app.log，方便定位"点一下就空白"这类问题 ──
    def js_error(self, payload=None):
        p = self._payload(payload)
        message = str(p.get("message") or "").strip()[:500]
        if message:
            services.logger.warning("[ui] %s（%s）", message, str(p.get("href") or "-")[:60])
        return {"ok": True}

    # ── 全局人脸方案：切换账号不重置，方案名可自定义 ──
    def daily_run(self, payload=None):
        """今日是否已跑：拉服务器本学期记录按日期判定，断网才退回本机标记。"""
        p = self._payload(payload)
        try:
            req = services.DailyRunRequest(
                school_code=str(p.get("school_code") or ""),
                uuid=str(p.get("uuid") or ""),
                device_name=str(p.get("device_name") or ""),
                token=str(p.get("token") or ""),
                user=str(p.get("user") or ""),
                force=bool(p.get("force")),
            )
        except Exception as e:  # noqa: BLE001 - 参数问题直接退回本机标记，不要让首页报错
            return {**services.daily_run_status(
                str(p.get("school_code") or ""), str(p.get("user") or "")),
                "note": f"参数不完整，用本机标记：{e}"}
        if not req.token:
            return {**services.daily_run_status(req.school_code, req.user),
                    "note": "没有登录态，用本机标记"}
        return self._call(services.api_daily_run(req), timeout=60)

    def face_profiles_status(self, payload=None):
        data = face_profiles.status()
        # 方案已被删除时清理所有账号上的悬空绑定，避免误用全局当前方案。
        names = {str(row.get("name") or "") for row in data.get("profiles", [])}
        for row in accounts.list_accounts():
            bound = str(row.get("face_profile") or "").strip()
            if bound and bound not in names:
                accounts.set_face_profile(row["id"], "")
        return data

    def face_profile_add(self, payload=None):
        try:
            return face_profiles.add_profile(self._payload(payload).get("name"))
        except ValueError as e:
            return self._err(str(e))

    def face_profile_select(self, payload=None):
        try:
            return face_profiles.select_profile(self._payload(payload).get("name"))
        except ValueError as e:
            return self._err(str(e))

    def face_profile_rename(self, payload=None):
        p = self._payload(payload)
        try:
            data = face_profiles.rename_profile(p.get("old"), p.get("new"))
            accounts.rename_face_profile(str(p.get("old") or ""), str(p.get("new") or ""))
            return data
        except (ValueError, OSError) as e:
            return self._err(str(e))

    def face_profile_delete(self, payload=None):
        name = self._payload(payload).get("name")
        try:
            data = face_profiles.remove_profile(name)
            accounts.clear_face_profile(str(name or ""))
            return data
        except (ValueError, OSError) as e:
            return self._err(str(e))

    def face_profile_photo_remove(self, payload=None):
        p = self._payload(payload)
        try:
            return face_profiles.remove_photo(p.get("profile"), p.get("name"))
        except ValueError as e:
            return self._err(str(e))

    def credentials_status(self, payload=None):
        """本机保存的登录凭据状态（DPAPI 加密，只给自动重登用）。"""
        return self._call(services.api_credentials_status())

    def credentials_clear(self, payload=None):
        return self._call(services.api_credentials_clear())

    # ── 记录导出（exporter.py） ──
    def export_records(self, payload=None):
        p = self._payload(payload)
        try:
            req = services.HaveYdInfoRequest(**{
                k: str(p.get(k) or "") for k in ("school_code", "uuid", "device_name", "token")
            })
        except Exception as e:
            return self._err(f"参数错误: {e}")
        records = self._call(services.api_have_yd_info(req))
        if not isinstance(records, dict) or records.get("__error"):
            return records if isinstance(records, dict) else self._err("取运动记录失败")
        try:
            return exporter.export(
                records,
                kind=str(p.get("kind") or "csv"),
                school_code=req.school_code,
                user=str(p.get("user") or ""),
            )
        except AppError as e:
            return self._err(e.detail)
        except Exception as e:  # noqa: BLE001 - 磁盘写不了之类
            return self._err(f"导出失败: {e}")

    # ── 本机目录（界面「打开数据目录 / 导出目录 / 日志目录」用） ──
    def paths(self, payload=None):
        root = Path(__file__).resolve().parent
        data = root / "data"
        return {
            key: str(value) for key, value in {
                "root": root,
                "data": data,
                "logs": LOG_DIR,
                "exports": data / "exports",
                "tracks": data / "tracks",
                "faces": FACES_DIR,
                # 这一版没有定时计划，不再给出一个永远不存在的 plan.json 路径
            }.items()
        }

    def logs_tail(self, payload=None):
        p = self._payload(payload)
        try:
            want = max(20, min(int(p.get("lines") or 200), 2000))
        except (TypeError, ValueError):
            want = 200
        files = []
        if LOG_DIR.is_dir():
            for f in sorted(LOG_DIR.iterdir()):
                if f.is_file():
                    try:
                        st = f.stat()
                        files.append({
                            "name": f.name, "size": st.st_size,
                            "at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
                        })
                    except OSError:
                        continue
        app_log = LOG_DIR / "app.log"
        if not app_log.is_file():
            return {"dir": str(LOG_DIR), "file": "", "lines": [], "files": files,
                    "total": 0, "message": "还没有日志文件"}
        try:
            total = app_log.stat().st_size
            return {"dir": str(LOG_DIR), "file": str(app_log), "total": total,
                    "lines": _read_tail(app_log, want), "files": files, "message": ""}
        except OSError as e:
            return self._err(f"读日志失败: {e}")

    def validate(self, payload=None):
        p = self._payload(payload)
        try:
            req = api.ValidateRequest(**p)
        except Exception as e:
            return self._err(f"参数错误: {e}")
        return self._call(api.validate(req))

    def upload(self, payload=None):
        p = self._payload(payload)
        try:
            req = api.UploadRequest(**p)
        except Exception as e:
            return self._err(f"参数错误: {e}")
        return self._call(api.upload(req))

    def resume(self, payload=None):
        p = self._payload(payload)
        if not p.get("token"):
            try:
                stored = accounts.get_session(str(p.get("id") or p.get("user") or ""))
                p.update(stored)
            except ValueError:
                pass
        code = str(p.get("school_code", ""))
        d = self._call(api.resume(code, p.get("run_areas") or []))
        if isinstance(d, dict) and not d.get("__error"):
            _clear_school_stale(str(d.get("school_code") or code))
        return d

    def track_query(self, payload=None):
        p = self._payload(payload)
        return self._call(api.track_query(
            str(p.get("school_code", "")), str(p.get("ra_name", "")),
            str(p.get("file", "")),
        ))

    def track_select(self, payload=None):
        """保存轨迹勾选：勾了哪几条，跑步时就在哪几条里随机。"""
        p = self._payload(payload)
        return self._call(api.track_select(
            str(p.get("school_code", "")), str(p.get("ra_name", "")), p.get("files") or [],
        ))

    def track_status(self, payload=None):
        p = self._payload(payload)
        names = p.get("ra_names") or []
        if not isinstance(names, list):
            return self._err("ra_names 必须是数组")
        return self._call(api.track_status(str(p.get("school_code", "")), [str(n) for n in names]))

    # ── 同设备登录：从自己的安卓真机接管会话 ──
    def takeover_start(self, payload=None):
        p = self._payload(payload)
        code = str(p.get("school_code") or "").strip()
        if not code:
            # 以前这里读 `sess`（没定义过的名字）→ NameError。
            # 学校编码只对"校验 token 时去哪个学校接口"有用，拿不到就用当前会话记下的那所。
            code = _SESSION_CODE
        # 文件里/日志里的 token 都要先过一遍只读校验，才不会被"过时的会话"骗过去
        takeover.set_verifier(
            lambda token, uuid, name: self._verify_takeover_token(code, token, uuid, name)
        )
        # 默认**不清空**日志：清掉之后如果 App 已经是登录态，就再也不会打印 token 了，
        # 这是"主程序抓不到、devinfo 能抓到"最常见的原因。要清得用户自己勾。
        return takeover.start(bool(p.get("clear_log", False)))

    def _verify_takeover_token(self, school_code: str, token: str, uuid: str, device_name: str):
        """只读校验：/login/getStudentInfo 能拿到学生信息，说明这条 token 还活着。

        True=可用；False=上游明确不认（多半过期）；None=没校验成功（断网/学校地址取不到）。
        这里必须把"网络没通"和"上游拒绝"分开：混在一起会把好 token 当成过期丢掉。
        """
        if not school_code or not token or not uuid or not device_name:
            return None
        try:
            school_url = self._call_strict(services.resolve_school_url(school_code), 20)
        except Exception as e:  # noqa: BLE001 - 学校地址都拿不到，判不了
            services.logger.warning("[takeover] 校验前取学校地址失败：%s", e)
            return None
        try:
            url = upstream._endpoint(school_url, "/login/getStudentInfo")
            content = self._call_strict(
                upstream.creat_request_async(url, "", uuid, device_name, token), 25,
            )
        except Exception as e:  # noqa: BLE001 - 网络抖动不该把好 token 判死
            services.logger.warning("[takeover] token 校验异常：%s", e)
            return None
        if content is None or not isinstance(content, dict):
            return None                      # 网络层没拿到东西：判不了，别下结论
        if content.get("code") != 200:
            services.logger.info("[takeover] token 校验不通过（code=%s msg=%s）",
                                 content.get("code"), content.get("msg"))
            return False
        data = content.get("data") or {}
        ok = bool(isinstance(data, dict) and (data.get("realName") or data.get("userName")))
        services.logger.info("[takeover] token 校验 %s（%s）", "通过" if ok else "不通过", school_code)
        return ok

    def takeover_poll(self, payload=None):
        return takeover.poll()

    def takeover_cancel(self, payload=None):
        return takeover.cancel()

    def takeover_manual(self, payload=None):
        """日志里读不到 token 时，用界面里手填的 token 配着已读到的设备身份收尾。"""
        p = self._payload(payload)
        return takeover.manual_token(str(p.get("token") or ""))

    def takeover_install_adb(self, payload=None):
        return takeover.install_adb()

    # ── 人脸照片（data/faces/*.jpg 真实文件，轮询游标存 data/faces/.cursor） ──
    @staticmethod
    def _face_files() -> list[Path]:
        if not FACES_DIR.is_dir():
            return []
        return sorted(FACES_DIR.glob("*.jpg"), key=lambda x: x.name)

    def face_list(self, payload=None):
        p = self._payload(payload)
        profile = str(p.get("profile") or "")
        profiles = face_profiles.status()
        if not profile:
            profile = profiles["active"]
        row = next((r for r in profiles["profiles"] if r["name"] == profile), None)
        names = set(row["photos"] if row else [])
        photos = [{"name": p.name, "size": p.stat().st_size}
                  for p in self._face_files() if p.name in names]
        return {"photos": photos, "profiles": profiles["profiles"], "active": profiles["active"]}

    def face_add(self, payload=None):
        p = self._payload(payload)
        b64 = str(p.get("data_base64", "")).split(",")[-1].strip()
        if not b64:
            return self._err("照片数据为空")
        try:
            raw = base64.b64decode(b64)
        except Exception:
            return self._err("照片数据无法解析")
        check = face_check.validate(raw)
        if not check["ok"]:
            return self._err("；".join(check["errors"]))
        FACES_DIR.mkdir(parents=True, exist_ok=True)
        name = f"face_{int(time.time() * 1000)}.jpg"
        (FACES_DIR / name).write_bytes(raw)
        try:
            profile = str(p.get("profile") or face_profiles.status()["active"] or "方案一")
            if not face_profiles.status()["profiles"]:
                face_profiles.add_profile(profile)
            face_profiles.add_photo(profile, name)
        except (ValueError, OSError) as e:
            return self._err(f"照片已保存，但加入方案失败：{e}")
        return {"name": name, "warning": check["warning"]}

    def face_delete(self, payload=None):
        p = self._payload(payload)
        name = Path(str(p.get("name", ""))).name  # 防路径穿越
        f = FACES_DIR / name
        if not name or not f.is_file():
            return self._err("文件不存在")
        # 文件继续保留：只从当前方案移除，其他方案仍可引用它。
        try:
            profile = str(p.get("profile") or face_profiles.status()["active"])
            face_profiles.remove_photo(profile, name)
        except ValueError as e:
            return self._err(str(e))
        return {"ok": True, "profile": profile, "removed": name}

    def face_get(self, payload=None):
        p = self._payload(payload)
        name = Path(str(p.get("name", ""))).name
        f = FACES_DIR / name
        if not name or not f.is_file():
            return self._err("文件不存在")
        return {"name": name, "data_base64": base64.b64encode(f.read_bytes()).decode()}

    def face_next(self, payload=None):
        files = self._face_files()
        if not files:
            return self._err("没有人脸照片")
        cursor = FACES_DIR / ".cursor"
        try:
            idx = int(cursor.read_text())
        except Exception:
            idx = 0
        pick = files[idx % len(files)]
        try:
            cursor.write_text(str(idx + 1))
        except Exception:
            pass
        return {"name": pick.name, "data_base64": base64.b64encode(pick.read_bytes()).decode()}
