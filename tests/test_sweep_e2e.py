# -*- coding: utf-8 -*-
"""端到端验证巡检的关键行为（在沙盒目录里运行，不碰任何真实数据）：
1 静置够久的残留被归集；2 近期在用的不动；3 含视频与目录链接的不动；
4 到期目录进回收站、含视频/.keep/目录链接及 _hold 系统目录不清；5 根目录守卫只报名单外目录。
运行：python tests/test_sweep_e2e.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
sys.path.insert(0, SCRIPTS)
import scratch_sweep as sw  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def pick_sandbox_base() -> str:
    cfg_root = sw.expand(sw.load_config()["scratch_root"])
    drive = os.path.splitdrive(cfg_root)[0]
    if drive and os.path.isdir(drive + "\\"):
        return os.path.join(cfg_root, "other", "_selftest-sweep")
    return os.path.join(str(Path.home()), "AgentScratchSelfTest")


BOX = pick_sandbox_base()
AREA = os.path.join(BOX, "area")
ROOT = os.path.join(BOX, "scratch")
shutil.rmtree(BOX, ignore_errors=True)
OLD = time.time() - 10 * 86400


def make(path: str, name: str = "a.txt", old: bool = True) -> None:
    os.makedirs(path, exist_ok=True)
    f = os.path.join(path, name)
    with open(f, "w", encoding="utf-8") as fh:
        fh.write("x")
    if old:
        os.utime(f, (OLD, OLD))
        os.utime(path, (OLD, OLD))


make(os.path.join(AREA, "tmp_old"))                                     # 应归集
make(os.path.join(AREA, "tmp_fresh"), old=False)                        # 近期在用，不动
make(os.path.join(AREA, "tmp_video"), name="cut.mp4")                   # 含视频，不动
make(os.path.join(AREA, "proj", ".runtime", "tmp_run"))                 # 项目运行区，不管
make(os.path.join(AREA, "docs", "templates"))                           # 不是临时命名
make(os.path.join(ROOT, "antigravity", "20261001-expired"))             # 到期，应进回收站
make(os.path.join(ROOT, "claude", "20261001-video"), name="v.mp4")      # 到期但含视频
make(os.path.join(ROOT, "codex", "20261001-keep"), name=".keep")        # 到期但有 .keep
make(os.path.join(ROOT, "cursor", "20261201-fresh"), old=False)         # 没到期
make(os.path.join(ROOT, "_hold", "20261001-precious"))                  # _hold 系统目录永不清

# 目录链接（junction）：链接目标在别处，统计、搬动、清理都不能顺着走
TARGET = os.path.join(BOX, "link_target")
make(TARGET, name="precious.txt")
LINKS = []
for holder in (os.path.join(AREA, "tmp_linked"), os.path.join(ROOT, "claude", "20261001-linked")):
    make(holder)
    link = os.path.join(holder, "deps")
    subprocess.run(["cmd", "/c", "mklink", "/J", link, TARGET], capture_output=True, check=True)
    os.utime(holder, (OLD, OLD))
    LINKS.append(link)

# 根目录监控：dirs_only=True 时只报名单外目录，零散文件不报
make(os.path.join(AREA, "SomeCache"), old=False)
with open(os.path.join(AREA, "stray.dat"), "w", encoding="utf-8") as fh:
    fh.write("x")

cfg = sw.load_config()
cfg.update(
    scratch_root=ROOT,
    retention_days=7,
    grace_hours=24,
    hold_paths=[],
    root_guards=[{"path": AREA, "dirs_only": True, "allowed": ["proj", "docs"]}],
    sweep_roots=[{"path": AREA, "depth": 6, "action": "collect"}],
)
res = sw.run_sweep(cfg, apply=True)

checks = {
    "静置残留已归集": not os.path.exists(os.path.join(AREA, "tmp_old"))
    and len(res["collected"]) == 1
    and os.path.isfile(os.path.join(res["collected"][0]["moved_to"], "a.txt")),
    "近期在用的没动": os.path.isdir(os.path.join(AREA, "tmp_fresh")),
    "含视频的没动": os.path.isfile(os.path.join(AREA, "tmp_video", "cut.mp4"))
    and any(x["path"].endswith("tmp_video") for x in res["has_video"]),
    "含目录链接的残留没被搬": os.path.isdir(os.path.join(AREA, "tmp_linked"))
    and any("目录链接" in x.get("why", "") for x in res["pending"]),
    "含目录链接的到期目录没被清": os.path.isdir(os.path.join(ROOT, "claude", "20261001-linked")),
    "链接目标完好": os.path.isfile(os.path.join(TARGET, "precious.txt")),
    "统计不把链接目标算进来": sw.walk_stats(os.path.join(AREA, "tmp_linked"))["files"] == 1,
    "拒绝把含链接的目录送回收站": sw.recycle(os.path.join(AREA, "tmp_linked"))[0] is False,
    "项目运行区没动": os.path.isdir(os.path.join(AREA, "proj", ".runtime", "tmp_run")),
    "templates 没误判": os.path.isdir(os.path.join(AREA, "docs", "templates")),
    "到期目录进了回收站": not os.path.exists(os.path.join(ROOT, "antigravity", "20261001-expired"))
    and len(res["expired"]) == 1,
    "到期但含视频的没清": os.path.isfile(os.path.join(ROOT, "claude", "20261001-video", "v.mp4")),
    "到期但有 .keep 的没清": os.path.isdir(os.path.join(ROOT, "codex", "20261001-keep")),
    "没到期的没清": os.path.isdir(os.path.join(ROOT, "cursor", "20261201-fresh")),
    "_hold 系统目录永不清": os.path.isdir(os.path.join(ROOT, "_hold", "20261001-precious")),
    "刚归集进来的没被当场清掉": os.path.isdir(res["collected"][0]["moved_to"]) if res["collected"] else False,
    "根目录监控只报名单外的目录": [os.path.basename(x["path"]) for x in res["extras"]] == ["SomeCache"],
    "无报错": not res["errors"],
}

bad = 0
for k, v in checks.items():
    bad += not v
    print("通过" if v else "失败", k)
print("errors:", res["errors"])

for link in LINKS:  # 先只摘掉链接本身，再删沙盒
    if os.path.lexists(link):
        os.rmdir(link)
shutil.rmtree(BOX, ignore_errors=True)
sys.exit(1 if bad else 0)
