"""用今天真实榜单跑一遍：基线 vs 加强资金流软扣，看名单差在哪。

只读脚本：不改 target.json、不发钉钉、不写生产库。屏蔽 serving 里的两个告警函数。
分别以 QLIB_FUND_STRONG=off/on 调用 serving.day_ranking(refresh=True)，各跑一次全池打分。

用法：
  /usr/bin/python3 scripts_archive/manual/today_ranking_ab.py > /tmp/today_ranking_ab.log 2>&1
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from stock_selector_qlib import online_env  # noqa: E402

# 与 nextday_order.py 完全一致：先切线上模型（batchH_r1 + 低吸闸门），
# 否则 day_ranking 用 batchFwd_h5 主榜，跟 target.json 不是同一个榜。
online_env.apply()

from stock_selector_qlib import serving  # noqa: E402

# 屏蔽告警，别污染钉钉
serving.alert_news_stale = lambda *a, **k: False
serving.alert_ranking_coverage = lambda *a, **k: False


def run(mode: str) -> list[dict]:
    os.environ["QLIB_FUND_STRONG"] = "off"
    os.environ["QLIB_FUND3_POOL"] = "off"
    os.environ["QLIB_FUND3_RANK"] = "off"
    if mode == "fund_strong":
        os.environ["QLIB_FUND_STRONG"] = "on"
    elif mode == "fund3_pool":
        os.environ["QLIB_FUND3_POOL"] = "on"
    elif mode == "fund3_rank":
        os.environ["QLIB_FUND3_RANK"] = "on"
    elif mode != "base":
        raise ValueError(mode)
    serving._cache.clear()          # 强制重算，不复用内存缓存
    rows = serving.day_ranking(refresh=True, wait=True)
    stats = serving.last_score_stats()
    return rows, stats


def main() -> int:
    out: dict[str, list[dict]] = {}
    for mode in ("base", "fund_strong", "fund3_pool", "fund3_rank"):
        print(f"\n======== mode={mode} ========", flush=True)
        rows, stats = run(mode)
        out[mode] = rows
        with open(f"/tmp/today_ranking_{mode}.csv", "w", encoding="utf-8") as f:
            f.write("rank,code,score_raw,score_adjusted,raw_rank\n")
            for r in rows:
                f.write(f"{r['rank']},{r['code']},{r['score_raw']:.6f},"
                        f"{r['score_adjusted']:.6f},{r.get('raw_rank','')}\n")
        print(f"日期={rows[0]['date'] if rows else '?'} 只数={len(rows)} "
              f"quality_fund={stats.get('quality_fund')} "
              f"quality_fund3={stats.get('quality_fund3')} "
              f"quality_vetoed={stats.get('quality_vetoed')}", flush=True)
        for r in rows[:10]:
            print(f"  #{r['rank']:<3} {r['code']}  chg={r.get('chg')} "
                  f"raw={r['score_raw']:.6f} adj={r['score_adjusted']:.6f} "
                  f"raw_rank={r.get('raw_rank')}", flush=True)

    base_order = [r["code"] for r in out["base"]]
    for mode in ("fund_strong", "fund3_pool", "fund3_rank"):
        order = [r["code"] for r in out[mode]]
        print(f"\n== {mode} ==", flush=True)
        print("基线 Top10:", " ".join(base_order[:10]), flush=True)
        print(f"{mode} Top10:", " ".join(order[:10]), flush=True)
        print("#1:", base_order[0] if base_order else "?", "->", order[0] if order else "?", flush=True)
        dropped = [c for c in base_order[:10] if c not in order]
        added = [c for c in order[:10] if c not in base_order]
        print("Top10 出局:", dropped, " 新进:", added, flush=True)
    off = {r["code"]: r for r in out["base"]}
    on = {r["code"]: r for r in out["fund3_rank"]}
    moved = [(c, off[c]["rank"], on[c]["rank"]) for c in off if c in on and off[c]["rank"] != on[c]["rank"]]
    moved.sort(key=lambda x: abs(x[1] - x[2]), reverse=True)
    print("名次变化最大的 10 只 (code, 基线, 3日排序因子):", flush=True)
    for x in moved[:10]:
        print("  ", x, flush=True)
    os.environ.pop("QLIB_FUND_STRONG", None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
