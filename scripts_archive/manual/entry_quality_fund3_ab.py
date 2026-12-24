"""近 3 日主力净流入 AB：把 3 日累计 ratio 接进选股池，到底有没有增量。

用户 2026-12-02 指出：之前 AB 只用当日 main_ratio，没测 3 日累计。603358 在信号日
11-30 当日 -6.89%，但 11-26/27/30 三天合计净流出约 2.77 亿，区分度完全不同。
本脚本把 FF-1 的 ratio_3d 口径（Σmain_net_inflow ÷ Σamount，成交额加权，T/T-1/T-2
三天都要有 valid 行才计）接进质量层，做只读 AB。

口径同 entry_quality_fund_ab.py：
- pred_batchFwd_h5，2026-04-14~11-12，T 涨≥5%，T+1 开盘买持 5 日，成本 0.2%
- 变体：base / d1(当日加强软扣) / d3soft(3日软扣) / d3hard0(3日净流出剔除) /
  d3hard3(3日 ratio<-3% 剔除)；缺 3 日数据的票不罚不剔，口径对齐缺数放行。

用法：/usr/bin/python3 scripts_archive/manual/entry_quality_fund3_ab.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from stock_selector_qlib import entry_quality as eq  # noqa: E402

COST = 0.002
HOLD = 5

VARIANTS = {
    "base":    {"mode": "base"},
    "d1soft":  {"mode": "soft", "field": "r1", "of": -0.02, "of_full": -0.08,
                "ow": 1.0, "ip": 0.01, "ip_full": 0.05, "iw": 0.5},
    "d3soft":  {"mode": "soft", "field": "r3", "of": -0.02, "of_full": -0.08,
                "ow": 1.0, "ip": 0.01, "ip_full": 0.05, "iw": 0.5},
    "d3hard0": {"mode": "hard", "field": "r3", "threshold": 0.0},
    "d3hard3": {"mode": "hard", "field": "r3", "threshold": -0.03},
}


def load_fund(beg: str, end: str) -> tuple[pd.DataFrame, list[str]]:
    root = REPO / "data/fund_flow/daily"
    frames = []
    for f in sorted(root.glob("*.parquet")):
        if not (beg <= f.stem <= end):
            continue
        d = pd.read_parquet(f, columns=["code", "trade_date", "main_net_inflow",
                                        "amount", "main_ratio", "valid"])
        d = d[d["valid"].fillna(False).astype(bool)]
        frames.append(d)
    out = pd.concat(frames, ignore_index=True)
    out["date"] = pd.to_datetime(out["trade_date"]).dt.normalize()
    out["code"] = out["code"].astype(str).str.zfill(6)
    out = out.drop_duplicates(["date", "code"], keep="last")
    days = sorted(out["date"].unique())
    return out.set_index(["date", "code"]), days


def ratio3(code: str, day: pd.Timestamp, days: list[str],
           ff: pd.DataFrame, by_date: dict) -> float:
    """T/T-1/T-2 三天都要有 valid 行，Σ净额÷Σ成交额（成交额加权）。"""
    key_day = pd.Timestamp(day).normalize()
    pos = days.index(key_day) if key_day in days else -1
    if pos < 2:
        return np.nan
    # 用 date->frame 字典查，绕开 MultiIndex .at 在 Timestamp/str 组合上的 KeyError
    nets, amts = [], []
    for d in days[pos - 2:pos + 1]:
        frame = by_date.get(d)
        if frame is None or code not in frame.index:
            return np.nan
        row = frame.loc[code]
        net, amt = float(row["main_net_inflow"]), float(row["amount"])
        if not (np.isfinite(net) and np.isfinite(amt)):
            return np.nan
        nets.append(net)
        amts.append(amt)
    if sum(amts) <= 0:
        return np.nan
    return sum(nets) / sum(amts)


def penalty(ratio: float, cfg: dict) -> float:
    if not np.isfinite(ratio):
        return 0.0
    out = cfg["ow"] * eq._ramp(-ratio, -cfg["of"], -cfg["of_full"])
    inn = cfg["iw"] * eq._ramp(ratio, cfg["ip"], cfg["ip_full"])
    return out - inn


def summarize(name: str, rows: list[dict]) -> str:
    if not rows:
        return f"  {name:<9} 无样本"
    rets = np.array([r["ret"] for r in rows])
    daily = pd.DataFrame(rows).groupby("date")["ret"].mean()
    cum = (1 + daily).cumprod()
    mdd = float((cum / cum.cummax() - 1).min())
    return (f"  {name:<9} n={len(rows):>4} 日均 {len(daily):>3} "
            f"均值 {rets.mean()*100:+.3f}% 中位 {np.median(rets)*100:+.3f}% "
            f"胜率 {(rets > 0).mean()*100:5.1f}% 最大回撤 {mdd*100:6.2f}%")


def main() -> int:
    beg, end = "2026-04-14", "2026-11-12"
    pred = pd.read_parquet(REPO / "data/qlib/pred_batchFwd_h5.parquet")
    pred = pred[(pred["datetime"] >= beg) & (pred["datetime"] <= end)].copy()
    pred["code"] = pred["instrument"].astype(str).str[2:]
    ff, days = load_fund(beg, end)
    by_date = {d: g.reset_index(drop=True).set_index("code")
               for d, g in ff.reset_index().groupby("date")}
    print(f"[窗] {beg}→{end} pred {len(pred)} 条 / {pred['datetime'].nunique()} 日；"
          f"fund {len(ff)} 行 / {len(days)} 日", flush=True)

    cache: dict[str, pd.DataFrame | None] = {}
    picks = {name: {k: [] for k in (1, 3)} for name in VARIANTS}
    covered = 0
    r1_values, r3_values = [], []
    for day, grp in pred.groupby("datetime"):
        g = grp.copy()
        rs, r3s = [], []
        for code in g["code"]:
            c = str(code)
            fr = by_date.get(day)
            if fr is not None and c in fr.index:
                rs.append(float(fr.at[c, "main_ratio"]))
            else:
                rs.append(np.nan)
            r3s.append(ratio3(c, day, days, ff, by_date))
        g["r1"], g["r3"] = rs, r3s
        r1_values.extend([x for x in rs if np.isfinite(x)])
        r3_values.extend([x for x in r3s if np.isfinite(x)])

        valid = []
        for _, r in g.iterrows():
            c = str(r["code"])
            if c not in cache:
                p = REPO / "data/stock_kline" / f"{c}.parquet"
                cache[c] = (pd.read_parquet(p, columns=["date", "open", "close", "pct"])
                            .assign(date=lambda x: pd.to_datetime(x["date"]).dt.normalize())
                            .set_index("date").sort_index()
                            if p.exists() else None)
            k = cache[c]
            if k is None or day not in k.index:
                continue
            if not np.isfinite(float(k.at[day, "pct"])) or float(k.at[day, "pct"]) < 5:
                continue
            valid.append(r)
        if not valid:
            continue
        v = pd.DataFrame(valid).reset_index(drop=True)

        settled = {}
        for idx, r in v.iterrows():
            k = cache[str(r["code"])]
            pos = k.index.get_loc(day)
            if pos + 1 + HOLD >= len(k.index):
                continue
            buy = float(k.iloc[pos + 1]["open"])
            sell = float(k.iloc[pos + 1 + HOLD]["close"])
            if np.isfinite(buy) and np.isfinite(sell) and buy > 0:
                settled[idx] = sell / buy - 1 - COST
        if not settled:
            continue
        covered += 1
        scale = float(v["score"].std()) or 0.004

        for name, cfg in VARIANTS.items():
            df = v.copy()
            field = cfg.get("field", "r1")
            if cfg["mode"] == "hard":
                df = df[(df[field] >= cfg["threshold"]) | df[field].isna()]
            elif cfg["mode"] == "soft":
                adj = df["score"].astype(float).copy()
                for i, row in df.iterrows():
                    adj.at[i] = float(row["score"]) - penalty(float(row[field]), cfg) * scale
                df["score"] = adj
            df = df[df.index.isin(settled)]
            for k in (1, 3):
                for _, r in df.sort_values("score", ascending=False).head(k).iterrows():
                    picks[name][k].append({"date": str(day.date()), "code": str(r["code"]),
                                           "ret": settled[int(r.name)], "r1": float(r["r1"]),
                                           "r3": float(r["r3"])})

    print(f"[覆盖] r1 {len(r1_values)} 格 / r3 {len(r3_values)} 格；"
          f"可结算信号日 {covered}\n")
    for k in (1, 3):
        print(f"== 每日头部 {k} 名 ==")
        for name in VARIANTS:
            print(summarize(name, picks[name][k]))
        print()

    # 分段
    for k in (1,):
        for seg, lo, hi in [("4-8月", "2026-04-14", "2026-08-31"),
                            ("9-11月", "2026-09-01", "2026-11-12")]:
            print(f"== Top{k} {seg} ==")
            for name in VARIANTS:
                sub = [r for r in picks[name][k] if lo <= r["date"] <= hi]
                print(summarize(name, sub))
            print()

    out = Path("/tmp/fund3_ab_detail.csv")
    rows = [{"variant": name, "topk": k, **r} for name, by in picks.items()
            for k, items in by.items() for r in items]
    pd.DataFrame(rows).to_csv(out, index=False)
    print(f"明细：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
