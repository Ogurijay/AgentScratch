# -*- coding: utf-8 -*-
"""agent-scratch 通用多 Agent 写入前拦截器。

支持任意接入 Agent 的 Hook 协议及通用 CLI 自检模式：
- Claude Code (`--protocol claude` / `auto`)：PreToolUse Hook
- Cursor (`--protocol cursor` / `auto`)：beforeShellExecution / preToolUse Hook
- Gemini CLI (`--protocol gemini` / `auto`)：BeforeTool Hook
- 通用 CLI (`--check <path>` / `--check-cmd <cmd>`)：任意 Agent 或脚本直接调用

原则：
- 只拦“新建”，不拦对已有文件的修改。
- 任何解析失败一律放行（宁可漏拦、不可误伤正常工作），漏网的由每日巡检归集。
- 远程/容器命令（ssh、scp、docker、wsl 等）整条不检查，远端 /tmp 不归本机管。
- 环境变量 AGENT_SCRATCH_GUARD=off/0/false 可临时关闭拦截。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from scratch_common import (  # noqa: E402
    load_config,
    normalize_agent_name,
    tmp_component,
    to_windows_abs,
)

REMOTE_RE = re.compile(
    r"(?:^|[\s;&|(])(?:ssh|scp|sftp|rsync|wsl|docker|kubectl|plink|pscp)(?:\.exe)?\s"
)
HEREDOC_RE = re.compile(
    r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1[^\n]*\n.*?\n[ \t]*\2[ \t]*(?=\n|$)",
    re.S,
)
SEPARATORS = {";", "&&", "||", "|", "&", "(", ")", "|&", ";;"}
REDIRECTS = {">", ">>", "&>", "&>>", ">|"}
CREATE_ALL_ARGS = {"mkdir", "touch", "tee"}
CREATE_LAST_ARG = {"cp", "mv"}
PREFIX_WORDS = {"sudo", "command", "time", "nohup", "exec"}
NOT_A_PATH_RE = re.compile(r"[()=:*?<>|]$|[(){}=*?$`]")

FILE_TOOLS = {
    "write",
    "edit",
    "notebookedit",
    "multiedit",
    "write_file",
    "edit_file",
    "replace",
    "create_file",
    "write_to_file",
    "str_replace",
    "file_write",
}
SHELL_TOOLS = {
    "bash",
    "shell",
    "run_command",
    "run_shell_command",
    "execute_command",
    "terminal",
    "powershell",
}


def _looks_like_path(tok: str) -> bool:
    if not tok or tok.startswith("-") or tok.startswith("&"):
        return False
    t = re.sub(r"^[a-zA-Z]:", "", tok)  # 盘符里的冒号不算
    return not NOT_A_PATH_RE.search(t)


def bash_targets(command: str) -> list[tuple[str, str | None]]:
    """从一条 Shell/Bash 命令里找出“将被创建”的路径写法，连同它前面 cd 到的目录。"""
    if not command or REMOTE_RE.search(command):
        return []
    cmd = HEREDOC_RE.sub(lambda m: m.group(0).split("\n", 1)[0], command)
    cmd = cmd.replace("\r", "").replace("\n", " ; ")
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    tokens = list(lex)

    targets: list[tuple[str, str | None]] = []
    segment: list[str] = []
    cd_to: list[str | None] = [None]

    def flush() -> None:
        words = list(segment)
        segment.clear()
        rest: list[str] = []
        i = 0
        while i < len(words):
            w = words[i]
            if w in REDIRECTS:
                if i + 1 < len(words) and _looks_like_path(words[i + 1]):
                    targets.append((words[i + 1], cd_to[0]))
                i += 2
                continue
            rest.append(w)
            i += 1
        while rest and (rest[0] in PREFIX_WORDS or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", rest[0])):
            rest.pop(0)
        if not rest:
            return
        name = os.path.basename(rest[0]).lower()
        if name.endswith(".exe"):
            name = name[:-4]
        args = [a for a in rest[1:] if _looks_like_path(a)]
        if name in ("cd", "pushd") and args:
            cd_to[0] = (
                args[0]
                if cd_to[0] is None or re.match(r"^(?:[a-zA-Z]:|/|~)", args[0])
                else cd_to[0] + "/" + args[0]
            )
        elif name in CREATE_ALL_ARGS:
            targets.extend((a, cd_to[0]) for a in args)
        elif name in CREATE_LAST_ARG and len(args) >= 2:
            targets.append((args[-1], cd_to[0]))

    for tok in tokens:
        if tok in SEPARATORS:
            flush()
        else:
            segment.append(tok)
    flush()
    return targets


def build_deny_reason(name: str, parent: str, cfg: dict, agent: str) -> str:
    root = cfg["scratch_root"]
    agent_dir = normalize_agent_name(agent)
    example = os.path.join(root, agent_dir, datetime.now().strftime("%Y%m%d") + "-任务名")
    return (
        f"已拦截：不要在 {parent} 下创建临时路径“{name}”。"
        f"临时文件、探查脚本、截图、中间结果统一放 {root}\\{agent_dir}\\<YYYYMMDD>-<任务名>\\"
        f"（例如 {example}），用完留在原地即可，由每日巡检按保留期自动移入回收站。"
        "视频原片和成片不算临时文件，放素材库；项目运行产物放该项目的 var/ 或 .runtime/。"
        f"规则见 {root}\\README.md 或全局 skill agent-scratch。"
    )


def format_deny_output(protocol: str, reason: str) -> dict:
    if protocol == "cursor":
        return {
            "permission": "deny",
            "user_message": reason,
            "agent_message": reason,
        }
    if protocol == "gemini":
        return {
            "decision": "deny",
            "reason": reason,
        }
    # 默认 Claude Code 兼容格式（PreToolUse）
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def detect_protocol(data: dict, explicit: str) -> str:
    if explicit and explicit != "auto":
        return explicit
    event = str(data.get("hook_event_name") or "").lower()
    if event in ("beforeshellexecution", "beforemcpexecution", "beforesubmitprompt"):
        return "cursor"
    if event == "beforetool":
        return "gemini"
    if "workspace_roots" in data and "tool_name" not in data:
        return "cursor"
    return "claude"


def check_file_path(raw: str, cwd: str, cfg: dict, allow_existing: bool = True) -> tuple[str, str] | None:
    path = to_windows_abs(raw, cwd)
    if not path:
        return None
    if allow_existing and os.path.exists(path):
        return None
    return tmp_component(path, cfg)


def check_shell_command(command: str, cwd: str, cfg: dict) -> tuple[str, str] | None:
    for raw, cd_raw in bash_targets(command):
        base = (to_windows_abs(cd_raw, cwd) if cd_raw else None) or cwd
        path = to_windows_abs(raw, base)
        if not path:
            continue
        hit = tmp_component(path, cfg)
        if hit:
            return hit
    return None


def evaluate_hook_payload(data: dict, cfg: dict) -> tuple[str, str] | None:
    cwd = data.get("cwd") or ""
    if not cwd and isinstance(data.get("workspace_roots"), list) and data["workspace_roots"]:
        cwd = str(data["workspace_roots"][0])
    cwd = cwd or os.getcwd()

    # Cursor beforeShellExecution 等直接带顶层 command 的事件
    if "tool_name" not in data and isinstance(data.get("command"), str):
        return check_shell_command(data["command"], cwd, cfg)

    tool = str(data.get("tool_name") or "").strip().lower()
    tin = data.get("tool_input") or {}
    if not isinstance(tin, dict):
        return None

    if tool in FILE_TOOLS:
        raw = (
            tin.get("file_path")
            or tin.get("notebook_path")
            or tin.get("path")
            or tin.get("target_file")
            or tin.get("Path")
            or ""
        )
        return check_file_path(str(raw), cwd, cfg, allow_existing=True)

    if tool in SHELL_TOOLS:
        cmd = tin.get("command") or tin.get("CommandLine") or tin.get("cmd") or ""
        return check_shell_command(str(cmd), cwd, cfg)

    return None


def main() -> None:
    ap = argparse.ArgumentParser(description="agent-scratch 通用多 Agent 写入前拦截器")
    ap.add_argument("--agent", default="other", help="Agent 名称（claude/cursor/gemini/codex/antigravity/...）")
    ap.add_argument(
        "--protocol",
        default="auto",
        choices=["auto", "claude", "cursor", "gemini"],
        help="Hook 输入输出协议格式",
    )
    ap.add_argument("--check", metavar="PATH", help="CLI 模式：检查指定路径是否违规（违规退出码 2）")
    ap.add_argument("--check-cmd", metavar="CMD", help="CLI 模式：检查指定 shell 命令是否违规（违规退出码 2）")
    ap.add_argument("--cwd", default=None, help="CLI 模式下用于解析相对路径的工作目录")
    ap.add_argument("--json", action="store_true", help="CLI 模式下输出 JSON 结果")
    ap.add_argument("--config", default=None, help="指定配置文件路径")
    ns = ap.parse_args()

    if os.environ.get("AGENT_SCRATCH_GUARD", "").lower() in ("off", "0", "false"):
        return

    cfg = load_config(ns.config)

    # 通用 CLI 自检模式：供任意 Agent、脚本或自定义工作流调用
    if ns.check is not None or ns.check_cmd is not None:
        cwd = ns.cwd or os.getcwd()
        if ns.check is not None:
            hit = check_file_path(ns.check, cwd, cfg, allow_existing=False)
        else:
            hit = check_shell_command(ns.check_cmd, cwd, cfg)
        if hit:
            reason = build_deny_reason(hit[0], hit[1], cfg, ns.agent)
            if ns.json:
                out = {"allowed": False, "component": hit[0], "parent": hit[1], "reason": reason}
                sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False) + "\n").encode("utf-8"))
            else:
                sys.stdout.buffer.write((reason + "\n").encode("utf-8"))
            sys.exit(2)
        if ns.json:
            sys.stdout.buffer.write(b'{"allowed": true}\n')
        sys.exit(0)

    # Hook 模式：从 stdin 读取 JSON
    raw_stdin = sys.stdin.buffer.read().decode("utf-8", errors="replace").strip()
    if not raw_stdin:
        return
    data = json.loads(raw_stdin)
    if not isinstance(data, dict):
        return

    protocol = detect_protocol(data, ns.protocol)
    agent = ns.agent
    if agent == "other" and protocol in ("claude", "cursor", "gemini"):
        agent = protocol

    hit = evaluate_hook_payload(data, cfg)
    if hit:
        reason = build_deny_reason(hit[0], hit[1], cfg, agent)
        out = format_deny_output(protocol, reason)
        sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))
        sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        # 解析失败一律放行，不影响正常工作。
        sys.exit(0)
