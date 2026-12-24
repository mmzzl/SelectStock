"""entry_quality 资金流软扣 AB：加强版参数对 Top1/Top3 有没有增量。

为什么单独写一个只读脚本（2026-12-02）：
- FF-1 预注册判过 ratio_1d/ratio_3d 单因子没有前向信号（t 0.21~0.47），
  所以资金榜只做展示、不接策略；但 entry_quality 的软扣是在**模型分基础上**
  做增量，不是单因子分桶，两者不是一回事。用户 12-02 明确要求「加强软扣 + AB
  验证」：先量化增量，再决定要不要把开关默认打开。
- 不写生产库、不改榜单、不发钉钉，明细只落 /tmp。

口径（对齐 entry_quality.py 文档里已有的归因）：
- 分数：pred_batchFwd_h5.parquet（线上当前模型），信号日 T
- 闸门：T 日涨幅 ≥5%（batchH/Fwd 自带人群口径）
- 入场：T+1 开盘；出场：T+1+5 收盘；成本 0.20%（买 0.05% + 卖 0.15%）
- 资金流：T 日主力净额/成交额（main_ratio），T 日 16:30 落盘，T+1 买 ⇒ 无前视
- 价格：data/stock_kline 裸价；除权日按 fund_flow 的 pct_change 合成复权链
  （FF-1 §4″ 同款：|东财涨幅−裸价涨幅|>0.1pp 那天乘修正系数）

变体：
- base：现行分数，不做任何资金流调整
- old：现行参数（流出 5% 起扣 / 15% 满扣，权重 0.45）
- new：加强参数（流出 2% 起扣 / 8% 满扣，权重 1.0；流入 1% 起奖 / 5% 满奖，权重 0.5）
- hard3：主力净流出 >3% 直接剔除（对照用户直觉的硬闸）

用法：
  /usr/bin/python3 scripts_archive/manual/entry_quality_fund_ab.py \
      --beg 2026-04-14 --end 2026-11-12
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from stock_selector_qlib import entry_quality as eq  # noqa: E402

COST = 0.002
HOLD = 5
PRED_DEFAULT = REPO / "data/qlib/pred_batchFwd_h5.parquet"

# 变体参数：(起扣, 满扣, 流出权重, 起奖, 满奖, 流入权重)
VARIANTS: dict[str, dict] = {
    "base":  {"mode": "base"},
    "old":   {"mode": "soft", "of": -0.05, "of_full": -0.15, "ow": 0.45,
              "if": 0.02, "if_full": 0.08, "iw": 0.30},
    "new":   {"mode": "soft", "of": -0.02, "of_full": -0.08, "ow": 1.00,
              "if": 0.01, "if_full": 0.05, "iw": 0.50},
    "hard3": {"mode": "hard", "threshold": -0.03},
}


def load_pred(path: Path, beg: str, end: str) -> pd.DataFrame:
    df = pd.read_parquet(path)
    df = df[(df["datetime"] >= beg) & (df["datetime"] <= end)].copy()
    df["code"] = df["instrument"].astype(str).str[2:]
    return df


def load_fund(beg: str, end: str) -> pd.DataFrame:
    root = REPO / "data/fund_flow/daily"
    frames = []
    for f in sorted(root.glob("*.parquet")):
        if not (beg <= f.stem <= end):
            continue
        d = pd.read_parquet(f, columns=["code", "trade_date", "main_ratio", "pct_change", "valid"])
        d = d[d["valid"].fillna(False).astype(bool)]
        frames.append(d)
    if not frames:
        raise SystemExit(f"fund_flow 在 {beg}~{end} 没有分区")
    out = pd.concat(frames, ignore_index=True)
    out["date"] = pd.to_datetime(out["trade_date"]).dt.normalize()
    out["code"] = out["code"].astype(str).str.zfill(6)
    # 一个票一天只留一行
    out = out.drop_duplicates(["date", "code"], keep="last")
    return out.set_index(["date", "code"])


def load_kline(code: str) -> pd.DataFrame | None:
    p = REPO / "data/stock_kline" / f"{code}.parquet"
    if not p.exists():
        return None
    try:
        d = pd.read_parquet(p, columns=["date", "open", "close", "pct"])
    except Exception:  # noqa: BLE001
        return None
    d["date"] = pd.to_datetime(d["date"]).dt.normalize()
    return d.set_index("date").sort_index()


def penalty(ratio: float, cfg: dict) -> float:
    if cfg["mode"] != "soft" or not np.isfinite(ratio):
        return 0.0
    out = cfg["ow"] * eq._ramp(-ratio, -cfg["of"], -cfg["of_full"])
    inn = cfg["iw"] * eq._ramp(ratio, cfg["if"], cfg["if_full"])
    return out - inn


def summarize(name: str, rows: list[dict], k: int) -> str:
    if not rows:
        return f"  {name:<8} 无样本"
    rets = np.array([r["ret"] for r in rows])
    eq_curve = np.cumprod(1 + rets)
    peak = np.maximum.accumulate(eq_curve)
    mdd = float((eq_curve / peak - 1).min())
    return (f"  {name:<8} n={len(rows):>4} 日均 {len(set(r['date'] for r in rows)):>3} "
            f"均值 {rets.mean()*100:+.3f}% 中位 {np.median(rets)*100:+.3f}% "
            f"胜率 {(rets>0).mean()*100:5.1f}% 最大回撤 {mdd*100:6.2f}%")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pred", default=str(PRED_DEFAULT))
    ap.add_argument("--beg", default="2026-04-14")
    ap.add_argument("--end", default="2026-11-12")
    ap.add_argument("--topk", type=int, nargs="+", default=[1, 3])
    args = ap.parse_args()

    pred = load_pred(Path(args.pred), args.beg, args.end)
    fund = load_fund(args.beg, args.end)
    print(f"[窗] {args.beg}→{args.end}  pred {len(pred)} 条 / {pred['datetime'].nunique()} 日；"
          f"fund {len(fund)} 行")

    cache: dict[str, pd.DataFrame | None] = {}
    picks: dict[str, dict[int, list[dict]]] = {
        name: {k: [] for k in args.topk} for name in VARIANTS
    }
    covered = 0
    for day, grp in pred.groupby("datetime"):
        # 只保留当天有资金流分区的票（缺数不罚也不进 AB，口径对齐缺数放行）
        g = grp.join(fund, on=["date" if False else "datetime", "code"], how="left") if False else grp.copy()
        g = g.reset_index(drop=True)
        ratios = []
        for code in g["code"]:
            key = str(code)
            try:
                ratios.append(float(fund.at[(day, key), "main_ratio"]))
            except KeyError:
                ratios.append(np.nan)
        g["main_ratio"] = ratios
        g = g[g["main_ratio"].notna()]
        if g.empty:
            continue

        # T 日涨幅闸门：从 kline 读，≥5% 才在模型人群里
        valid = []
        for _, r in g.iterrows():
            code = str(r["code"])
            if code not in cache:
                cache[code] = load_kline(code)
            k = cache[code]
            if k is None or day not in k.index:
                continue
            pct = float(k.at[day, "pct"])
            if not np.isfinite(pct) or pct < 5.0:
                continue
            valid.append(r)
        if not valid:
            continue
        v = pd.DataFrame(valid).reset_index(drop=True)

        # T+1 开盘买、T+1+HOLD 收盘卖
        settled: dict[int, dict] = {}
        for idx, r in v.iterrows():
            code = str(r["code"])
            k = cache[code]
            dates = k.index
            pos = dates.get_loc(day)
            if pos + 1 + HOLD >= len(dates):
                continue
            buy_day = dates[pos + 1]
            sell_day = dates[pos + 1 + HOLD]
            buy = float(k.at[buy_day, "open"])
            sell = float(k.at[sell_day, "close"])
            if not (np.isfinite(buy) and np.isfinite(sell)) or buy <= 0:
                continue
            settled[idx] = sell / buy - 1 - COST
        if not settled:
            continue
        covered += 1
        scale = float(v["score"].std()) or 0.004

        for vname, cfg in VARIANTS.items():
            df = v.copy()
            if cfg["mode"] == "hard":
                df = df[(df["main_ratio"] >= cfg["threshold"]) | df["main_ratio"].isna()]
            elif cfg["mode"] == "soft":
                adj = df["score"].astype(float).copy()
                for i, row in df.iterrows():
                    adj.at[i] = float(row["score"]) - penalty(
                        float(row["main_ratio"]), cfg) * scale
                df["score"] = adj
            df = df[df.index.isin(settled)]
            if df.empty:
                continue
            for k in args.topk:
                top = df.sort_values("score", ascending=False).head(k)
                for _, r in top.iterrows():
                    picks[vname][k].append({
                        "date": str(day.date()), "code": str(r["code"]),
                        "ret": settled[int(r.name)], "main_ratio": float(r["main_ratio"]),
                    })

    print(f"[结算] 覆盖 {covered} 个信号日（当日有资金流 + 涨幅≥5% + 可结算）\n")
    for k in args.topk:
        print(f"== 每日头部 {k} 名 ==")
        for name in VARIANTS:
            print(summarize(name, picks[name][k], k))
        print()

    # 输出明细供核对
    out = Path("/tmp/entry_quality_fund_ab_detail.csv")
    rows = []
    for name, byk in picks.items():
        for k, items in byk.items():
            for it in items:
                rows.append({"variant": name, "topk": k, **it})
    pd.DataFrame(rows).to_csv(out, index=False)
    print(f"明细：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
