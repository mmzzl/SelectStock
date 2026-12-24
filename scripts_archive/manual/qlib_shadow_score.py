"""scripts/qlib_shadow_score.py — 影子打分：用指定模型目录走线上同一条 day_ranking 链路。

用途（2026-11-03）：batchH_r2（T+1 口径重训）上线前的影子对比——不改 8003 的任何状态，
单独进程、单独模型目录，把同一交易日的榜单原样落盘，再和线上 r1 的榜单对。

用法（跑两遍，一遍一个模型目录）：
  QLIB_MODEL_DIR=data/qlib/model_batchH_r1 QLIB_POOL_SOURCE=universe \
      /usr/bin/python3 scripts/qlib_shadow_score.py --out /tmp/shadow_r1.json
  QLIB_MODEL_DIR=data/qlib/model_batchH_r2 QLIB_POOL_SOURCE=universe \
      /usr/bin/python3 scripts/qlib_shadow_score.py --out /tmp/shadow_r2.json

说明：
- 复用 `stock_selector_qlib.serving.day_ranking`（人群闸门、护栏、同分兜底全部同源），
  不在这里另抄一份打分逻辑——影子榜和线上榜必须同一把尺子。
- `alert_ranking_coverage` 被替换成空操作：影子跑覆盖告警不该去吵值班渠道。
- 落盘字段：榜单全量行 + stats（人口/闸门/护栏/耗时），对比脚本按 code 对齐算重合与位移。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from stock_selector_qlib import serving            # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="影子打分（线上同链路，落盘 JSON）")
    ap.add_argument("--out", required=True, help="输出 JSON 路径")
    args = ap.parse_args()

    # 影子跑不发告警：覆盖问题写进输出文件里的 stats 就够，值班渠道别被影子的数字吵到
    serving.alert_ranking_coverage = lambda problem: False

    rows = serving.day_ranking(refresh=True)
    stats = dict(serving._cache.get("stats") or {})
    payload = {
        "run_id": (serving._cache.get("key") or ("?", "?"))[0],
        "date": rows[0]["date"] if rows else None,
        "stats": stats,
        "rows": rows,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    gate = stats.get("gate")
    gate_txt = "关闭" if gate is None else f"涨幅≥+{gate * 100:.1f}%"
    print(f"[影子] run_id={payload['run_id']} date={payload['date']} "
          f"榜上 {len(rows)} / 人口 {stats.get('population')} (闸门 {gate_txt}), "
          f"耗时 {stats.get('seconds')}s → {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
