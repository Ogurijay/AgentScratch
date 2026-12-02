# -*- coding: utf-8 -*-
"""agent-scratch 每日巡检与草稿区管理工具。

做三件事：
1. 巡检：在配置的目录里找“临时命名”的文件和目录（tmp、tmp_xxx、.tmp、temp_xxx、scratch 等）。
2. 归集：action=collect 的目录里，超过静置期（grace_hours）没动过的残留，搬进统一草稿区的
   _inbox\\<日期>\\，并记下原路径，随时可以搬回去。
3. 到期清理：统一草稿区里超过保留期（retention_days）没动过的任务目录移进 Windows 回收站。
   retention_days 为 null 时不清理，只在清单里列出。

硬规则：
- 含视频文件的目录，永不搬动、永不清理，只在清单里标出来等人处理。
- 目录里有 .keep 文件的，永不清理。
- 含目录链接（junction/symlink）的目录，永不跟进、永不搬动、永不清理。
- 清理一律进回收站，不直接删除；单项超过 max_auto_recycle_gb 的不自动清。

用法：
    python scratch_sweep.py                      只出清单，不动任何东西
    python scratch_sweep.py --apply              归集 + 到期清理（计划任务用这个）
    python scratch_sweep.py init                 建好统一草稿区的目录和说明
    python scratch_sweep.py new <agent> <任务名>  新建并打印 <草稿区>\\<agent>\\<今天>-<任务名>
    python scratch_sweep.py status               打印当前草稿区配置与最新巡检摘要
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from scratch_common import (  # noqa: E402
    KNOWN_AGENTS,
    SKIP_COMPONENTS,
    SKILL_DIR,
    VIDEO_EXTS,
    in_allowed_zone,
    is_tmp_name,
    load_config,
    normalize_agent_name,
    resolve_config_path,
)

WALK_LIMIT = 50000

README_TEXT = """# AgentScratch：所有 AI Agent 的统一草稿区

本机所有 AI Agent（Claude、Codex、Antigravity、Gemini、Cursor、Grok 等）的临时文件只放这里，
不放盘符根目录、不放任何仓库或项目目录、不放桌面。

## 放哪

    {root}\\<agent 名>\\<YYYYMMDD>-<任务名>\\

例如 `{root}\\claude\\20261203-api-audit\\`、`{root}\\antigravity\\20261203-ui-check\\`。
agent 名使用对应工具的小写名（如 claude、codex、antigravity、gemini、cursor、grok），其余用 other。
一个任务一个目录，用完留在原地即可，不用自己删。

## 什么算临时文件

探查脚本、一次性脚本、接口返回样本、截图、抽帧、联系表、日志、中间 JSON、试跑输出、
临时装的依赖环境。

## 什么不算（不要放这里）

- 视频原片、成片、发布版：放对应的正式素材库。
- 项目自己的运行产物：放该项目的 `var/`、`.runtime/` 或 `runtime/`。
- 要长期保留的结论、文档、代码：放仓库里对应的正式目录。

## 两个坑

- 脚本里不要写 `/tmp/xxx`。在 Windows 上 Python、Node 会把它解析成当前盘符根目录
  （如 `E:\\tmp\\xxx`），不是系统临时目录。一律写本目录的绝对路径。
- 不要在盘符根目录、仓库或项目目录、桌面新建 `tmp_xxx`、`.tmp`、`temp_xxx`、`scratch` 这类目录。

## 自动管理

- 每天巡检一次：漏在别处的临时残留，静置超过 {grace} 小时后会被搬进 `_inbox\\<日期>\\`，
  原路径记在 `_reports\\collected.jsonl`，可以搬回去。
- 保留期：{retention}。到期的任务目录移进系统回收站，不直接删除。
- 含视频的目录永不自动搬动或清理；目录里放一个 `.keep` 文件可以让它永不被清理。
- 每次巡检的清单在 `_reports\\latest.md`。
- `_hold\\` 放清理时发现、等用户决定去留的东西，永不会被自动清理。

全局 Skill：`{skill_dir}`
本机配置：`{config_path}`
"""


def log(msg: str) -> None:
    try:
        print(msg)
    except Exception:
        pass


def expand(p: str) -> str:
    return os.path.normpath(os.path.expanduser(p))


def is_link(path: str) -> bool:
    """符号链接或目录链接（junction）。链接指向别处，统计、搬动、清理都不能顺着它走。"""
    try:
        attrs = os.lstat(path).st_file_attributes
    except (OSError, AttributeError):
        return os.path.islink(path)
    return bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def walk_stats(path: str) -> dict:
    """返回 {newest, size, files, has_video, has_keep, has_link, truncated}。目录太大时提前截断。

    遇到目录链接不往里走，只记 has_link：链接目标不属于这个目录。
    """
    st = {
        "newest": 0.0,
        "size": 0,
        "files": 0,
        "has_video": False,
        "has_keep": False,
        "has_link": False,
        "truncated": False,
    }
    try:
        if is_link(path):
            st["has_link"] = True
            st["newest"] = os.lstat(path).st_mtime
            return st
        if os.path.isfile(path):
            s = os.stat(path)
            st.update(
                newest=s.st_mtime,
                size=s.st_size,
                files=1,
                has_video=os.path.splitext(path)[1].lower() in VIDEO_EXTS,
            )
            return st
        st["newest"] = os.stat(path).st_mtime
    except OSError:
        return st

    count = 0
    for dirpath, dirnames, filenames in os.walk(path):
        linked = [d for d in dirnames if is_link(os.path.join(dirpath, d))]
        if linked:
            st["has_link"] = True
            dirnames[:] = [d for d in dirnames if d not in linked]
        for fn in filenames:
            count += 1
            if count > WALK_LIMIT:
                st["truncated"] = True
                return st
            if fn == ".keep":
                st["has_keep"] = True
            if os.path.splitext(fn)[1].lower() in VIDEO_EXTS:
                st["has_video"] = True
            try:
                s = os.stat(os.path.join(dirpath, fn))
            except OSError:
                continue
            st["files"] += 1
            st["size"] += s.st_size
            if s.st_mtime > st["newest"]:
                st["newest"] = s.st_mtime
    return st


def fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit in ("B", "KB") else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}GB"


def fmt_age(ts: float) -> str:
    if not ts:
        return "未知"
    hours = (time.time() - ts) / 3600
    return f"{hours:.0f} 小时前" if hours < 48 else f"{hours / 24:.0f} 天前"


def recycle(path: str) -> tuple[bool, str]:
    """移进 Windows 回收站（不直接删除）。里面有目录链接的一律拒绝，避免连带动到链接目标。"""
    if walk_stats(path)["has_link"]:
        return False, "含目录链接，未动"
    method = "DeleteDirectory" if os.path.isdir(path) else "DeleteFile"
    ps = (
        "Add-Type -AssemblyName Microsoft.VisualBasic; "
        f"[Microsoft.VisualBasic.FileIO.FileSystem]::{method}("
        "$env:SCRATCH_RECYCLE_TARGET,'OnlyErrorDialogs','SendToRecycleBin')"
    )
    env = dict(os.environ, SCRATCH_RECYCLE_TARGET=path)
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            env=env,
            capture_output=True,
            timeout=1800,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as e:  # noqa: BLE001
        return False, str(e)
    if r.returncode != 0 or os.path.exists(path):
        return False, (r.stderr.decode("utf-8", errors="replace").strip()[:300] or "仍然存在")
    return True, ""


def scan_root(root: dict, cfg: dict) -> list[dict]:
    """在一个巡检目录里找临时命名的条目。命中的条目整体算一个，不再往里走。"""
    base = expand(root["path"])
    max_depth = int(root.get("depth", 1))
    scratch = os.path.normcase(expand(cfg["scratch_root"]))
    zone = {z.lower() for z in cfg.get("runtime_zone_names") or []}
    found: list[dict] = []
    if not os.path.isdir(base):
        return found

    def visit(d: str, depth: int) -> None:
        try:
            entries = list(os.scandir(d))
        except OSError:
            return
        for e in entries:
            name = e.name
            low = name.lower()
            full = e.path
            if os.path.normcase(full) == scratch:
                continue
            try:
                is_dir = e.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_link(full):
                continue
            if is_tmp_name(name):
                if in_allowed_zone(full, cfg):
                    continue
                found.append(
                    {"path": full, "is_dir": is_dir, "root": base, "action": root.get("action", "report")}
                )
                continue
            if not is_dir or depth >= max_depth:
                continue
            if low in SKIP_COMPONENTS or low in zone or low in (
                ".agents",
                ".claude",
                ".codex",
                ".gemini",
                ".cursor",
                ".obsidian",
                "appdata",
            ):
                continue
            visit(full, depth + 1)

    visit(base, 1)
    return found


def check_root_guards(cfg: dict) -> list[dict]:
    """根目录正式结构以外的多余项（只报告，不动）。"""
    extras: list[dict] = []
    for g in cfg.get("root_guards") or []:
        base = expand(g["path"])
        allowed = {a.lower() for a in g.get("allowed") or []}
        try:
            names = os.listdir(base)
        except OSError:
            continue
        for n in names:
            if n.lower() in allowed or is_tmp_name(n):
                continue
            full = os.path.join(base, n)
            if g.get("dirs_only") and not os.path.isdir(full):
                continue
            extras.append({"path": full, "root": base})
    return extras


def git_tracked(path: str) -> bool:
    """被 Git 跟踪的文件或目录不是残留，巡检不碰。"""
    d = path if os.path.isdir(path) else os.path.dirname(path)
    top = d
    while top and not os.path.exists(os.path.join(top, ".git")):
        parent = os.path.dirname(top)
        if parent == top:
            return False
        top = parent
    try:
        r = subprocess.run(
            ["git", "-C", top, "ls-files", "-z", "--", os.path.relpath(path, top)],
            capture_output=True,
            timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:  # noqa: BLE001
        return True  # 查不了就当作被跟踪，不动
    return r.returncode != 0 or bool(r.stdout.strip(b"\0"))


def unique_dest(dest: str) -> str:
    if not os.path.exists(dest):
        return dest
    i = 2
    while os.path.exists(f"{dest}__{i}"):
        i += 1
    return f"{dest}__{i}"


def slug_for(path: str) -> str:
    s = re.sub(r"^([a-zA-Z]):[\\/]*", r"\1__", path)
    s = re.sub(r"[\\/]+", "__", s)
    return s[-150:]


def init_layout(cfg: dict, config_path: str | Path | None = None) -> str:
    root = expand(cfg["scratch_root"])
    for d in list(KNOWN_AGENTS) + ["_inbox", "_reports", "_hold"]:
        os.makedirs(os.path.join(root, d), exist_ok=True)
    retention = cfg.get("retention_days")
    cfg_path = str(Path(config_path) if config_path else resolve_config_path())
    text = README_TEXT.format(
        root=root,
        grace=cfg.get("grace_hours", 24),
        retention=f"{retention} 天" if retention else "尚未设定（目前不自动清理，只在清单里列出）",
        skill_dir=str(SKILL_DIR),
        config_path=cfg_path,
    )
    Path(root, "README.md").write_bytes(text.encode("utf-8"))
    return root


def scratch_units(cfg: dict) -> list[str]:
    """统一草稿区里按“任务目录”为单位列出可清理对象。跳过 _reports/_hold 等系统目录。"""
    root = expand(cfg["scratch_root"])
    units: list[str] = []
    try:
        tops = sorted(os.listdir(root))
    except OSError:
        return units
    for top in tops:
        tp = os.path.join(root, top)
        if not os.path.isdir(tp):
            continue
        if top == "_inbox":
            for day in sorted(os.listdir(tp)):
                dp = os.path.join(tp, day)
                if os.path.isdir(dp):
                    units.extend(os.path.join(dp, x) for x in sorted(os.listdir(dp)))
                else:
                    units.append(dp)
            continue
        # 其余下划线开头的系统目录（_reports、_hold、_config、_tooling 等）一律跳过
        if top.startswith("_"):
            continue
        units.extend(os.path.join(tp, x) for x in sorted(os.listdir(tp)))
    return units


def run_sweep(cfg: dict, apply: bool, config_path: str | Path | None = None) -> dict:
    root = init_layout(cfg, config_path=config_path)
    now = time.time()
    grace = float(cfg.get("grace_hours", 24)) * 3600
    retention = cfg.get("retention_days")
    max_bytes = float(cfg.get("max_auto_recycle_gb", 5)) * 1024**3
    today = datetime.now().strftime("%Y%m%d")
    result = {
        "ran_at": datetime.now().isoformat(timespec="seconds"),
        "apply": apply,
        "scratch_root": root,
        "retention_days": retention,
        "collected": [],
        "pending": [],
        "report_only": [],
        "has_video": [],
        "held": [],
        "extras": [],
        "expired": [],
        "expire_candidates": [],
        "errors": [],
        "usage": [],
    }

    # 1) 巡检 + 归集
    seen: set[str] = set()
    held = {os.path.normcase(expand(p)) for p in cfg.get("hold_paths") or []}
    for r in cfg.get("sweep_roots") or []:
        for f in scan_root(r, cfg):
            key = os.path.normcase(f["path"])
            if key in seen:
                continue
            seen.add(key)
            if git_tracked(f["path"]):
                continue
            st = walk_stats(f["path"])
            item = {"path": f["path"], "size": st["size"], "files": st["files"], "newest": st["newest"]}
            if st["has_video"]:
                result["has_video"].append(item)
            elif key in held:
                result["held"].append(item)
            elif f["action"] != "collect":
                result["report_only"].append(item)
            elif st["has_link"]:
                item["why"] = "含目录链接，不自动搬动，需人工处理"
                result["pending"].append(item)
            elif now - st["newest"] < grace or st["truncated"]:
                item["why"] = "目录过大未统计完" if st["truncated"] else "近期还在用"
                result["pending"].append(item)
            elif not apply:
                item["why"] = "下次正式巡检时归集"
                result["pending"].append(item)
            else:
                dest = unique_dest(os.path.join(root, "_inbox", today, slug_for(f["path"])))
                try:
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    shutil.move(f["path"], dest)
                    # 保留期从归集这一刻算起：搬动不改文件时间，不刷新的话旧残留会一进来就被判到期
                    os.utime(dest, None)
                    item["moved_to"] = dest
                    result["collected"].append(item)
                    with open(
                        os.path.join(root, "_reports", "collected.jsonl"),
                        "a",
                        encoding="utf-8",
                        newline="\n",
                    ) as fh:
                        fh.write(
                            json.dumps(
                                {"at": result["ran_at"], "from": f["path"], "to": dest},
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
                except Exception as e:  # noqa: BLE001
                    item["error"] = str(e)[:200]
                    result["errors"].append(item)

    # 2) 根目录多余项
    result["extras"] = check_root_guards(cfg)

    # 3) 统一草稿区：占用 + 到期
    for unit in scratch_units(cfg):
        st = walk_stats(unit)
        item = {"path": unit, "size": st["size"], "files": st["files"], "newest": st["newest"]}
        result["usage"].append(item)
        if st["has_video"]:
            result["has_video"].append(item)
        if not retention:
            continue
        if now - st["newest"] < float(retention) * 86400:
            continue
        if st["has_video"] or st["has_keep"] or st["has_link"] or st["truncated"] or st["size"] > max_bytes:
            item["why"] = (
                "含视频"
                if st["has_video"]
                else "有 .keep"
                if st["has_keep"]
                else "含目录链接"
                if st["has_link"]
                else "体积过大，需人工处理"
            )
            result["expire_candidates"].append(item)
            continue
        if not apply:
            item["why"] = "已到期，下次正式巡检时进回收站"
            result["expire_candidates"].append(item)
            continue
        ok, err = recycle(unit)
        if ok:
            result["expired"].append(item)
        else:
            item["error"] = err
            result["errors"].append(item)

    write_report(result)
    return result


def write_report(res: dict) -> None:
    root = res["scratch_root"]
    rep_dir = os.path.join(root, "_reports")
    os.makedirs(rep_dir, exist_ok=True)

    def rows(items: list[dict], extra: str = "") -> list[str]:
        out = []
        for it in sorted(items, key=lambda x: -x.get("size", 0)):
            tail = it.get(extra, "") if extra else ""
            out.append(
                f"- `{it['path']}`｜{fmt_size(it.get('size', 0))}｜{it.get('files', 0)} 个文件｜"
                f"最后改动 {fmt_age(it.get('newest', 0))}" + (f"｜{tail}" if tail else "")
            )
        return out or ["- 无"]

    total = sum(u["size"] for u in res["usage"])
    lines = [
        "# AgentScratch 巡检清单",
        "",
        f"- 巡检时间：{res['ran_at']}（{'正式巡检，已执行归集和清理' if res['apply'] else '只出清单，未动任何东西'}）",
        f"- 统一草稿区：`{root}`，当前占用 {fmt_size(total)}，共 {len(res['usage'])} 个任务目录",
        f"- 保留期：{str(res['retention_days']) + ' 天' if res['retention_days'] else '尚未设定，不自动清理'}",
        "",
        "## 含视频、需要你处理（不会自动搬动或清理）",
        *rows(res["has_video"]),
        "",
        "## 本次已归集到 _inbox",
        *rows(res["collected"], "moved_to"),
        "",
        "## 发现但暂未归集",
        *rows(res["pending"], "why"),
        "",
        "## 存量、等你决定（不会自动动）",
        *rows(res.get("held", [])),
        "",
        "## 其他位置发现的临时残留（只报告，不自动动）",
        *rows(res["report_only"]),
        "",
        "## 根目录正式结构以外的多余项（只报告）",
        *([f"- `{e['path']}`" for e in res["extras"]] or ["- 无"]),
        "",
        "## 本次到期、已移进回收站",
        *rows(res["expired"]),
        "",
        "## 到期但未清理",
        *rows(res["expire_candidates"], "why"),
        "",
        "## 出错",
        *rows(res["errors"], "error"),
        "",
    ]
    Path(rep_dir, "latest.md").write_bytes("\n".join(lines).encode("utf-8"))
    stamp = datetime.now().strftime("%Y%m%d")
    Path(rep_dir, f"sweep-{stamp}.json").write_bytes(
        json.dumps(res, ensure_ascii=False, indent=1).encode("utf-8")
    )
    # 只留最近 30 份明细
    old = sorted(p for p in os.listdir(rep_dir) if re.match(r"^sweep-\d{8}\.json$", p))[:-30]
    for p in old:
        try:
            os.remove(os.path.join(rep_dir, p))
        except OSError:
            pass


def show_status(cfg: dict, config_path: str | Path | None = None) -> None:
    root = expand(cfg["scratch_root"])
    latest = Path(root, "_reports", "latest.md")
    log(f"Skill 目录：{SKILL_DIR}")
    log(f"配置文件：{config_path or resolve_config_path()}")
    log(f"草稿区：{root}（保留期 {cfg.get('retention_days')} 天，归集静置期 {cfg.get('grace_hours')} 小时）")
    if latest.exists():
        head = latest.read_text(encoding="utf-8", errors="replace").splitlines()[:6]
        log("最近巡检：")
        for line in head:
            if line.strip():
                log("  " + line)
    else:
        log("最近巡检：尚未生成，请运行 python scratch_sweep.py")


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="agent-scratch 巡检与草稿区管理工具")
    ap.add_argument("command", nargs="?", default="sweep", choices=["sweep", "init", "new", "status"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("--apply", action="store_true", help="执行归集和到期清理；不加只出清单")
    ap.add_argument("--config", default=None, help="指定配置文件路径")
    ns = ap.parse_args()
    cfg = load_config(ns.config)

    if ns.command == "init":
        log(init_layout(cfg, config_path=ns.config))
        return
    if ns.command == "status":
        show_status(cfg, config_path=ns.config)
        return
    if ns.command == "new":
        if len(ns.args) != 2:
            ap.error("用法：new <agent 名> <任务名>")
        agent = normalize_agent_name(ns.args[0])
        task = re.sub(r"[^\w\-.\u4e00-\u9fff]+", "-", ns.args[1]).strip("-") or "task"
        d = os.path.join(init_layout(cfg, config_path=ns.config), agent, f"{datetime.now():%Y%m%d}-{task}")
        os.makedirs(d, exist_ok=True)
        log(d)
        return

    res = run_sweep(cfg, ns.apply, config_path=ns.config)
    log(f"清单：{os.path.join(res['scratch_root'], '_reports', 'latest.md')}")
    log(
        f"归集 {len(res['collected'])}｜暂未归集 {len(res['pending'])}｜含视频 {len(res['has_video'])}｜"
        f"存量待定 {len(res['held'])}｜只报告 {len(res['report_only'])}｜根目录多余 {len(res['extras'])}｜"
        f"到期清理 {len(res['expired'])}｜出错 {len(res['errors'])}"
    )


if __name__ == "__main__":
    main()
