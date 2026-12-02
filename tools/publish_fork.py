# -*- coding: utf-8 -*-
"""publish_fork.py —— 把当前仓库发布到 GitHub fork（只推 fork，不碰上游）

为什么用 API 而不是 git push：
本机 hosts 把 github.com 指到了 127.0.0.1（走本地代理），`git push` 连不上，
但 ``https://api.github.com`` 的 GET/POST 是通的，所以这里走 Git Data API：
blob → tree → commit → 更新 ref，然后建 Release 并上传 zip 资产。

用法：
    python tools/publish_fork.py --token ghp_xxx            # 真做
    python tools/publish_fork.py --token ghp_xxx --dry-run  # 只打印计划

令牌：GitHub → Settings → Developer settings → Personal access tokens，
      勾 repo（经典令牌）或 Contents + Administration: Read and write（细粒度）。

参数：
    --repo   默认 zsnmsl/moli-cloud-sports-new
    --branch 默认 main（自动探测仓库默认分支）
    --tag    默认 v1.4
    --asset  默认 dist/moli-v1.4.zip
    --notes-file Release 说明文件（Markdown），留空用内置说明
    --message 提交信息（不填自动生成）
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent          # moli-cloud-sports-main
DEFAULT_REPO = "zsnmsl/moli-cloud-sports-new"
API = "https://api.github.com"

# 要提交进仓库的文件（相对仓库根）；目录用 rglob 展开
INCLUDE_FILES = [
    "accounts.py", "face_profiles.py",
    "api.py", "bridge.py", "cli.py", "devinfo.py", "exporter.py", "face_check.py",
    "moli.py", "planner.py", "sdk.py", "secure_store.py", "services.py", "silent.py",
    "takeover.py", "track_gen.py", "upstream.py", "requirements.txt",
    "README.md", "LICENSE", "一键运行.bat", ".gitignore",
]
INCLUDE_DIRS = ["static", "tools", ".github", "image"]
# 不提交的东西（保险起见再挡一层）
SKIP_DIRS = {".git", "__pycache__", "data", "logs", ".venv", "dist", ".tmp", "python-3.11.9"}


def log(msg: str) -> None:
    print(msg, flush=True)


def use_system_proxy() -> str:
    """没设 HTTPS_PROXY 时，读 Windows 的 Internet 设置（Clash 之类）并套上。

    本机 hosts 把 github.com 指到 127.0.0.1，直连必然失败；系统代理里配了
    127.0.0.1:7897 这种本地端口，套上就能出去。返回实际使用的代理（空=没套）。
    """
    if os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy"):
        return os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    try:
        import winreg  # 仅 Windows
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Internet Settings")
        enable, _ = winreg.QueryValueEx(key, "ProxyEnable")
        server, _ = winreg.QueryValueEx(key, "ProxyServer")
        winreg.CloseKey(key)
        if enable and server:
            url = server if "://" in server else f"http://{server}"
            os.environ["HTTPS_PROXY"] = url
            os.environ["HTTP_PROXY"] = url
            return url
    except Exception:  # noqa: BLE001 - 非 Windows / 没权限都当没有代理
        pass
    return ""


def gh(method: str, path: str, token: str, payload: dict | bytes | None = None,
       content_type: str = "application/json", raw: bool = False, attempts: int = 4):
    url = path if path.startswith("http") else API + path
    data = None
    if payload is not None:
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    last_err: Exception | None = None
    for i in range(1, attempts + 1):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("User-Agent", "moli-publish")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if data is not None:
            req.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                body = resp.read()
                return (resp.status, body) if raw else (resp.status, json.loads(body or b"{}"))
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:400]
            if e.code in (500, 502, 503, 504) and i < attempts:
                last_err = e
                log(f"  [重试 {i}/{attempts}] HTTP {e.code} {method} {url}")
                time.sleep(2 * i)
                continue
            raise SystemExit(f"[HTTP {e.code}] {method} {url}\n{detail}") from e
        except Exception as e:      # noqa: BLE001 - SSL EOF / 连接被掐，重试
            last_err = e
            if i < attempts:
                log(f"  [重试 {i}/{attempts}] {type(e).__name__}: {e}")
                time.sleep(2 * i)
                continue
            raise SystemExit(f"[连接失败] {method} {url}\n{type(e).__name__}: {e}") from last_err


def collect_files() -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    for name in INCLUDE_FILES:
        p = ROOT / name
        if p.is_file():
            out.append((name, p))
    for d in INCLUDE_DIRS:
        base = ROOT / d
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if p.is_file() and not any(part in SKIP_DIRS for part in p.parts):
                out.append((p.relative_to(ROOT).as_posix(), p))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--token", default=os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"))
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--branch", default="")
    ap.add_argument("--tag", default="v1.4")
    ap.add_argument("--name", default="茉莉 · 云运动 v1.4")
    ap.add_argument("--asset", default=str(ROOT.parent / "dist" / "moli-v1.4.zip"))
    ap.add_argument("--notes-file", default="", help="Release 说明 Markdown 文件；留空用内置说明")
    ap.add_argument("--message", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--via", choices=["api", "git", "auto"], default="auto",
                    help="api=用 GitHub API 提交；git=用 git push；auto=先试 git，失败再走 api")
    ap.add_argument("--skip-commit", action="store_true", help="只建 Release 与上传资产")
    ap.add_argument("--skip-release", action="store_true", help="只提交代码，不建 Release")
    ap.add_argument("--replace-asset", action="store_true",
                    help="同名资产已存在时先删掉再传（用于重打包同一版本）")
    args = ap.parse_args()

    files = collect_files()
    asset = Path(args.asset)
    log(f"仓库：{args.repo}")
    log(f"要提交 {len(files)} 个文件：")
    for name, p in files:
        log(f"  {name:<28} {p.stat().st_size:>8} B")
    if asset.is_file():
        digest = hashlib.sha256(asset.read_bytes()).hexdigest()
        log(f"资产：{asset.name} · {asset.stat().st_size / 1024 / 1024:.2f} MB · sha256 {digest}")
    else:
        log(f"[警告] 找不到发行包 {asset}，将只提交代码、不传资产")

    if args.dry_run:
        log("\n--dry-run：以上是计划，未发起任何请求。")
        return 0
    if not args.token:
        log("\n缺少令牌：--token 或环境变量 GITHUB_TOKEN。")
        return 2

    proxy = use_system_proxy()
    log(f"代理：{proxy or '（直连）'}")

    # ① 仓库信息 + 默认分支 + 当前 HEAD
    status, repo = gh("GET", f"/repos/{args.repo}", args.token)
    branch = args.branch or repo.get("default_branch") or "main"
    log(f"\n默认分支 {branch} · 私有={repo.get('private')}")

    commit_sha = ""

    def via_git() -> bool:
        url = f"https://x-access-token:{args.token}@github.com/{args.repo}.git"
        cmd = ["git", "-C", str(ROOT), "push", "--force", url, f"HEAD:{branch}"]
        log("尝试 git push …")
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        ok = p.returncode == 0
        log((p.stdout or "").strip()[:400] or (p.stderr or "").strip()[:400])
        return ok

    if not args.skip_commit:
        if args.via in ("git", "auto"):
            if via_git():
                log("git push 成功")
                status, ref = gh("GET", f"/repos/{args.repo}/git/ref/heads/{branch}", args.token)
                commit_sha = ref["object"]["sha"]
            elif args.via == "git":
                raise SystemExit("git push 失败（本机 hosts 可能把 github.com 指向了 127.0.0.1）")
            else:
                log("git push 不可用，改用 GitHub API 提交")

    if not args.skip_commit and not commit_sha:
        status, ref = gh("GET", f"/repos/{args.repo}/git/ref/heads/{branch}", args.token)
        base_sha = ref["object"]["sha"]
        log(f"当前 HEAD {base_sha[:12]}")

    if args.skip_commit and not commit_sha:
        # 只发 Release：拿当前 HEAD 当作"本次提交"写进说明
        status, ref = gh("GET", f"/repos/{args.repo}/git/ref/heads/{branch}", args.token)
        commit_sha = ref["object"]["sha"]
        log(f"只发 Release · 当前 HEAD {commit_sha[:12]}")

    if not args.skip_commit and not commit_sha:
        # ② 每个文件建 blob
        tree_items = []
        for name, p in files:
            content = p.read_bytes()
            status, blob = gh("POST", f"/repos/{args.repo}/git/blobs", args.token, {
                "content": base64.b64encode(content).decode("ascii"),
                "encoding": "base64",
            })
            tree_items.append({"path": name, "mode": "100644", "type": "blob", "sha": blob["sha"]})
            log(f"  blob {name} → {blob['sha'][:10]}")

        # ③ tree：以当前 HEAD 的 tree 为基线，覆盖同名文件，并删掉本地已不存在的旧文件
        status, base_commit = gh("GET", f"/repos/{args.repo}/git/commits/{base_sha}", args.token)
        base_tree_sha = base_commit["tree"]["sha"]
        status, base_tree = gh(
            "GET", f"/repos/{args.repo}/git/trees/{base_tree_sha}?recursive=1", args.token)
        ours = {name for name, _ in files}
        removed = []
        for item in base_tree.get("tree", []):
            path = item.get("path", "")
            if item.get("type") != "blob" or path in ours:
                continue
            if path.endswith(".py") or path.startswith("static/") or path in (
                    "README.md", "LICENSE", "一键运行.bat", ".gitignore"):
                tree_items.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
                removed.append(path)
        if removed:
            log(f"  将删除旧文件 {len(removed)} 个：{', '.join(removed[:6])}"
                + (" …" if len(removed) > 6 else ""))
        status, tree = gh("POST", f"/repos/{args.repo}/git/trees", args.token, {
            "base_tree": base_tree_sha,
            "tree": tree_items,
        })
        log(f"tree {tree['sha'][:12]}")

        # ④ commit
        message = args.message or f"release: {args.tag}"
        status, commit = gh("POST", f"/repos/{args.repo}/git/commits", args.token, {
            "message": message, "tree": tree["sha"], "parents": [base_sha],
        })
        log(f"commit {commit['sha'][:12]} · {message}")

        # ⑤ 更新分支
        gh("PATCH", f"/repos/{args.repo}/git/refs/heads/{branch}", args.token,
           {"sha": commit["sha"]})
        commit_sha = commit["sha"]
        log(f"已更新 {branch} → {commit_sha[:12]}")
    else:
        log(f"代码已在 {commit_sha[:12]}（git push 完成），跳过 API 提交")

    # ⑥ Release
    if args.skip_release:
        log(f"\n已跳过 Release（--skip-release）。本次提交 {commit_sha[:12]}")
        return 0
    notes = (
        f"## {args.name}\n\n"
        f"标签 `{args.tag}` · 提交 `{commit_sha[:12]}`\n\n"
        "发行包里包含完整源码与 `一键运行.bat`；解压后双击 bat 即可，"
        "首次运行会自动准备运行环境。\n\n"
        "许可证与免责声明见仓库根目录 `LICENSE` 与 README。\n"
    )
    if args.notes_file:
        notes_path = Path(args.notes_file)
        if not notes_path.is_file():
            raise SystemExit(f"找不到 Release 说明文件：{notes_path}")
        notes = notes_path.read_text(encoding="utf-8")
        log(f"使用 Release 说明：{notes_path}（{len(notes)} 字符）")
    try:
        status, rel = gh("POST", f"/repos/{args.repo}/releases", args.token, {
            "tag_name": args.tag, "name": args.name, "body": notes, "draft": False,
            "prerelease": False,
        })
    except SystemExit as e:
        if "422" in str(e):
            status, rel = gh("GET", f"/repos/{args.repo}/releases/tags/{args.tag}", args.token)
            log(f"Release {args.tag} 已存在，更新说明并上传资产")
            gh("PATCH", f"/repos/{args.repo}/releases/{rel['id']}", args.token,
               {"name": args.name, "body": notes})
        else:
            raise
    log(f"Release：{rel.get('html_url') or rel.get('url')}")

    if asset.is_file() and not args.skip_release:
        if args.replace_asset:
            try:
                status, old = gh("GET", f"/repos/{args.repo}/releases/{rel['id']}/assets",
                                 args.token)
                for a in old if isinstance(old, list) else []:
                    if a.get("name") == asset.name:
                        gh("DELETE", f"/repos/{args.repo}/releases/assets/{a['id']}", args.token)
                        log(f"已删除旧资产 {asset.name}")
            except SystemExit as e:
                log(f"[警告] 清理旧资产失败：{e}")
        upload = (f"https://uploads.github.com/repos/{args.repo}/releases/"
                  f"{rel['id']}/assets?name={asset.name}")
        status, out = gh("POST", upload, args.token, asset.read_bytes(),
                         content_type="application/zip")
        log(f"资产已上传：{out.get('name')} · {out.get('size', 0) / 1024 / 1024:.2f} MB")
        log(f"下载地址：{out.get('browser_download_url')}")

    log("\n完成。仅推送到 fork，未创建任何 PR。")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if stream.encoding and stream.encoding.lower().replace("-", "") != "utf8":
            stream.reconfigure(encoding="utf-8")
    sys.exit(main())
