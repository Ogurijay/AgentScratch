# AgentScratch

跨 Agent 通用全局 Skill（纯 Python 3 标准库，零外部依赖）：统一管理 Windows 上所有 AI Agent（Claude Code、Codex、Antigravity、Gemini CLI、Cursor、Grok 及任意后续接入的 Agent）的临时文件、探查脚本、截图与中间产物，杜绝盘符根目录、仓库与桌面散落 `tmp_xxx` 残留。

## 三层保障架构

1. **全局 Skill + 常驻规则锚点（覆盖所有 Agent）**
   - 本仓库本身即标准全局 Skill（含 `SKILL.md`），作为唯一真相源安装在 `~/.agents/skills/agent-scratch`。
   - `install.py` 自动用 Windows Junction 挂载到本机已安装各 Agent 的 `skills/` 目录，并在其常驻全局指令文件（`CLAUDE.md`、`AGENTS.md`、`GEMINI.md`、Cursor Rules）中幂等写入 3 行精简规则锚点，解决 Skill 默认按需加载可能漏触发的问题。
2. **通用多 Agent 写入前拦截（`scripts/scratch_guard.py`）**
   - 支持 `--agent <name>` 与多 Hook 协议自适应（Claude Code `PreToolUse`、Cursor `beforeShellExecution` / `preToolUse`、Gemini CLI `BeforeTool`），同时提供 `--check` / `--check-cmd` 通用 CLI 模式供任意脚本或新 Agent 接入。
   - 只拦新建、不拦改旧文件；自动跳过远程命令（`ssh`/`docker`/`wsl`）、heredoc 正文、`template`/`templates`、项目运行区（`var/`/`.runtime/`）；异常一律静默放行，不阻塞正常工作。
3. **操作系统级每日巡检（`scripts/scratch_sweep.py` + Windows 计划任务）**
   - 每天 `08:30` 通过无窗 `pythonw.exe` 自动巡检（错过开机补跑）：
     - 漏网残留静置满 24 小时归集进 `_inbox\<日期>\`，原路径记录在 `_reports\collected.jsonl`；
     - 草稿区超过保留期（默认 7 天）的任务目录静默移入系统回收站；
     - 监控盘符根目录白名单以外的新增目录，生成 `_reports\latest.md`。
   - **硬保护**：含视频、含 `.keep`、含目录链接（Junction/Symlink）、被 Git 跟踪、或单目录超 5GB 的条目永不自动搬动或清理。

## 新 Windows 电脑两行安装

要求：已安装 Python 3 与 Git。

```powershell
git clone https://github.com/Ogurijay/AgentScratch.git "$env:USERPROFILE\.agents\skills\agent-scratch"
python "$env:USERPROFILE\.agents\skills\agent-scratch\scripts\install.py"
```

### 首次安装的“必问路径”机制

- **你在终端手动运行 `install.py`**：首次安装会先列出本机所有磁盘及剩余空间，交互询问你是选择 **`[1] 自动推荐路径（剩余空间最大的数据盘）`** 还是 **`[2] 手动输入自定义路径`**。
- **你让任意 AI Agent 帮你安装**：
  - `SKILL.md` 强制要求 Agent 先运行 `install.py --probe` 探查磁盘，再向你提问确认“自动选择”还是“手动指定”；
  - 即使某个 Agent 忘记提问直接运行 `install.py`，脚本检测到非交互环境且未传 `--auto` / `--scratch-root` 时也会**硬拦截并以退出码 `2` 中止**，逼着 Agent 先征求你的选择。

确认路径后，安装脚本会自动完成：
- 生成本机外置配置 `~/.config/agent-scratch/config.json`（Skill 本体保持零机器硬编码，可随时 `git pull` 更新）；
- 初始化草稿区目录与 `README.md`；
- 探测本机所有已装 Agent，挂载 Skill 链接、写入常驻规则锚点、配置 Hooks、补齐 Chrome DevTools MCP 目录白名单；
- 注册每日计划任务 `AgentScratch-sweep-daily`。

### 常用安装参数

```powershell
# 只探测本机磁盘、自动推荐路径与已装 Agent（JSON，纯只读）
python scripts/install.py --probe

# 明确采用自动推荐路径安装（跳过交互提示）
python scripts/install.py --auto

# 手动指定草稿区位置、保留期与需要自动归集的工作区
python scripts/install.py --scratch-root D:\AgentScratch --retention-days 7 --workspace D:\Workspace

# 从旧版 scratch_config.json 无损迁移本机规则
python scripts/install.py --from-config E:\old\scratch_config.json

# 日后新安装了其他 Agent，一键补挂规则与 Hook
python scripts/install.py --sync-agents

# 启用 Gemini CLI BeforeTool Hook（可选）
python scripts/install.py --sync-agents --enable-gemini-hook

# 卸载所有接入与计划任务（保留草稿区用户数据与配置文件）
python scripts/install.py --uninstall
```

## 常用命令与测试

```powershell
python scripts/scratch_sweep.py status            # 查看配置与最近巡检摘要
python scripts/scratch_sweep.py new codex audit   # 创建规范任务目录并打印路径
python scripts/scratch_sweep.py                   # 干跑巡检（只出清单，不动文件）
python scripts/scratch_sweep.py --apply           # 正式执行归集与到期回收

python tests/test_guard.py                        # 运行多 Agent 拦截测试
python tests/test_sweep_e2e.py                    # 运行沙盒端到端测试（不碰真实数据）
python tests/test_install.py                      # 运行安装路径必问与探查测试
```
