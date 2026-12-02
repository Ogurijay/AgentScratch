# -*- coding: utf-8 -*-
"""install.py 探查与“首次安装必问路径”防呆测试（隔离沙盒，不碰本机配置、Hooks 或计划任务）。
运行：python tests/test_install.py
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
INSTALL = SCRIPTS / "install.py"

sys.path.insert(0, str(SCRIPTS))
import install as inst  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def main() -> None:
    checks: dict[str, bool] = {}

    with tempfile.TemporaryDirectory(prefix="agent-scratch-install-test-") as td:
        sandbox_cfg = Path(td) / "config.json"
        env = dict(os.environ, AGENT_SCRATCH_CONFIG=str(sandbox_cfg))

        # 1) --probe 纯只读探查，输出合法 JSON 且包含推荐路径与磁盘列表
        r_probe = subprocess.run(
            [sys.executable, str(INSTALL), "--probe"],
            capture_output=True,
            timeout=20,
            env=env,
        )
        probe_data = json.loads(r_probe.stdout.decode("utf-8", errors="replace"))
        checks["--probe 正常返回 JSON 且含磁盘与推荐路径"] = (
            r_probe.returncode == 0
            and isinstance(probe_data.get("drives"), list)
            and len(probe_data["drives"]) >= 1
            and bool(probe_data.get("recommended_scratch_root"))
            and probe_data.get("config_exists") is False
            and not sandbox_cfg.exists()
        )

        # 2) 非交互环境首次安装，未传 --auto / --scratch-root 必须以退出码 2 拦截且不建配置
        r_block = subprocess.run(
            [sys.executable, str(INSTALL), "--skip-hooks", "--skip-task"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
            env=env,
        )
        block_out = r_block.stdout.decode("utf-8", errors="replace")
        checks["非交互首次安装未传路径选择时必须退出码 2 拦截"] = (
            r_block.returncode == 2
            and not sandbox_cfg.exists()
            and "--auto" in block_out
            and "--scratch-root" in block_out
        )

        # 3) 通过模块验证 --auto 写入自动推荐路径到沙盒配置
        old_env = os.environ.get("AGENT_SCRATCH_CONFIG")
        try:
            os.environ["AGENT_SCRATCH_CONFIG"] = str(sandbox_cfg)
            ns_auto = argparse.Namespace(
                from_config=None,
                scratch_root=None,
                retention_days=None,
                workspace=None,
                reset_config=False,
                auto=True,
            )
            cfg_auto = inst.ensure_user_config(ns_auto)
            checks["--auto 正常生成配置并写入推荐路径"] = (
                sandbox_cfg.exists()
                and cfg_auto["scratch_root"] == probe_data["recommended_scratch_root"]
            )

            # 4) --reset-config 在非交互下不传 --auto/--scratch-root 同样必须退出码 2 拦截
            r_reset_block = subprocess.run(
                [sys.executable, str(INSTALL), "--reset-config", "--skip-hooks", "--skip-task"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=20,
                env=env,
            )
            checks["非交互 --reset-config 未传选择时同样退出码 2 拦截"] = r_reset_block.returncode == 2

            # 5) 手动指定 --scratch-root 写入自定义路径
            custom_root = r"D:\CustomScratchTest"
            ns_manual = argparse.Namespace(
                from_config=None,
                scratch_root=custom_root,
                retention_days=14,
                workspace=None,
                reset_config=True,
                auto=False,
            )
            cfg_manual = inst.ensure_user_config(ns_manual)
            checks["--scratch-root 手动指定路径与保留期生效"] = (
                cfg_manual["scratch_root"] == custom_root
                and cfg_manual["retention_days"] == 14
            )
        finally:
            if old_env is None:
                os.environ.pop("AGENT_SCRATCH_CONFIG", None)
            else:
                os.environ["AGENT_SCRATCH_CONFIG"] = old_env

    bad = 0
    for k, v in checks.items():
        bad += not v
        print("通过" if v else "失败", k)
    print(f"\n共 {len(checks)} 例，失败 {bad} 例")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
