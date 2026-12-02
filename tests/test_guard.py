# -*- coding: utf-8 -*-
"""scratch_guard 的多 Agent 协议与 CLI 测试。运行：python tests/test_guard.py"""
from __future__ import annotations

import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
GUARD = os.path.join(SCRIPTS, "scratch_guard.py")
CWD = r"E:\Workspace"

# 固定测试环境变量，使测试不依赖当前机器的真实盘符或配置
BASE_ENV = dict(os.environ, AGENT_SCRATCH_ROOT=r"E:\AgentScratch")
BASE_ENV.pop("AGENT_SCRATCH_GUARD", None)

CLAUDE_CASES = [
    # (工具, 输入, 是否应拦截)
    ("Bash", {"command": "mkdir -p /e/tmp_frames/a"}, True),
    ("Bash", {"command": "python x.py > /e/tmp/out.txt 2>&1"}, True),
    ("Bash", {"command": "echo hi > tmp_out.json"}, True),
    ("Bash", {"command": "cd /e && mkdir tmp_bf"}, True),
    ("Bash", {"command": "cp a.png b.png E:/Workspace/.tmp_qa/"}, True),
    ("Bash", {"command": r'touch "E:\\tmp\\x.txt"'}, True),
    ("Bash", {"command": "ffmpeg -i a.mp4 f_%03d.jpg && mkdir .tmp"}, True),
    ("Bash", {"command": "mkdir -p /e/AgentScratch/claude/20261203-demo/tmp"}, False),
    ("Bash", {"command": "cd /e/AgentScratch/claude/20261203-demo && mkdir tmp && echo 1 > tmp/a.txt"}, False),
    ("Bash", {"command": "echo hi > /tmp/claude-check.txt"}, False),
    ("Bash", {"command": "ls /e/tmp && cat /e/tmp/a.txt"}, False),
    ("Bash", {"command": "ssh devbox 'mkdir -p /opt/app/tmp_build && echo 1 > /tmp/x'"}, False),
    ("Bash", {"command": "python - <<'PY'\nif a > tmp_count:\n    print(1)\nPY"}, False),
    ("Bash", {"command": "mkdir -p Project/x/.runtime/tmp-job"}, False),
    ("Bash", {"command": "mkdir -p docs/templates && echo x > docs/template.md"}, False),
    ("Bash", {"command": "git status 2>&1 | head -5"}, False),
    ("Bash", {"command": 'echo "unbalanced'}, False),
    ("Bash", {"command": "rm -rf /e/tmp_old"}, False),
    ("Bash", {"command": "mv /e/tmp_old /e/AgentScratch/_inbox/x"}, False),
    ("Write", {"file_path": r"E:\tmp_new\a.py"}, True),
    ("Write", {"file_path": r"E:\Workspace\tmp_probe.py"}, True),
    ("Write", {"file_path": r"E:\Workspace\Sub\x\.tmp\a.json"}, True),
    ("Write", {"file_path": r"E:\AgentScratch\claude\20261203-demo\tmp_probe.py"}, False),
    ("Write", {"file_path": r"E:\Workspace\docs\template.md"}, False),
    ("Write", {"file_path": r"E:\Workspace\App\var\tmp\a.json"}, False),
    ("Edit", {"file_path": os.path.abspath(__file__)}, False),
    ("Read", {"file_path": r"E:\tmp\a.txt"}, False),
]


def run_hook(payload: dict, extra_args: list[str] | None = None, env: dict | None = None) -> tuple[int, dict | None]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    cmd = [sys.executable, GUARD] + (extra_args or [])
    r = subprocess.run(cmd, input=raw, capture_output=True, timeout=20, env=env or BASE_ENV)
    out = r.stdout.decode("utf-8", errors="replace").strip()
    return r.returncode, (json.loads(out) if out else None)


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    bad = 0
    total = 0

    # 1) Claude Code 协议 27 例
    for tool, tin, want in CLAUDE_CASES:
        total += 1
        code, data = run_hook({"tool_name": tool, "tool_input": tin, "cwd": CWD}, ["--agent", "claude", "--protocol", "claude"])
        denied = bool(data and data.get("hookSpecificOutput", {}).get("permissionDecision") == "deny")
        ok = code == 0 and denied == want
        bad += not ok
        desc = tin.get("command") or tin.get("file_path")
        print("通过" if ok else "失败", "[claude]", "拦截" if denied else "放行", tool, repr(desc)[:80])

    # 2) Cursor beforeShellExecution（顶层 command）
    total += 1
    code, data = run_hook(
        {"hook_event_name": "beforeShellExecution", "command": "mkdir tmp_cursor", "workspace_roots": [CWD]},
        ["--agent", "cursor", "--protocol", "auto"],
    )
    ok = (
        code == 0
        and isinstance(data, dict)
        and data.get("permission") == "deny"
        and "\\cursor\\" in data.get("agent_message", "")
    )
    bad += not ok
    print("通过" if ok else "失败", "[cursor]", "beforeShellExecution 拦截并指向 cursor 目录")

    # 3) Cursor preToolUse 放行草稿区
    total += 1
    code, data = run_hook(
        {"tool_name": "write_file", "tool_input": {"path": r"E:\AgentScratch\cursor\20261203-test\tmp.json"}, "cwd": CWD},
        ["--agent", "cursor", "--protocol", "cursor"],
    )
    ok = code == 0 and data is None
    bad += not ok
    print("通过" if ok else "失败", "[cursor]", "preToolUse 放行草稿区写入")

    # 4) Gemini CLI BeforeTool 协议
    total += 1
    code, data = run_hook(
        {"hook_event_name": "BeforeTool", "tool_name": "write_file", "tool_input": {"file_path": r"E:\Workspace\tmp_gem.py"}, "cwd": CWD},
        ["--agent", "gemini", "--protocol", "auto"],
    )
    ok = (
        code == 0
        and isinstance(data, dict)
        and data.get("decision") == "deny"
        and "\\gemini\\" in data.get("reason", "")
    )
    bad += not ok
    print("通过" if ok else "失败", "[gemini]", "BeforeTool write_file 拦截并指向 gemini 目录")

    # 5) 通用 CLI 模式：--check 违规与合规 + --check-cmd
    total += 1
    r = subprocess.run(
        [sys.executable, GUARD, "--agent", "antigravity", "--check", r"E:\Workspace\tmp_probe.py", "--json"],
        capture_output=True,
        timeout=20,
        env=BASE_ENV,
    )
    j = json.loads(r.stdout.decode("utf-8", errors="replace"))
    ok = r.returncode == 2 and j.get("allowed") is False and "\\antigravity\\" in j.get("reason", "")
    bad += not ok
    print("通过" if ok else "失败", "[cli]", "--check 违规返回码 2 且指向 antigravity")

    total += 1
    r = subprocess.run(
        [sys.executable, GUARD, "--agent", "codex", "--check-cmd", "mkdir -p E:/AgentScratch/codex/20261203-ok/tmp", "--json"],
        capture_output=True,
        timeout=20,
        env=BASE_ENV,
    )
    j = json.loads(r.stdout.decode("utf-8", errors="replace"))
    ok = r.returncode == 0 and j.get("allowed") is True
    bad += not ok
    print("通过" if ok else "失败", "[cli]", "--check-cmd 草稿区合规放行")

    # 6) AGENT_SCRATCH_GUARD=off 临时关闭开关
    total += 1
    off_env = dict(BASE_ENV, AGENT_SCRATCH_GUARD="off")
    code, data = run_hook({"tool_name": "Write", "tool_input": {"file_path": r"E:\tmp_off\a.py"}, "cwd": CWD}, ["--agent", "claude"], env=off_env)
    ok = code == 0 and data is None
    bad += not ok
    print("通过" if ok else "失败", "[env]", "AGENT_SCRATCH_GUARD=off 放行")

    print(f"\n共 {total} 例，失败 {bad} 例")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
