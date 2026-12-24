"""stock_selector_qlib/online_env.py — 让离线脚本与 8003 线上服务用同一套模型环境。

为什么存在（2026-11-03 排查「002938 满分第1 + universe 187→221」的结论）：
线上主榜的模型与票池由 deploy/selectstock-plugin-qlib.conf 的 environment 行决定
（QLIB_MODEL_DIR=model_batchH_r1、QLIB_POOL_SOURCE=universe）。任何不带这些环境变量
的进程里调 `serving.day_ranking()`，都会静默回退到 `data/qlib/model`（当时是老臂
batchW_c3）+ 老训练池 300 只——打出一个**另一个模型、另一群人口**的榜：
    - 没闸门 → day_ranking 的 chg 全是 None，委托单把当日涨幅显示成 +0.00%；
    - 榜单第 1 名与 8003 页面上的第 1 名对不上，影子账本会买进低吸臂根本不会选的票。
这就是那次「漂移」的全部真相：不是同一天跑了不同结果，是两套口径各跑各的。

用法（必须在 import serving **之前**调用）：
    from stock_selector_qlib import online_env
    online_env.apply()          # 只 setdefault，不覆盖显式传入的环境变量
    from stock_selector_qlib import serving
    rows = serving.day_ranking()

单一事实来源 = deploy conf：换模型只改 conf + 重启 8003，脚本下次运行自动跟上，
不存在第二处要同步的硬编码。
"""
from __future__ import annotations

import os
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CONF = REPO / "deploy" / "selectstock-plugin-qlib.conf"

# 只同步 QLIB_/PREF_ 开头的变量：PYTHONPATH 等运行时变量交给调用方自己决定
_ENV_RE = re.compile(r"\b((?:QLIB|PREF)_[A-Z_]+)=([^\s,]+)")


def apply(conf: Path | None = None, force: bool = False) -> dict[str, str]:
    """从 deploy conf 的 environment= 行读线上变量并注入 os.environ。

    force=False（默认）时用 setdefault：调用方显式设置过的变量（比如影子对比脚本
    故意用 QLIB_MODEL_DIR 指向候选模型）优先级更高。返回实际生效的变量字典。
    """
    conf = conf or CONF
    if not conf.exists():
        return {}
    env_line = ""
    for raw in conf.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if line.startswith("environment") and "=" in line:
            env_line = line.split("=", 1)[1]
    applied: dict[str, str] = {}
    for key, value in _ENV_RE.findall(env_line):
        value = value.strip().strip('"').strip("'")   # supervisor conf 里值带引号
        if force or key not in os.environ:
            os.environ[key] = value
        applied[key] = os.environ[key]
    return applied
