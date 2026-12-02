---
name: agent-scratch
description: 统一管理本机所有 AI Agent（Claude Code、Codex、Antigravity、Gemini CLI、Cursor、Grok 等）的临时文件、探查脚本、一次性脚本、截图、日志、中间 JSON 与试跑输出。当需要新建临时任务目录、检查/清理 AgentScratch 草稿区、为新接入的 Agent 启用临时文件管理、维护放行白名单或每日巡检任务时使用。
---

# agent-scratch：跨 Agent 统一临时文件管理

任何 AI Agent 在本机产生临时文件时，都必须统一放入本机配置的草稿区目录（由 `~/.config/agent-scratch/config.json` 的 `scratch_root` 决定，例如 `E:\AgentScratch` 或 `D:\AgentScratch`），禁止在盘符根目录、代码仓库、项目目录或桌面创建临时文件或目录。

## 首次安装流程（必问用户，禁止静默选盘）

当用户要求在新设备首次安装、初始化或重置（`--reset-config`）本 Skill 时，**无论当前是什么 Agent，都必须先询问用户选择草稿区路径方式，绝不能跳过确认直接静默选盘**：

1. **先探测环境**（纯只读，不做任何修改）：
   ```powershell
   python scripts/install.py --probe
   ```
   从返回的 JSON 中读取 `drives`（各磁盘及剩余空间）与 `recommended_scratch_root`（自动推荐的剩余空间最大数据盘路径）。
2. **必须向用户提问确认两种方式之一**：
   - **选项 1（推荐，自动选择）**：使用系统自动推荐路径 `<recommended_scratch_root>`（附上各磁盘剩余空间供参考）；
   - **选项 2（手动指定）**：由用户输入自定义的草稿区绝对路径（例如 `D:\MyScratch`）。
3. **拿到用户明确选择后再执行安装**：
   - 用户选自动：`python scripts/install.py --auto`
   - 用户选手动：`python scripts/install.py --scratch-root "<用户指定的绝对路径>"`

> 防呆保护：在非交互环境下直接运行 `python scripts/install.py`（未带 `--auto` 或 `--scratch-root`）时，脚本会自动拦截并以退出码 `2` 中止，提示先向用户确认路径。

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

# 6. 新电脑首次安装：先 --probe 探查磁盘并询问用户选择自动或手动，再执行对应命令
python scripts/install.py --probe
python scripts/install.py --auto                           # 用户选自动推荐路径
python scripts/install.py --scratch-root "<用户指定路径>"    # 用户选手动指定路径

# 7. 日后新装了其他 Agent，一键同步规则与 Hooks（保留已有配置，不重复询问）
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
