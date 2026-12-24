"""scripts/qlib_fundflow_overlay_ab.py — 资金流 overlay AB：主力净流入过滤对头部榜有没有增量。

为什么不是特征（2026-11-03）：fund_flow 日频数据只有 2026-02-02 起（179 天），训练窗
2016 起会整列 NaN——进模型没戏。能做的是**模型后置 overlay**：头部 K 名里剔除「当日主力
净流出」的票，用回测量化增量，加了才上线。

方法：
- 事件口径与 dip 臂一字不差：`rule_event_rows` 同款闸门（T 涨≥5% ∩ T+1 低开买）+ `rule_exit`
  T+1 结算（收盘>买价卖 / −5% 止损 / 上限 10 根，first_sell=1），成本 0.002。
- 分数直接读 `pred_batchH_r2.parquet`（重训产物，T+1 口径标签训出的模型）。
- overlay 变体：不过滤（基线）/ 剔除主力净流出 / 剔除主力占比为负；净流出但缺数的票不剔
  （fund_flow 当日没抓到 ≠ 流出）。

用法：
  /usr/bin/python3 scripts/qlib_fundflow_overlay_ab.py \
      --pred data/qlib/pred_batchH_r2.parquet --beg 2026-02-02 --end 2026-10-16
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from stock_selector_qlib import dip_rule                      # noqa: E402
from stock_selector_qlib import serving                       # noqa: E402

COST = 0.002


def load_fundflow(beg: str, end: str) -> pd.DataFrame:
    """按日读 fund_flow/daily，返回 index=(date, code6) 的主力净流入/占比表。"""
    root = REPO / "data" / "fund_flow" / "daily"
    frames = []
    for f in sorted(root.glob("*.parquet")):
        day = f.stem
        if not (beg <= day <= end):
            continue
        df = pd.read_parquet(f, columns=["trade_date", "code", "main_net_inflow", "main_ratio", "valid"])
        df = df[df["valid"] == True]  # noqa: E712
        frames.append(df)
    if not frames:
        raise SystemExit(f"{root} 在 {beg}~{end} 没有文件")
    out = pd.concat(frames, ignore_index=True)
    out["date"] = pd.to_datetime(out["trade_date"]).dt.normalize()
    return out.set_index(["date", "code"])[["main_net_inflow", "main_ratio"]]


def to_code6(instrument: str) -> str:
    return str(instrument)[2:]


def resolve(pred: pd.DataFrame, ff: pd.DataFrame) -> pd.DataFrame:
    """给每条事件挂上信号日 T 的主力净流入/占比（T 日 15:34 落盘，T+1 开盘买 ⇒ 无前视）。"""
    ev = pred.reset_index()
    ev["code"] = ev["instrument"].map(to_code6)
    ev = ev.merge(ff.reset_index().rename(columns={"date": "datetime"}),
                  on=["datetime", "code"], how="left")
    return ev


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pred", default=str(REPO / "data/qlib/pred_batchH_r2.parquet"))
    ap.add_argument("--beg", default="2026-02-02")
    ap.add_argument("--end", default="2026-10-16")
    ap.add_argument("--topk", type=int, nargs="+", default=[3, 5, 10])
    args = ap.parse_args()

    serving.init_qlib()
    import qlib
    from qlib.data import D

    pred = pd.read_parquet(args.pred)
    pred = pred[(pred["datetime"] >= args.beg) & (pred["datetime"] <= args.end)]
    if pred.empty:
        raise SystemExit("pred 在窗口内为空")
    insts = sorted(pred["instrument"].unique())
    span = D.calendar(start_time=args.beg, end_time=args.end)
    print(f"[窗] {args.beg}→{args.end}，事件 {len(pred)} 条 / {len(insts)} 只")

    # 取每只票的行情窗（信号日前一日到 end+20 根，给 rule_exit 留出场空间）
    px = D.features(insts, ["$open", "$close", "$low"],
                    start_time=pd.Timestamp(args.beg) - pd.Timedelta(days=10),
                    end_time=pd.Timestamp(args.end) + pd.Timedelta(days=40))
    px = px.swaplevel().sort_index()          # (datetime, instrument)

    ff = load_fundflow(args.beg, args.end)
    ev = resolve(pred, ff)
    print(f"[资金流] 覆盖 {ev['main_net_inflow'].notna().sum()}/{len(ev)} 条事件")

    # 事件闸门与 dip 臂同款：T 涨≥5%（T 收/T-1 收−1）∩ T+1 低开（T+1 开 < T 收）
    px_close = px["$close"].unstack("instrument")
    px_open = px["$open"].unstack("instrument")
    chg = px_close.pct_change()
    rows = []
    for _, r in ev.iterrows():
        day, inst = r["datetime"], r["instrument"]
        try:
            c_t = px_close.at[day, inst]
            c_prev = px_close.shift(1).at[day, inst]
            o_next = px_open.shift(-1).at[day, inst]
        except KeyError:
            continue
        if any(pd.isna(v) for v in (c_t, c_prev, o_next)) or c_prev <= 0:
            continue
        if chg.at[day, inst] is None or pd.isna(chg.at[day, inst]):
            continue
        if c_t / c_prev - 1 < 0.05 or o_next >= c_t:
            continue
        # T+1 起的出场窗：买入日是 T+1（第 0 根），rule_exit 从第 1 根起判
        sub = px.xs(inst, level="instrument").loc[day:]
        sub = sub.iloc[1: dip_rule.MAX_HOLD + 1]
        if sub.empty or pd.isna(sub["$open"].iloc[0]):
            continue
        try:
            out = dip_rule.rule_exit(float(sub["$open"].iloc[0]),
                                     sub["$open"].to_numpy(), sub["$low"].to_numpy(),
                                     sub["$close"].to_numpy())
        except ValueError:
            continue
        if out["days"] < 0:
            continue
        ret = out["price"] / float(sub["$open"].iloc[0]) - 1 - COST
        rows.append({"datetime": day, "instrument": inst, "score": r["score"], "ret": ret,
                     "main_net_inflow": r["main_net_inflow"], "main_ratio": r["main_ratio"]})
    df = pd.DataFrame(rows)
    if df.empty:
        raise SystemExit("闸门后没有可结算事件")
    print(f"[事件] 闸门后可结算 {len(df)} 笔 / {df['datetime'].nunique()} 日")

    variants = {
        "基线（不过滤）": pd.Series(True, index=df.index),
        "剔除主力净流出": df["main_net_inflow"] >= 0,
        "剔除主力占比<0": df["main_ratio"] >= 0,
        "只留净流出（反向检验）": df["main_net_inflow"] < 0,
    }
    for k in args.topk:
        print(f"\n== 每日头 {k} 名（按 r2 分数）==")
        for name, keep in variants.items():
            sel = df[keep]
            top = (sel.sort_values(["datetime", "score"], ascending=[True, False])
                      .groupby("datetime").head(k))
            if top.empty:
                print(f"  {name:<14} 无样本")
                continue
            print(f"  {name:<14} n={len(top):>4} 日均 {top['datetime'].nunique():>3} "
                  f"均值净 {top['ret'].mean() * 100:+.3f}% "
                  f"胜率 {(top['ret'] > 0).mean() * 100:.1f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
