# -*- coding: utf-8 -*-
"""release.py — 提交项目 + 发布 GitHub Release 的省事脚本（默认只预览，不乱提交）

为什么不用 git push：
本机 hosts 把 github.com 指到了 127.0.0.1，直接 git push 连不上；这个脚本沿用
publish_fork.py 的 GitHub API 流程（blob → tree → commit → ref → Release + zip）。

特点：
- **默认 dry-run**：非交互模式下不加 --publish 只打印计划；交互模式最后会再问一次，
  输入 PUBLISH 才真的发布；
- **文件白名单**：只提交项目文件，自动排除 data / logs / dist / __pycache__ / 虚拟环境；
- **.publishignore**：可再按 gitignore 风格排除（如 *.log、static/draft/）；
- **版本号自动顺延**：读 README 最近一个 `### ... vX.Y`，建议下一个版本；
- **描述可自定义**：Release 标题、提交信息、说明正文都能改；说明可用模板、
  从 README 对应版本小节提取，或直接打开记事本编辑；
- **发行包自动构建**：zip 里是 `moli/` + 同级 `一键运行.bat`，和提交用同一份文件清单，
  不会把 dist、日志、缓存带进去；
- **发布前二次确认**：需要输入 PUBLISH 才真的提交（--yes 可跳过，供自动化用）。

常用命令：
    python tools/release.py --list                 # 只看看会提交哪些文件
    python tools/release.py                        # 生成计划 + dry-run，不联网写
    python tools/release.py --build-only           # 只构建 zip，不提交
    python tools/release.py --publish              # 交互式确认后真的提交并发版
    python tools/release.py --publish --yes \
        --tag v1.5 --name "茉莉 · 云运动 v1.5" \
        --summary "修了几个小问题" --notes-file notes.md   # 全自动

Token：
    优先读环境变量 GITHUB_TOKEN / GH_TOKEN；也可以 --token 传，或发布时隐藏输入。
    脚本不会把 token 写进任何文件。
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import publish_fork as pf  # noqa: E402  （同目录的底层发布器）

DIST = ROOT / "dist"
VERSION_RE = re.compile(r"^###\s+.*?v(\d+(?:\.\d+){1,2})\s*$", re.M)
TEXT_EXTS = {".py", ".md", ".txt", ".bat", ".ps1", ".json", ".yml", ".yaml", ".toml", ".ini", ".cfg"}


def log(msg: str = "") -> None:
    print(msg, flush=True)


def is_tty() -> bool:
    return sys.stdin.isatty()


def resolve_path(raw: str | Path) -> Path:
    # 用户显式传的相对路径按当前工作目录理解；默认路径本身就是绝对路径。
    return Path(raw).expanduser()


def ask(prompt: str, default: str = "", enabled: bool = True) -> str:
    if not enabled or not is_tty():
        return default
    suffix = f" [{default}]" if default else ""
    try:
        value = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        return default
    return value or default


def ask_yes(prompt: str, default: bool = True, enabled: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    answer = ask(f"{prompt} ({hint})", "y" if default else "n", enabled).lower()
    return answer in ("y", "yes", "是", "好", "1", "true")


def find_bat() -> Path:
    bats = sorted(p for p in ROOT.glob("*.bat") if p.is_file())
    if len(bats) == 1:
        return bats[0]
    if not bats:
        # 发行包里 bat 在 moli/ 的上一级；从解压目录里跑脚本时也能找到
        parent_bats = sorted(p for p in ROOT.parent.glob("*.bat") if p.is_file())
        if len(parent_bats) == 1:
            return parent_bats[0]
        if len(parent_bats) > 1:
            names = "、".join(p.name for p in parent_bats)
            raise SystemExit(f"上一级目录有多个 .bat：{names}；请用 --asset 手动指定")
        raise SystemExit("找不到 .bat 启动脚本（发行包需要它）")
    names = "、".join(p.name for p in bats)
    raise SystemExit(f"根目录有多个 .bat：{names}；请只保留发布用的那个")


def read_versions() -> tuple[int, ...]:
    readme = ROOT / "README.md"
    if not readme.is_file():
        return (1, 0)
    text = readme.read_text(encoding="utf-8", errors="replace")
    values = [tuple(int(x) for x in m.group(1).split(".")) for m in VERSION_RE.finditer(text)]
    return max(values) if values else (1, 0)


def next_version(version: tuple[int, ...]) -> tuple[int, ...]:
    if len(version) >= 3:
        return version[0], version[1], version[2] + 1
    return version[0], version[1] + 1


def version_text(version: tuple[int, ...]) -> str:
    return "v" + ".".join(str(x) for x in version)


def normalize_tag(tag: str) -> str:
    tag = tag.strip() or "v0.0"
    tag = ("v" + tag[1:]) if tag.lower().startswith("v") else ("v" + tag)
    if not re.fullmatch(r"v[0-9A-Za-z][0-9A-Za-z._-]*", tag):
        raise SystemExit(f"版本标签格式不合法：{tag}（只允许字母、数字、点、下划线、短横线）")
    return tag


def readme_section(tag: str) -> str:
    """从 README 的更新记录里抠出当前版本的小节，作为 Release 说明。"""
    readme = ROOT / "README.md"
    if not readme.is_file():
        return ""
    text = readme.read_text(encoding="utf-8", errors="replace")
    version = tag.lstrip("vV")
    match = re.search(rf"^###\s+.*?v{re.escape(version)}\s*$", text, re.M)
    if not match:
        return ""
    rest = text[match.end():]
    nxt = re.search(r"^#{2,3}\s+", rest, re.M)
    return (rest[: nxt.start()] if nxt else rest).strip()


def default_notes(tag: str, name: str, summary: str, zip_name: str) -> str:
    intro = summary.strip() or "本次更新内容如下。"
    return "\n".join([
        f"## {name}",
        "",
        intro,
        "",
        "### 安装",
        "",
        f"1. 下载 `{zip_name}`，解压到任意文件夹（会得到 `moli/` 和同级的 `一键运行.bat`）。",
        "2. 双击 `一键运行.bat`，首次运行会自动准备运行环境，之后直接启动。",
        "3. 首次启动若被 Windows SmartScreen 拦截，点「仍要运行」即可。",
        "",
        "### 说明",
        "",
        "- 账号、轨迹、人脸照片等数据只保存在本机 `data/` 目录。",
        "- 高德地图 Key（如使用）只存本机，不会上传。",
        "",
        "完整更新记录见 [README](https://github.com/zsnmsl/moli-cloud-sports-new/blob/main/README.md#更新记录)。",
        "",
    ])


def file_manifest(files: list[tuple[str, Path]]) -> list[tuple[str, int, int]]:
    return [(rel, path.stat().st_size, path.stat().st_mtime_ns) for rel, path in files]


def build_asset(files: list[tuple[str, Path]], asset: Path
                ) -> tuple[int, int, str, list[tuple[str, int, int]]]:
    bat = find_bat()
    manifest = file_manifest(files)
    asset.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(asset, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.write(bat, bat.name)
        for rel, path in files:
            if path == bat:
                continue
            zf.write(path, "moli/" + rel)
    data = asset.read_bytes()
    count = len(files) + (0 if any(path == bat for _, path in files) else 1)
    return count, len(data), hashlib.sha256(data).hexdigest(), manifest


def show_files(files: list[tuple[str, Path]]) -> None:
    total = sum(path.stat().st_size for _, path in files)
    log(f"将提交 {len(files)} 个文件，共 {total / 1024:.1f} KB：")
    for rel, path in files:
        log(f"  {rel:<34} {path.stat().st_size:>9} B")

    patterns = pf.publishignore_patterns()
    included = {rel for rel, _ in files}
    suspicious = [
        p.name for p in ROOT.iterdir()
        if p.is_file() and p.name not in included and p.suffix.lower() in TEXT_EXTS
        and not pf.is_ignored(p.name, patterns)
    ]
    if suspicious:
        log("")
        log("提示：以下顶层文件不在提交清单里，不会被提交：")
        for name in suspicious:
            log("  - " + name)
        log("  确实需要的话，用 --include 文件名 加进来。")

    if patterns:
        log("")
        log(f".publishignore：{len(patterns)} 条排除规则已生效")


def main() -> int:
    ap = argparse.ArgumentParser(
        description="提交项目并发布 GitHub Release（默认只预览；交互模式输入 PUBLISH 才真正发布）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "例子：\n"
            "  python tools/release.py --list\n"
            "  python tools/release.py --tag v1.5 --summary \"修了几个小问题\"\n"
            "  python tools/release.py --publish --tag v1.5 --notes-file notes.md\n"
        ),
    )
    ap.add_argument("--tag", default="", help="版本标签，如 v1.5；留空自动建议下一个")
    ap.add_argument("--name", default="", help="Release 标题；默认「茉莉 · 云运动 vX.Y」")
    ap.add_argument("--message", default="", help="提交信息；默认 release: vX.Y[ · 摘要]")
    ap.add_argument("--summary", default="", help="一句话更新摘要，用于默认提交信息和说明模板")
    ap.add_argument("--notes", default="", help="Release 说明正文（Markdown）")
    ap.add_argument("--notes-file", default="", help="Release 说明文件（Markdown）")
    ap.add_argument("--from-readme", action="store_true", help="从 README 对应版本小节生成说明")
    ap.add_argument("--asset", default="", help="发行包路径；默认 dist/moli-vX.Y.zip")
    ap.add_argument("--build", dest="build", action="store_true", default=None,
                    help="构建发行包（默认发布时构建，预览时不构建）")
    ap.add_argument("--no-build", dest="build", action="store_false",
                    help="不构建发行包")
    ap.add_argument("--build-only", action="store_true", help="只构建发行包，不提交、不发布")
    ap.add_argument("--repo", default=pf.DEFAULT_REPO, help="GitHub 仓库，默认 fork 仓库")
    ap.add_argument("--branch", default="", help="分支；默认自动探测（main）")
    ap.add_argument("--token", default=os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"),
                    help="GitHub Token；建议用环境变量 GITHUB_TOKEN")
    ap.add_argument("--include", default="", help="额外提交的文件/目录，逗号分隔，相对仓库根")
    ap.add_argument("--via", choices=["api", "git", "auto"], default="api",
                    help="api=GitHub API（默认，适合本机网络）；git=git push")
    ap.add_argument("--publish", action="store_true",
                    help="真的提交并发布；非交互自动化时还要配合 --yes")
    ap.add_argument("--yes", action="store_true", help="非交互确认，使用默认值/给定值")
    ap.add_argument("--list", action="store_true", help="只列出会提交的文件，然后退出")
    ap.add_argument("--replace-asset", action="store_true", help="已存在同名资产时先删除再传")
    ap.add_argument("--skip-commit", action="store_true", help="只发 Release，不提交代码")
    ap.add_argument("--skip-release", action="store_true", help="只提交代码，不发 Release")
    ap.add_argument("--dry-run", action="store_true", help="兼容参数，等同不加 --publish")
    args = ap.parse_args()

    interactive = is_tty() and not args.yes and not args.list and not args.build_only
    latest = read_versions()
    suggested_tag = version_text(next_version(latest))

    tag = normalize_tag(args.tag or ask("版本号", suggested_tag, interactive))
    name = args.name or ask("Release 标题", f"茉莉 · 云运动 {tag}", interactive)
    summary = args.summary or ask("一句话更新摘要（可留空）", "", interactive)
    default_message = f"release: {tag}" + (f" · {summary.strip()}" if summary.strip() else "")
    message = args.message or ask("提交信息", default_message, interactive)

    extra = [x.strip() for x in args.include.split(",") if x.strip()]
    files = pf.collect_files(extra)
    bat = find_bat()
    included = {rel for rel, _ in files}
    if bat.name not in included:
        log(f"[警告] 启动脚本 {bat.name} 不在提交清单里；发行包仍会带上它，但仓库不会更新它。")

    asset = resolve_path(args.asset) if args.asset else DIST / f"moli-{tag}.zip"

    log("")
    show_files(files)
    log("")
    log(f"仓库：{args.repo} · 分支：{args.branch or '自动探测'}")
    log(f"版本：{tag} · 标题：{name}")
    log(f"提交信息：{message}")

    if args.list:
        log("")
        log("--list：只预览，不提交、不构建。")
        return 0

    if args.build_only:
        built = build_asset(files, asset)
        log("")
        log(f"发行包：{asset}")
        log(f"  {built[0]} 项 · {built[1] / 1024 / 1024:.2f} MB · sha256 {built[2]}")
        log("")
        log("--build-only：只构建发行包，不提交、不发布。")
        return 0

    # ---- Release 说明：优先级 notes-file > notes > from-readme > 模板 ----
    notes_path: Path
    notes_text = ""
    if args.notes_file:
        notes_path = resolve_path(args.notes_file)
        if not notes_path.is_file():
            raise SystemExit(f"找不到 Release 说明文件：{notes_path}")
        notes_text = notes_path.read_text(encoding="utf-8")
    elif args.notes:
        notes_text = args.notes
        notes_path = DIST / f"release-notes-{tag}.md"
        notes_path.parent.mkdir(parents=True, exist_ok=True)
        notes_path.write_text(notes_text, encoding="utf-8")
    elif args.from_readme:
        body = readme_section(tag)
        if body:
            notes_text = f"## {name}\n\n{body}\n"
        else:
            log(f"[警告] README 里没有 {tag} 的小节，改用默认模板")
            notes_text = default_notes(tag, name, summary, asset.name)
        notes_path = DIST / f"release-notes-{tag}.md"
        notes_path.parent.mkdir(parents=True, exist_ok=True)
        notes_path.write_text(notes_text, encoding="utf-8")
    else:
        notes_text = default_notes(tag, name, summary, asset.name)
        notes_path = DIST / f"release-notes-{tag}.md"
        notes_path.parent.mkdir(parents=True, exist_ok=True)
        notes_path.write_text(notes_text, encoding="utf-8")

    if interactive and not args.notes_file and not args.notes:
        action = ask(f"Release 说明已生成：{notes_path}\n直接回车使用，输入 e 用记事本编辑", "", True)
        if action.lower() == "e":
            try:
                subprocess.run(["notepad", str(notes_path)], check=False)
            except Exception as exc:  # noqa: BLE001 - 没有记事本就继续用文件内容
                log(f"[警告] 打开记事本失败：{exc}")
            notes_text = notes_path.read_text(encoding="utf-8")

    log("")
    log(f"说明文件：{notes_path}")

    # ---- 构建发行包 ----
    build = args.build
    if build is None:
        if args.publish:
            build = True
        elif interactive:
            build = ask_yes("顺便构建发行包？", True, True)
        else:
            build = False

    built = None
    built_manifest = None
    if build:
        built = build_asset(files, asset)
        built_manifest = built[3]
        log("")
        log(f"发行包：{asset}")
        log(f"  {built[0]} 项 · {built[1] / 1024 / 1024:.2f} MB · sha256 {built[2]}")
    elif asset.is_file():
        log("")
        log(f"使用现有发行包：{asset}（不会校验内容，请确认它是用当前文件打的）")
    else:
        log("")
        log(f"[警告] 未构建发行包，且 {asset} 不存在；发布时只会提交代码、不传资产。")

    # ---- 二次确认 ----
    publish = args.publish and not args.dry_run
    if not args.yes and not args.dry_run and is_tty():
        # 交互模式（即使没加 --publish）也给一次发布机会；必须输入 PUBLISH
        answer = input("现在真的提交并发布吗？输入 PUBLISH 继续，其他任意键只做 dry-run：").strip()
        publish = answer == "PUBLISH"
        if not publish:
            log("已取消，改为 dry-run。")
    elif publish and not args.yes:
        log("")
        log("[中止] 非交互环境要发布请加 --yes；不加 --publish 则只 dry-run。")
        return 2

    token = args.token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if publish and not token and is_tty() and not args.yes:
        token = getpass.getpass("GitHub Token（输入不回显）：").strip()
    if publish and not token:
        log("")
        log("[中止] 缺少 GitHub Token：设置环境变量 GITHUB_TOKEN，或用 --token 传入。")
        return 2

    # ---- 发布前再对一次文件快照，防止说明编辑 / 构建之后文件被改 ----
    current = file_manifest(files)
    after = file_manifest(pf.collect_files(extra))
    if built_manifest is not None and current != built_manifest:
        log("")
        log("[中止] 发行包构建完成后源文件又变了，zip 和提交内容会不一致；请重新运行。")
        return 3
    if current != after:
        log("")
        log("[中止] 准备期间源文件发生变化，请重新运行脚本。")
        return 3

    proxy = pf.use_system_proxy()
    env = os.environ.copy()
    if token:
        env["GITHUB_TOKEN"] = token

    cmd = [
        sys.executable, str(HERE / "publish_fork.py"),
        "--repo", args.repo,
        "--tag", tag,
        "--name", name,
        "--message", message,
        "--asset", str(asset),
        "--notes-file", str(notes_path),
        "--via", args.via,
    ]
    if args.branch:
        cmd += ["--branch", args.branch]
    if args.include:
        cmd += ["--include", args.include]
    if args.replace_asset:
        cmd += ["--replace-asset"]
    if args.skip_commit:
        cmd += ["--skip-commit"]
    if args.skip_release:
        cmd += ["--skip-release"]
    if not publish:
        cmd += ["--dry-run"]

    log("")
    log(f"代理：{proxy or '（直连）'}")
    log("开始发布…" if publish else "Dry-Run（不会向 GitHub 写入任何内容）")
    return subprocess.call(cmd, env=env)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if stream.encoding and stream.encoding.lower().replace("-", "") != "utf8":
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("\n已取消。")
        sys.exit(130)
