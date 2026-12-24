"""scripts/qlib_shadow_compare.py — 影子榜对比：r1 vs r2 同日榜单的重合与位移。

用法：
  /usr/bin/python3 scripts/qlib_shadow_compare.py data/qlib/shadow/shadow_r1_20261103.json \
      data/qlib/shadow/shadow_r2_20261103.json [--topk 30]

读数（全部只描述、不裁决）：
- 人口与榜面：闸门口径、人口只数、榜上只数、进榜率
- Top-K 重合：头 K 名交集（同名次 + 无序重合），换血比例
- 位移：共同票的名次变化分布（升/降/持平），分数 Spearman 相关
- 各自头 K 名单并排，人眼可直接对
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def load(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("--topk", type=int, default=30)
    args = ap.parse_args()

    A, B = load(args.a), load(args.b)
    ra = {r["code"]: r for r in A["rows"]}
    rb = {r["code"]: r for r in B["rows"]}
    ta = [r["code"] for r in A["rows"][:args.topk]]
    tb = [r["code"] for r in B["rows"][:args.topk]]
    common_all = sorted(set(ra) & set(rb))

    print(f"日期：A={A['date']} ({A['run_id']})  B={B['date']} ({B['run_id']})")
    for tag, P in (("A", A), ("B", B)):
        s = P["stats"]
        print(f"  {tag}: 人口 {s.get('population')} / 榜上 {s.get('universe')} "
              f"(闸门 {s.get('gate')})，护栏挡 {s.get('guard_dropped')}，"
              f"耗时 {s.get('seconds')}s")
    print(f"共同打分票：{len(common_all)}（A 独有 {len(set(ra) - set(rb))}，"
          f"B 独有 {len(set(rb) - set(ra))}）")

    inter = set(ta) & set(tb)
    same_pos = sum(1 for x, y in zip(ta, tb) if x == y)
    print(f"\nTop{args.topk} 重合：{len(inter)}/{args.topk}"
          f"（同名次 {same_pos}，换血 {args.topk - len(inter)}）")
    print(f"A 独入头K：{sorted(set(ta) - set(tb))}")
    print(f"B 独入头K：{sorted(set(tb) - set(ta))}")

    if len(common_all) >= 3:
        try:
            from scipy.stats import spearmanr
            rho, p = spearmanr([ra[c]["score_raw"] for c in common_all],
                               [rb[c]["score_raw"] for c in common_all])
            print(f"共同票分数 Spearman：rho={rho:.3f} (p={p:.1e})")
        except ImportError:
            print("（无 scipy，跳过 Spearman）")

    up = down = flat = 0
    shifts = []
    for c in common_all:
        d = ra[c]["rank"] - rb[c]["rank"]
        shifts.append(d)
        up += d > 0
        down += d < 0
        flat += d == 0
    if shifts:
        print(f"名次位移（共同票，正=B更靠前）：升 {up} / 降 {down} / 平 {flat}，"
              f"中位 {sorted(shifts)[len(shifts) // 2]}")

    print(f"\n{'名次':>4} | {'A ' + A['run_id']:<28} | {'B ' + B['run_id']}")
    for i in range(args.topk):
        ca = ta[i] if i < len(ta) else "-"
        cb = tb[i] if i < len(tb) else "-"
        sa = f"{ca}({ra[ca]['score_raw']:.4f})" if ca in ra else ca
        sb = f"{cb}({rb[cb]['score_raw']:.4f})" if cb in rb else cb
        mark = " " if ca == cb else "*"
        print(f"{i + 1:>4} | {sa:<28} | {sb} {mark}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
