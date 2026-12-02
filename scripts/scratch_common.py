# -*- coding: utf-8 -*-
"""agent-scratch 公共规则：配置加载、统一草稿区位置、临时命名识别与放行区域。

纯 Python 3 标准库实现。scratch_guard.py（多 Agent 写入前拦截）、
scratch_sweep.py（每日巡检清理）与 install.py（跨 Agent 安装器）共用这里的判断，
确保所有入口口径一致，且 Skill 本体不绑定任何机器的硬编码路径。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPTS_DIR.parent
DEFAULT_CONFIG_PATH = SKILL_DIR / "config" / "config.default.json"
USER_CONFIG_DIR = Path.home() / ".config" / "agent-scratch"
USER_CONFIG_PATH = USER_CONFIG_DIR / "config.json"

KNOWN_AGENTS = ("claude", "codex", "antigravity", "gemini", "cursor", "grok", "other")

DEFAULT_CONFIG: dict = {
    "scratch_root": "D:\\AgentScratch",
    "retention_days": 7,
    "grace_hours": 24,
    "max_auto_recycle_gb": 5,
    "runtime_zone_names": [".runtime", "var", "runtime"],
    "allow_paths": [],
    "allow_segments": [["supabase", ".temp"]],
    "hold_paths": [],
    "sweep_roots": [],
    "root_guards": [],
}

# 名字像“临时/草稿”的文件或目录。只看单个路径段，不看扩展名；绝不误伤 template / templates。
TMP_NAME_RE = re.compile(
    r"^(?:"
    r"[._]?tmp\d*"                  # tmp  .tmp  _tmp  tmp2
    r"|[._]?tmp[._\-].*"            # tmp_xxx  .tmp-xxx  tmp.xxx
    r"|tmp[a-z0-9_]{8}"             # Python tempfile 默认名 tmpab12cd34
    r"|tmpclaude-.*"
    r"|[._]?temp(?:[_\-].+)?"       # temp  temp_xxx（template 不算）
    r"|[._]?scratch(?:[._\-].*)?"   # scratch  scratch-xxx
    r")$",
    re.IGNORECASE,
)

# 这些路径段下面的内容不归本机制管（第三方依赖、版本库内部、系统目录）。
SKIP_COMPONENTS = {
    "node_modules",
    ".git",
    "site-packages",
    ".venv",
    "venv",
    "__pycache__",
    "$recycle.bin",
    "system volume information",
}

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}


def resolve_config_path() -> Path:
    """确定本机配置文件路径：环境变量 > 用户外置配置 > Skill 默认模板。"""
    env_cfg = os.environ.get("AGENT_SCRATCH_CONFIG")
    if env_cfg:
        return Path(os.path.expanduser(env_cfg)).resolve()
    if USER_CONFIG_PATH.exists():
        return USER_CONFIG_PATH
    if DEFAULT_CONFIG_PATH.exists():
        return DEFAULT_CONFIG_PATH
    return USER_CONFIG_PATH


def normalize_agent_name(agent: str | None) -> str:
    """规范化 agent 目录名，支持任意自定义小写英文名，空值或非法值回退为 other。"""
    if not agent:
        return "other"
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", agent.strip().lower()).strip("-")
    if not cleaned or cleaned.startswith("_"):
        return "other"
    return cleaned


def load_config(config_path: str | Path | None = None) -> dict:
    """加载合并后的配置：DEFAULT_CONFIG < config.default.json < 用户配置 < 环境变量。"""
    cfg = dict(DEFAULT_CONFIG)
    for cand in (DEFAULT_CONFIG_PATH, Path(config_path) if config_path else resolve_config_path()):
        if cand and cand.exists():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    cfg.update(data)
            except Exception:
                pass
    env_root = os.environ.get("AGENT_SCRATCH_ROOT")
    if env_root:
        cfg["scratch_root"] = env_root
    return cfg


def system_temp() -> str:
    """系统临时目录。

    不用 tempfile.gettempdir()：环境变量缺失时它会退回当前盘根的 TMP 目录甚至当前目录，
    导致盘根残留反而被误判为放行区域。
    """
    for key in ("TEMP", "TMP"):
        v = os.environ.get(key)
        if v and re.match(r"^[a-zA-Z]:[\\/]", v):
            return os.path.normpath(v)
    return os.path.join(str(Path.home()), "AppData", "Local", "Temp")


def _norm(p: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.expanduser(p)))


def to_windows_abs(raw: str, cwd: str | None = None) -> str | None:
    """把命令或工具参数里的路径写法统一成 Windows 绝对路径。

    认不出或不在本机文件系统上的（/dev/null、/usr/...）返回 None。
    Git Bash 的 /tmp 映射到系统临时目录，/e/x 映射到 E:\\x。
    """
    if not raw:
        return None
    p = raw.strip().strip("\"'")
    if not p or p.startswith("-"):
        return None
    if p in ("/dev/null", "nul", "NUL") or p.startswith("/dev/") or p.startswith("/proc/"):
        return None
    if p == "~" or p.startswith("~/") or p.startswith("~\\"):
        p = str(Path.home()) + p[1:]
    m = re.match(r"^/([a-zA-Z])(?:/(.*))?$", p)
    if m:
        p = f"{m.group(1).upper()}:\\{m.group(2) or ''}"
    elif p == "/tmp" or p.startswith("/tmp/"):
        p = system_temp() + p[4:]
    elif p.startswith("/"):
        return None  # 其他 POSIX 绝对路径不是本机 Windows 路径
    if not re.match(r"^[a-zA-Z]:[\\/]", p):
        if re.match(r"^[a-zA-Z]:", p):
            return None  # “E:foo” 这类相对盘符写法不处理
        p = os.path.join(cwd or os.getcwd(), p)
    return os.path.normpath(p)


def _allowed_prefixes(cfg: dict) -> list[str]:
    home = str(Path.home())
    prefixes = [
        cfg["scratch_root"],
        str(SKILL_DIR),
        str(USER_CONFIG_DIR),
        system_temp(),
        os.path.join(os.environ.get("SystemRoot", "C:\\Windows"), "Temp"),
        os.path.join(home, "AppData"),
        os.path.join(home, ".agents"),
        os.path.join(home, ".claude"),
        os.path.join(home, ".codex"),
        os.path.join(home, ".gemini"),
        os.path.join(home, ".cursor"),
        os.path.join(home, ".grok"),
        os.path.join(home, ".rustup"),
        os.path.join(home, ".cargo"),
        os.path.join(home, ".cache"),
    ]
    prefixes += list(cfg.get("allow_paths") or [])
    return [_norm(p) for p in prefixes if p]


def in_allowed_zone(abs_path: str, cfg: dict) -> bool:
    """统一草稿区、系统临时目录、各 agent 自身配置目录、项目运行区一律放行。"""
    n = _norm(abs_path)
    for pre in _allowed_prefixes(cfg):
        if n == pre or n.startswith(pre.rstrip("\\") + "\\"):
            return True
    parts = [x.lower() for x in Path(abs_path).parts[1:]]
    zone = {z.lower() for z in cfg.get("runtime_zone_names") or []}
    if any(x in SKIP_COMPONENTS or x in zone for x in parts):
        return True
    # 某些工具自带的固定目录，例如 Supabase CLI 的 supabase\.temp
    for seq in cfg.get("allow_segments") or []:
        seq_l = [x.lower() for x in seq]
        n_seq = len(seq_l)
        if n_seq and any(parts[i : i + n_seq] == seq_l for i in range(len(parts) - n_seq + 1)):
            return True
    return False


def tmp_component(abs_path: str, cfg: dict) -> tuple[str, str] | None:
    """路径里若有“临时命名”的一段且不在放行区域，返回 (那一段的名字, 它所在的目录)。"""
    if in_allowed_zone(abs_path, cfg):
        return None
    parts = Path(abs_path).parts
    for i, name in enumerate(parts[1:], start=1):
        if TMP_NAME_RE.match(name):
            return name, str(Path(*parts[:i]))
    return None


def is_tmp_name(name: str) -> bool:
    return bool(TMP_NAME_RE.match(name))
