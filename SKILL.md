---
name: agent-scratch
description: 统一管理本机所有 AI Agent（Claude Code、Codex、Antigravity、Gemini CLI、Cursor、Grok 等）的临时文件、探查脚本、一次性脚本、截图、日志、中间 JSON 与试跑输出。当需要新建临时任务目录、检查/清理 AgentScratch 草稿区、为新接入的 Agent 启用临时文件管理、维护放行白名单或每日巡检任务时使用。
---

# agent-scratch：跨 Agent 统一临时文件管理

任何 AI Agent 在本机产生临时文件时，都必须统一放入本机配置的草稿区目录（由 `~/.config/agent-scratch/config.json` 的 `scratch_root` 决定，例如 `E:\AgentScratch` 或 `D:\AgentScratch`），禁止在盘符根目录、代码仓库、项目目录或桌面创建临时文件或目录。

## 核心规则（所有 Agent 统一遵守）

1. **统一存放路径**：`<scratch_root>\<你的agent名>\<YYYYMMDD>-<任务名>\`
   - 例如 `<scratch_root>\antigravity\20261203-api-audit\`、`<scratch_root>\claude\20261203-log-check\`、`<scratch_root>\codex\20261203-bench\`。
   - agent 名使用小写工具名（`claude`、`codex`、`antigravity`、`gemini`、`cursor`、`grok` 或任意自定义小写名，未识别时用 `other`）。
   - 一个任务一个目录，用完留在原地即可，由每日系统巡检按保留期自动移入回收站。
2. **禁止散落临时路径**：不要在盘符根目录、仓库或项目目录、桌面新建 `tmp`、`tmp_xxx`、`.tmp`、`temp_xxx`、`scratch` 这类路径。
3. **禁止脚本硬写 `/tmp/...`**：在 Windows 上 Python / Node 会将 `/tmp/...` 解析为当前盘符根目录（如 `E:\tmp\...`），一律使用草稿区绝对路径。
4. **以下不算临时文件（不要放草稿区）**：
   - 视频原片、成片与正式媒体素材：放对应素材库；
   - 项目自身运行产物：放项目内的 `var/`、`.runtime/` 或 `runtime/`；
   - 长期保留的文档、结论与代码：放仓库正式目录。

## 常用命令（任一 Agent 可直接执行）

以下脚本均位于本 Skill 的 `scripts/` 目录（纯 Python 3 标准库，零依赖）：

```powershell
# 1. 查看当前草稿区路径、本机配置与最近一次巡检摘要
python scripts/scratch_sweep.py status

# 2. 为当前任务新建并打印规范草稿目录（直接用返回的路径落盘）
python scripts/scratch_sweep.py new <agent名> <任务名>

# 3. 干跑巡检（只出报告 _reports\latest.md，不搬动也不删除任何文件）
python scripts/scratch_sweep.py

# 4. 正式执行巡检（归集静置残留到 _inbox + 到期任务移入回收站）
python scripts/scratch_sweep.py --apply

# 5. CLI 自检某个路径或命令是否违规（违规返回码 2，合规返回码 0）
python scripts/scratch_guard.py --agent <agent名> --check "<路径>"
python scripts/scratch_guard.py --agent <agent名> --check-cmd "<shell命令>"

# 6. 新装了其他 Agent 或新电脑首次启用时，一键同步所有 Agent 接入与计划任务
python scripts/install.py
python scripts/install.py --sync-agents
```

## 安全保护红线（每日巡检自动执行）

- **含视频保护**：含 `.mp4/.mov/.mkv/.webm/.avi/.m4v` 的目录永不自动搬动或清理，置顶在 `_reports\latest.md` 提醒人工处理。
- **`.keep` 保护**：在任意任务目录内放置空文件 `.keep`，该目录永不被自动清理。
- **目录链接保护**：含符号链接或 Junction 的目录永不跟进统计、永不搬动、永不移入回收站。
- **Git 与运行区保护**：被 Git 跟踪的文件、`node_modules`、`.git`、虚拟环境、项目 `var/`/`.runtime/`/`runtime/`、`supabase/.temp` 均自动跳过。
- **温和清理**：到期目录仅移入 Windows 回收站，单目录超 `max_auto_recycle_gb`（默认 5GB）不自动回收；外部归集残留先静置 `grace_hours`（默认 24 小时），搬入 `_inbox\<日期>\` 后原路径记录在 `_reports\collected.jsonl`。

## 维护与排障

- **放行某个项目固定临时目录**：将该绝对路径加入 `~/.config/agent-scratch/config.json` 的 `allow_paths`。
- **暂缓某个存量目录**：加入 `hold_paths`。
- **临时关闭写入前拦截**：设置环境变量 `AGENT_SCRATCH_GUARD=off`。
- **停用每日定时巡检**：`schtasks /Change /TN AgentScratch-sweep-daily /DISABLE`。
- **卸载接入**（不删除草稿区里的用户文件）：`python scripts/install.py --uninstall`。
