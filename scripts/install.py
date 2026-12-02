# -*- coding: utf-8 -*-
"""agent-scratch 跨 Agent 一键安装、同步与卸载工具（Windows）。

功能：
1. 生成或导入本机外置配置（~/.config/agent-scratch/config.json），Skill 本体保持零机器硬编码；
2. 把 Skill 本体用目录链接（Junction）挂载到本机已安装的各 Agent 全局 skills 目录；
3. 在各 Agent 的常驻全局规则文件中幂等写入/更新 3 行精简规则锚点（解决 Skill 懒加载漏触发问题），
   不覆盖用户原有任何规则；
4. 自动为支持 Hook 的 Agent（Claude Code、Cursor，以及可选的 Gemini CLI）挂载通用 scratch_guard.py；
5. 若检测到 Chrome DevTools MCP 配置，自动补加草稿区 --workspace 白名单；
6. 初始化草稿区目录结构，并注册每日 08:30 的 Windows 计划任务 AgentScratch-sweep-daily。

用法：
    python scripts/install.py                                # 交互式安装（首次必问自动/手动选择草稿区路径）
    python scripts/install.py --probe                        # 只探测本机磁盘、推荐路径与已装 Agent（JSON）
    python scripts/install.py --auto                         # 用户确认使用自动推荐路径后执行
    python scripts/install.py --scratch-root D:\\AgentScratch # 用户手动指定草稿区路径后执行
    python scripts/install.py --from-config <旧json路径>      # 从旧配置导入规则
    python scripts/install.py --sync-agents                  # 仅重新同步各 Agent 链接/锚点/Hook
    python scripts/install.py --enable-gemini-hook           # 同时为 Gemini CLI 写入 BeforeTool Hook
    python scripts/install.py --uninstall                    # 卸载定时任务、Hook、锚点与链接（不删草稿区数据）
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from scratch_common import (  # noqa: E402
    DEFAULT_CONFIG,
    SKILL_DIR,
    USER_CONFIG_DIR,
    USER_CONFIG_PATH,
    is_tmp_name,
    load_config,
)
from scratch_sweep import init_layout  # noqa: E402

SKILL_NAME = "agent-scratch"
TASK_NAME = "AgentScratch-sweep-daily"
MARKER_BEGIN = "<!-- agent-scratch:begin -->"
MARKER_END = "<!-- agent-scratch:end -->"
MARKER_RE = re.compile(
    r"\r?\n?" + re.escape(MARKER_BEGIN) + r".*?" + re.escape(MARKER_END) + r"\r?\n?",
    re.S,
)

PS_INSTALL_TASK = r"""
$a = New-ScheduledTaskAction -Execute $env:SW_PY -Argument ('"' + $env:SW_SCRIPT + '" --apply') -WorkingDirectory $env:SW_DIR
$t = New-ScheduledTaskTrigger -Daily -At 08:30
$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName $env:SW_TASK -Action $a -Trigger $t -Settings $s -Description $env:SW_DESC -Force | Out-Null
(Get-ScheduledTask -TaskName $env:SW_TASK).State
"""

PS_REMOVE_TASK = r"""
if (Get-ScheduledTask -TaskName $env:SW_TASK -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $env:SW_TASK -Confirm:$false
    "Removed"
} else {
    "NotFound"
}
"""


def log(msg: str) -> None:
    print(msg, flush=True)


def python_exe() -> str:
    return os.path.abspath(sys.executable)


def pythonw_exe() -> str:
    cand = os.path.join(os.path.dirname(python_exe()), "pythonw.exe")
    return cand if os.path.exists(cand) else python_exe()


def is_reparse_point(path: Path) -> bool:
    try:
        attrs = os.lstat(path).st_file_attributes
        return bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except (OSError, AttributeError):
        return path.is_symlink()


def same_target(p1: Path, p2: Path) -> bool:
    try:
        return os.path.normcase(str(p1.resolve())) == os.path.normcase(str(p2.resolve()))
    except OSError:
        return False


def ensure_junction(link_path: Path, target_dir: Path) -> str:
    """用 Windows Junction 挂载 Skill 目录（无需管理员权限）。"""
    if same_target(link_path, target_dir) and link_path.exists():
        return "already-linked"
    if os.path.lexists(link_path):
        if is_reparse_point(link_path):
            os.rmdir(link_path)
        else:
            return "skipped-existing-dir"
    link_path.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if r.returncode != 0:
        err = (r.stderr or r.stdout).decode("gbk", errors="replace").strip()
        return f"failed: {err}"
    return "linked"


def remove_junction(link_path: Path, target_dir: Path) -> str:
    if not os.path.lexists(link_path):
        return "not-found"
    if not is_reparse_point(link_path):
        return "skipped-non-link"
    if same_target(link_path, target_dir):
        os.rmdir(link_path)
        return "removed"
    return "skipped-other-target"


def detect_fixed_drives() -> list[str]:
    """列出 Windows 本地固定磁盘（如 ['C:\\', 'D:\\', 'E:\\']）。"""
    drives: list[str] = []
    try:
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if mask & (1 << i):
                letter = chr(ord("A") + i)
                root = f"{letter}:\\"
                dtype = ctypes.windll.kernel32.GetDriveTypeW(root)
                if dtype == 3:  # DRIVE_FIXED
                    drives.append(root)
    except Exception:
        for letter in ("C", "D", "E", "F"):
            root = f"{letter}:\\"
            if os.path.isdir(root):
                drives.append(root)
    return drives or ["C:\\"]


def choose_default_scratch_root(drives: list[str]) -> str:
    """优先选空间最大的非系统数据盘；若只有 C 盘则落 C:\\AgentScratch。"""
    sys_drive = os.environ.get("SystemDrive", "C:").upper().rstrip("\\") + "\\"
    data_drives = [d for d in drives if d.upper() != sys_drive]
    candidates = data_drives or drives
    best = candidates[0]
    best_free = -1
    for d in candidates:
        try:
            free = shutil.disk_usage(d).free
            if free > best_free:
                best_free = free
                best = d
        except OSError:
            pass
    return os.path.join(best, "AgentScratch")


def list_legit_root_dirs(drive_root: str, scratch_name: str) -> list[str]:
    """收集盘符根当前已存在的非临时目录作为 root_guards 白名单。"""
    allowed = {"$RECYCLE.BIN", "System Volume Information", scratch_name}
    try:
        for entry in os.scandir(drive_root):
            if entry.is_dir(follow_symlinks=False) and not is_tmp_name(entry.name):
                allowed.add(entry.name)
    except OSError:
        pass
    return sorted(allowed, key=str.lower)


def build_auto_config(
    scratch_root: str | None,
    retention_days: int | None,
    workspaces: list[str],
) -> dict:
    drives = detect_fixed_drives()
    root = os.path.normpath(os.path.expanduser(scratch_root)) if scratch_root else choose_default_scratch_root(drives)
    scratch_drive = os.path.splitdrive(root)[0].upper() + "\\"
    scratch_name = os.path.basename(root) or "AgentScratch"

    sweep_roots: list[dict] = []
    # 草稿区所在数据盘根目录（非 C 盘才自动 collect，C 盘根目录只 report 防止误碰系统组件）
    sys_drive = os.environ.get("SystemDrive", "C:").upper().rstrip("\\") + "\\"
    if scratch_drive != sys_drive:
        sweep_roots.append({"path": scratch_drive, "depth": 1, "action": "collect"})
    for ws in workspaces:
        ws_norm = os.path.normpath(os.path.expanduser(ws))
        if os.path.isdir(ws_norm):
            sweep_roots.append({"path": ws_norm, "depth": 8, "action": "collect"})
    for d in drives:
        if d.upper() not in (scratch_drive.upper(), sys_drive.upper()):
            sweep_roots.append({"path": d, "depth": 1, "action": "report"})
    sweep_roots.append({"path": "~\\Desktop", "depth": 2, "action": "report"})
    sweep_roots.append({"path": "~", "depth": 1, "action": "report"})

    root_guards: list[dict] = []
    if scratch_drive != sys_drive:
        root_guards.append(
            {
                "path": scratch_drive,
                "dirs_only": True,
                "allowed": list_legit_root_dirs(scratch_drive, scratch_name),
            }
        )

    cfg = dict(DEFAULT_CONFIG)
    cfg["scratch_root"] = root
    if retention_days is not None:
        cfg["retention_days"] = retention_days
    cfg["sweep_roots"] = sweep_roots
    cfg["root_guards"] = root_guards
    return cfg


def get_drive_infos() -> list[dict]:
    """返回本地固定磁盘及可用空间信息。"""
    sys_drive = os.environ.get("SystemDrive", "C:").upper().rstrip("\\") + "\\"
    infos: list[dict] = []
    for d in detect_fixed_drives():
        free_gb = 0.0
        total_gb = 0.0
        try:
            u = shutil.disk_usage(d)
            free_gb = round(u.free / (1024**3), 1)
            total_gb = round(u.total / (1024**3), 1)
        except OSError:
            pass
        infos.append(
            {
                "drive": d,
                "is_system": d.upper() == sys_drive,
                "free_gb": free_gb,
                "total_gb": total_gb,
            }
        )
    return infos


def target_user_config_path() -> Path:
    env_cfg = os.environ.get("AGENT_SCRATCH_CONFIG")
    if env_cfg:
        return Path(os.path.expanduser(env_cfg)).resolve()
    return USER_CONFIG_PATH


def is_interactive_stdin() -> bool:
    """精确判断 stdin 是否为真实交互式控制台（规避 Windows 下 NUL 设备 isatty()==True 的坑）。"""
    if not sys.stdin or not sys.stdin.isatty():
        return False
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            h_stdin = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
            mode = ctypes.c_uint32()
            return bool(kernel32.GetConsoleMode(h_stdin, ctypes.byref(mode)))
        except Exception:
            return False
    return True


def prompt_scratch_root(recommended: str, drive_infos: list[dict]) -> str:
    """首次安装或重置配置时强制向用户确认：自动选择推荐路径，还是手动指定路径。

    非交互环境（例如 AI Agent 通过非交互终端执行）下绝不静默选盘，
    而是输出本机磁盘与推荐路径并以退出码 2 中止，强制 Agent 先询问用户后再传入 --auto 或 --scratch-root。
    """
    drives_desc = [
        f"  - {d['drive']}（{'系统盘，' if d['is_system'] else ''}剩余 {d['free_gb']} GB / 总计 {d['total_gb']} GB）"
        for d in drive_infos
    ]

    def abort_non_interactive() -> None:
        log("[需要用户确认] 首次安装或重置配置前，必须先询问用户选择草稿区路径（禁止静默选盘）。")
        log("检测到本机固定磁盘：")
        for line in drives_desc:
            log(line)
        log(f"自动推荐路径：{recommended}")
        log("")
        log("请向用户确认以下两种方式之一后重新运行：")
        log(f'  1) 自动选择推荐路径（{recommended}）：运行 `python "{Path(__file__).resolve()}" --auto`')
        log(f'  2) 手动指定路径：运行 `python "{Path(__file__).resolve()}" --scratch-root "<用户指定的绝对路径>"`')
        sys.exit(2)

    if not is_interactive_stdin():
        abort_non_interactive()

    log("\n=== 请选择 AgentScratch 草稿区存放位置 ===")
    log("检测到本机固定磁盘：")
    for line in drives_desc:
        log(line)
    log(f"\n  [1] 自动选择推荐路径（默认）：{recommended}")
    log("  [2] 手动指定自定义绝对路径")
    while True:
        try:
            choice = input("\n请输入选项 [1/2]（直接回车选 1，也可直接粘贴绝对路径）：").strip()
        except EOFError:
            abort_non_interactive()
        if choice in ("", "1"):
            return recommended
        if choice == "2":
            custom = input("请输入草稿区绝对路径（例如 D:\\MyScratch）：").strip().strip("\"'")
            if re.match(r"^[a-zA-Z]:[\\/]", custom):
                return os.path.normpath(custom)
            log("路径无效：请输入带盘符的 Windows 绝对路径（例如 D:\\AgentScratch）。")
            continue
        raw = choice.strip("\"'")
        if re.match(r"^[a-zA-Z]:[\\/]", raw):
            return os.path.normpath(raw)
        log("输入无效，请输入 1、2 或完整的 Windows 绝对路径。")


def probe_environment() -> dict:
    home = Path.home()
    drives = detect_fixed_drives()
    cfg_path = target_user_config_path()
    detected_agents = []
    for name, marker in (
        ("claude", home / ".claude"),
        ("codex", home / ".codex"),
        ("antigravity_or_gemini", home / ".gemini"),
        ("cursor", home / ".cursor"),
    ):
        if marker.exists():
            detected_agents.append(name)
    return {
        "config_path": str(cfg_path),
        "config_exists": cfg_path.exists(),
        "current_scratch_root": load_config(cfg_path)["scratch_root"] if cfg_path.exists() else None,
        "recommended_scratch_root": choose_default_scratch_root(drives),
        "drives": get_drive_infos(),
        "detected_agents": detected_agents,
    }


def ensure_user_config(args: argparse.Namespace) -> dict:
    cfg_path = target_user_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    if args.from_config:
        src = Path(os.path.expanduser(args.from_config)).resolve()
        data = json.loads(src.read_text(encoding="utf-8"))
        if args.scratch_root:
            data["scratch_root"] = os.path.normpath(os.path.expanduser(args.scratch_root))
        if args.retention_days is not None:
            data["retention_days"] = args.retention_days
        cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        log(f"[配置] 已从 {src} 导入至 {cfg_path}")
        return load_config(cfg_path)

    if cfg_path.exists() and not args.reset_config:
        cfg = load_config(cfg_path)
        changed = False
        if args.scratch_root:
            cfg["scratch_root"] = os.path.normpath(os.path.expanduser(args.scratch_root))
            changed = True
        if args.retention_days is not None:
            cfg["retention_days"] = args.retention_days
            changed = True
        if changed:
            cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            log(f"[配置] 已更新 {cfg_path}")
        else:
            log(f"[配置] 保留现有配置 {cfg_path}")
        return cfg

    chosen_root = args.scratch_root
    if not chosen_root:
        drives = detect_fixed_drives()
        recommended = choose_default_scratch_root(drives)
        if args.auto:
            chosen_root = recommended
        else:
            chosen_root = prompt_scratch_root(recommended, get_drive_infos())

    cfg = build_auto_config(chosen_root, args.retention_days, args.workspace or [])
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    log(f"[配置] 已生成本机配置 {cfg_path}（草稿区：{cfg['scratch_root']}）")
    return cfg


def render_anchor_block(scratch_root: str, agent_name: str, retention_days: int | None) -> str:
    ret_txt = f"保留期 {retention_days} 天，到期自动进回收站" if retention_days else "到期仅提醒不自动清理"
    return (
        f"{MARKER_BEGIN}\n"
        f"## 临时文件统一草稿区（agent-scratch）\n"
        f"- 临时文件、探查脚本、一次性脚本、截图、抽帧、日志、中间 JSON、试跑输出只放 "
        f"`{scratch_root}\\{agent_name}\\<YYYYMMDD>-<任务名>\\`（用完留在原地，每日巡检统一处理，{ret_txt}）。\n"
        f"- 禁止在盘符根目录、仓库/项目目录、桌面新建 `tmp`、`tmp_xxx`、`.tmp`、`temp_xxx`、`scratch`；"
        f"脚本禁止写 `/tmp/...`（Windows 会解析到当前盘符根目录）。\n"
        f"- 视频原片/成片放素材库，项目运行产物放 `var/` 或 `.runtime/`，长期资产放仓库正式目录。"
        f"建目录或巡检操作见全局 skill `agent-scratch` 与 `{scratch_root}\\README.md`。\n"
        f"{MARKER_END}"
    )


def upsert_markdown_anchor(md_path: Path, block: str) -> str:
    existing = md_path.read_text(encoding="utf-8", errors="replace") if md_path.exists() else ""
    if MARKER_BEGIN in existing and MARKER_END in existing:
        updated = re.sub(
            re.escape(MARKER_BEGIN) + r".*?" + re.escape(MARKER_END),
            lambda _m: block,
            existing,
            flags=re.S,
        )
        if updated == existing:
            return "unchanged"
        md_path.write_text(updated, encoding="utf-8", newline="\n")
        return "updated"
    sep = "" if not existing else ("\n\n" if not existing.endswith("\n\n") else "")
    if existing and existing.endswith("\n") and not existing.endswith("\n\n"):
        sep = "\n"
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(existing + sep + block + "\n", encoding="utf-8", newline="\n")
    return "appended"


def remove_markdown_anchor(md_path: Path) -> str:
    if not md_path.exists():
        return "not-found"
    existing = md_path.read_text(encoding="utf-8", errors="replace")
    if MARKER_BEGIN not in existing:
        return "not-present"
    updated = MARKER_RE.sub("\n", existing).strip()
    md_path.write_text((updated + "\n") if updated else "", encoding="utf-8", newline="\n")
    return "removed"


def sync_skill_links(uninstall: bool = False) -> None:
    home = Path.home()
    canonical = home / ".agents" / "skills" / SKILL_NAME
    targets: list[tuple[str, Path, bool]] = [
        # (名称, 链接路径, 仅在父目录父级存在时挂载)
        ("通用 .agents/skills", canonical, False),
        ("Claude Code", home / ".claude" / "skills" / SKILL_NAME, True),
        ("Codex", home / ".codex" / "skills" / SKILL_NAME, True),
        ("Cursor", home / ".cursor" / "skills" / SKILL_NAME, True),
    ]
    # Antigravity/Gemini 已自动扫描 ~/.agents/skills；仅当未启用 ~/.agents/skills 时才额外挂到 ~/.gemini/config/skills
    if not canonical.exists() and (home / ".gemini" / "config" / "skills").exists():
        targets.append(("Gemini/Antigravity", home / ".gemini" / "config" / "skills" / SKILL_NAME, True))

    for label, link_path, require_parent_home in targets:
        if same_target(link_path, SKILL_DIR) and not is_reparse_point(link_path):
            log(f"[Skill] {label}: 本体位于 {link_path}")
            continue
        if uninstall:
            st = remove_junction(link_path, SKILL_DIR)
            if st != "not-found":
                log(f"[Skill] {label}: {st} ({link_path})")
            continue
        if require_parent_home and not link_path.parent.parent.exists():
            continue
        st = ensure_junction(link_path, SKILL_DIR)
        log(f"[Skill] {label}: {st} -> {link_path}")


def sync_rule_anchors(cfg: dict, uninstall: bool = False) -> None:
    home = Path.home()
    scratch_root = cfg["scratch_root"]
    retention = cfg.get("retention_days")

    agent_rule_files: list[tuple[str, Path, str]] = [
        ("Claude Code", home / ".claude" / "CLAUDE.md", "claude"),
        ("Codex", home / ".codex" / "AGENTS.md", "codex"),
        ("Antigravity/Gemini", home / ".gemini" / "GEMINI.md", "antigravity"),
    ]
    for label, md_path, agent_name in agent_rule_files:
        if not md_path.parent.exists():
            continue
        if uninstall:
            st = remove_markdown_anchor(md_path)
            if st != "not-found":
                log(f"[规则锚点] {label}: {st} ({md_path})")
        else:
            block = render_anchor_block(scratch_root, agent_name, retention)
            st = upsert_markdown_anchor(md_path, block)
            log(f"[规则锚点] {label}: {st} ({md_path})")

    # Cursor 全局规则文件（若 ~/.cursor 存在）
    cursor_dir = home / ".cursor"
    cursor_mdc = cursor_dir / "rules" / "agent-scratch.mdc"
    if cursor_dir.exists():
        if uninstall:
            if cursor_mdc.exists():
                cursor_mdc.unlink()
                log(f"[规则锚点] Cursor: removed ({cursor_mdc})")
        else:
            cursor_mdc.parent.mkdir(parents=True, exist_ok=True)
            content = (
                "---\n"
                f"description: 临时文件统一放 {scratch_root}，不在盘根、仓库、项目目录或桌面建 tmp 类路径\n"
                "alwaysApply: true\n"
                "---\n\n"
                + render_anchor_block(scratch_root, "cursor", retention)
                + "\n"
            )
            cursor_mdc.write_text(content, encoding="utf-8", newline="\n")
            log(f"[规则锚点] Cursor: updated ({cursor_mdc})")


def _is_scratch_guard_entry(entry: dict) -> bool:
    blob = json.dumps(entry, ensure_ascii=False).lower()
    return "scratch_guard.py" in blob


def sync_claude_hook(guard_script: str, uninstall: bool = False) -> None:
    settings_path = Path.home() / ".claude" / "settings.json"
    if not settings_path.parent.exists():
        return
    data: dict = {}
    if settings_path.exists():
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8"))
        except Exception as e:
            log(f"[Hook] Claude Code: 跳过，settings.json 解析失败 ({e})")
            return

    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    pre = hooks.get("PreToolUse") if isinstance(hooks.get("PreToolUse"), list) else []
    cleaned = [item for item in pre if not _is_scratch_guard_entry(item)]

    if uninstall:
        if len(cleaned) != len(pre):
            if cleaned:
                hooks["PreToolUse"] = cleaned
            else:
                hooks.pop("PreToolUse", None)
            if hooks:
                data["hooks"] = hooks
            else:
                data.pop("hooks", None)
            settings_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            log(f"[Hook] Claude Code: removed ({settings_path})")
        return

    entry = {
        "matcher": "Write|Edit|NotebookEdit|Bash",
        "hooks": [
            {
                "type": "command",
                "command": python_exe().replace("\\", "/"),
                "args": [
                    guard_script.replace("\\", "/"),
                    "--agent",
                    "claude",
                    "--protocol",
                    "claude",
                ],
                "timeout": 15,
            }
        ],
    }
    cleaned.append(entry)
    hooks["PreToolUse"] = cleaned
    data["hooks"] = hooks
    settings_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    log(f"[Hook] Claude Code: configured ({settings_path})")


def sync_cursor_hook(guard_script: str, uninstall: bool = False) -> None:
    cursor_dir = Path.home() / ".cursor"
    if not cursor_dir.exists():
        return
    hooks_path = cursor_dir / "hooks.json"
    data: dict = {"version": 1, "hooks": {}}
    if hooks_path.exists():
        try:
            data = json.loads(hooks_path.read_text(encoding="utf-8"))
        except Exception as e:
            log(f"[Hook] Cursor: 跳过，hooks.json 解析失败 ({e})")
            return
    if not isinstance(data.get("hooks"), dict):
        data["hooks"] = {}

    cmd_str = f'"{python_exe()}" "{guard_script}" --agent cursor --protocol cursor'
    changed = False
    for event_name in ("beforeShellExecution", "preToolUse"):
        arr = data["hooks"].get(event_name)
        arr = arr if isinstance(arr, list) else []
        cleaned = [item for item in arr if not _is_scratch_guard_entry(item)]
        if uninstall:
            if len(cleaned) != len(arr):
                changed = True
                if cleaned:
                    data["hooks"][event_name] = cleaned
                else:
                    data["hooks"].pop(event_name, None)
        else:
            cleaned.append({"command": cmd_str})
            data["hooks"][event_name] = cleaned
            changed = True

    if uninstall:
        if changed:
            hooks_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            log(f"[Hook] Cursor: removed ({hooks_path})")
        return

    data.setdefault("version", 1)
    hooks_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    log(f"[Hook] Cursor: configured ({hooks_path})")


def sync_gemini_hook(guard_script: str, enable: bool, uninstall: bool = False) -> None:
    settings_path = Path.home() / ".gemini" / "settings.json"
    if not settings_path.exists():
        return
    if not enable and not uninstall:
        return
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except Exception as e:
        log(f"[Hook] Gemini CLI: 跳过，settings.json 解析失败 ({e})")
        return

    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    before = hooks.get("BeforeTool") if isinstance(hooks.get("BeforeTool"), list) else []
    cleaned = [item for item in before if not _is_scratch_guard_entry(item)]

    if uninstall:
        if len(cleaned) != len(before):
            if cleaned:
                hooks["BeforeTool"] = cleaned
            else:
                hooks.pop("BeforeTool", None)
            if hooks:
                data["hooks"] = hooks
            else:
                data.pop("hooks", None)
            settings_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            log(f"[Hook] Gemini CLI: removed ({settings_path})")
        return

    cmd_str = f'"{python_exe()}" "{guard_script}" --agent gemini --protocol gemini'
    cleaned.append(
        {
            "matcher": "write_file|replace|run_shell_command",
            "hooks": [{"name": "agent-scratch-guard", "type": "command", "command": cmd_str}],
        }
    )
    hooks["BeforeTool"] = cleaned
    data["hooks"] = hooks
    settings_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    log(f"[Hook] Gemini CLI: configured ({settings_path})")


def sync_mcp_workspaces(scratch_root: str, uninstall: bool = False) -> None:
    """如安装了 Chrome DevTools MCP，自动确保草稿区在 --workspace 白名单里。"""
    mcp_path = Path.home() / ".gemini" / "config" / "plugins" / "chrome-devtools-plugin" / "mcp_config.json"
    if not mcp_path.exists():
        return
    try:
        data = json.loads(mcp_path.read_text(encoding="utf-8"))
        srv = data.get("mcpServers", {}).get("chrome-devtools")
        if not isinstance(srv, dict) or not isinstance(srv.get("args"), list):
            return
    except Exception:
        return

    target_arg = f"--workspace={scratch_root}"
    args = list(srv["args"])
    if uninstall:
        new_args = [a for a in args if a.lower() != target_arg.lower()]
        if new_args != args:
            srv["args"] = new_args
            mcp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            log(f"[MCP] chrome-devtools: removed {target_arg}")
        return

    if not any(a.lower() == target_arg.lower() for a in args):
        args.append(target_arg)
        srv["args"] = args
        mcp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        log(f"[MCP] chrome-devtools: added {target_arg}")
    else:
        log(f"[MCP] chrome-devtools: already includes {target_arg}")


def manage_scheduled_task(scratch_root: str, uninstall: bool = False) -> None:
    sweep_script = str((SKILL_DIR / "scripts" / "scratch_sweep.py").resolve())
    env = dict(
        os.environ,
        SW_PY=pythonw_exe(),
        SW_SCRIPT=sweep_script,
        SW_DIR=str((SKILL_DIR / "scripts").resolve()),
        SW_TASK=TASK_NAME,
        SW_DESC=f"Daily sweep: collect stray agent temp files into {scratch_root} and expire old ones",
    )
    ps = PS_REMOVE_TASK if uninstall else PS_INSTALL_TASK
    r = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
        env=env,
        capture_output=True,
        timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    out = (r.stdout + r.stderr).decode("utf-8", errors="replace").strip()
    if r.returncode != 0:
        log(f"[计划任务] 失败（返回码 {r.returncode}）：{out}")
    else:
        log(f"[计划任务] {TASK_NAME}: {out or 'ok'}")


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    ap = argparse.ArgumentParser(description="agent-scratch 跨 Agent 一键安装与同步")
    ap.add_argument("--probe", action="store_true", help="仅探测本机磁盘、推荐路径与已装 Agent（输出 JSON，不做修改）")
    ap.add_argument("--auto", action="store_true", help="用户已确认采用自动推荐草稿区路径时传入")
    ap.add_argument("--scratch-root", default=None, help="手动指定草稿区绝对路径（如 D:\\AgentScratch）")
    ap.add_argument("--retention-days", type=int, default=None, help="设置保留天数（默认 7）")
    ap.add_argument("--from-config", default=None, help="从已有 scratch_config.json 导入本机配置")
    ap.add_argument("--workspace", action="append", help="需要自动归集的工作区路径（可多次传入）")
    ap.add_argument("--reset-config", action="store_true", help="重新选择草稿区路径并覆盖本机配置")
    ap.add_argument("--sync-agents", action="store_true", help="仅同步各 Agent 的 Skill 链接、规则锚点与 Hooks")
    ap.add_argument("--skip-hooks", action="store_true", help="不配置 Hook")
    ap.add_argument("--skip-task", action="store_true", help="不注册 Windows 每日计划任务")
    ap.add_argument("--enable-gemini-hook", action="store_true", help="同时为 Gemini CLI 写入 BeforeTool Hook")
    ap.add_argument("--uninstall", action="store_true", help="卸载计划任务、Hooks、锚点与 Skill 链接（不删草稿区数据）")
    ns = ap.parse_args()

    if ns.probe:
        log(json.dumps(probe_environment(), ensure_ascii=False, indent=2))
        return

    guard_script = str((SKILL_DIR / "scripts" / "scratch_guard.py").resolve())

    if ns.uninstall:
        cfg = load_config()
        manage_scheduled_task(cfg["scratch_root"], uninstall=True)
        sync_claude_hook(guard_script, uninstall=True)
        sync_cursor_hook(guard_script, uninstall=True)
        sync_gemini_hook(guard_script, enable=False, uninstall=True)
        sync_mcp_workspaces(cfg["scratch_root"], uninstall=True)
        sync_rule_anchors(cfg, uninstall=True)
        sync_skill_links(uninstall=True)
        log("卸载完成（草稿区数据与本机配置文件已保留，未删除）。")
        return

    cfg_path = target_user_config_path()
    cfg = load_config(cfg_path) if ns.sync_agents and cfg_path.exists() else ensure_user_config(ns)
    root = init_layout(cfg, config_path=cfg_path)
    log(f"[草稿区] 已初始化：{root}")

    sync_skill_links(uninstall=False)
    sync_rule_anchors(cfg, uninstall=False)
    if not ns.skip_hooks:
        sync_claude_hook(guard_script, uninstall=False)
        sync_cursor_hook(guard_script, uninstall=False)
        sync_gemini_hook(guard_script, enable=ns.enable_gemini_hook, uninstall=False)
    sync_mcp_workspaces(root, uninstall=False)

    if not ns.sync_agents and not ns.skip_task:
        manage_scheduled_task(root, uninstall=False)

    log("\n安装完成。建议先干跑一次巡检确认配置：")
    log(f'  python "{SKILL_DIR / "scripts" / "scratch_sweep.py"}"')


if __name__ == "__main__":
    main()
