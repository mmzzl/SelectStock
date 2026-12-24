"""前瞻收益臂：用「T+1 开盘买 → 持有 h 日收盘卖」的横截面排名当训练标签。

2026-11-20 用户「不用管这个标签，这个标签感觉就是错的」⇒ 彻底换掉 r1 那条
「明开买→收盘涨卖/跌5%止损」的路径依赖标签。新标签的合规性与口径：

  事件 = 信号日 T 涨幅 ≥ min_chg ∩ T+1 开盘 < T 收盘（低开买，和 r1 人群一致）
  标签 = close[T+h] / open[T+1] − 1，h ≥ 2（A 股 T+1：T+1 买、最早 T+2 卖；h=5 默认）
  训练目标 = 当日横截面分位排名（0~1），不是绝对收益 ⇒ 模型学的是「今天这批上涨票里谁更强」，
             与线上按分数取 Top1/Top3 的用法、以及入场质量层的归因口径完全一致。

为什么用横截面排名而不是绝对收益：绝对收益被当天大盘涨跌主导（牛熊把所有票一起抬/砸），
模型会去学择时而不是选股；排名把大盘因子消掉，只留下「同日相对强弱」。

切分（训到最新、留干净验收集）：
  train ≤ --valid-beg-1（默认 ≤2026-08-19）
  valid [valid-beg, test-beg)（默认 2026-08-20~09-19，仅早停用）
  test  ≥ test-beg（默认 2026-09-20~11-19，全程不参与训练/早停的干净样本外）

用法：
    python3 -u scripts/qlib_fwd_train.py --out-name batchFwd_h5
    python3 -u scripts/qlib_fwd_train.py --horizon 2 --out-name batchFwd_h2
池、特征、归一化、超参与 r1/G_evt 逐位相同，读数可直接同尺对照。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

QLIB_DIR = Path("/data/work/qlib_data/cn")
OUT_DIR = REPO / "data" / "qlib"
CHUNK = 60
SEED = 42
COST = 0.0005 + 0.0015        # 与 backtest / 其它臂同源，双边 0.20%
PARAMS = {
    "objective": "regression",
    "metric": "rmse",
    "learning_rate": 0.03,
    "num_leaves": 15,
    "max_depth": 4,
    "min_data_in_leaf": 200,
    "feature_fraction": 0.5,
    "bagging_fraction": 0.8,
    "bagging_freq": 5,
    "lambda_l2": 20.0,
    "seed": SEED,
    "verbose": -1,
}


def load_pool(name: str) -> list[str]:
    out: list[str] = []
    for line in (QLIB_DIR / "instruments" / name).read_text(encoding="utf-8").splitlines():
        sym = line.split("\t")[0].strip().upper()
        if sym and sym not in out:
            out.append(sym)
    return out


def build_events(pool, beg, end, min_chg, max_gap, horizon):
    """逐批取因子超集 + 日线 ⇒ 事件行。标签=fwd_h 当日横截面分位，绝对收益另存供读数。"""
    from qlib.data import D

    from qlib_run import LABEL
    from stock_selector_qlib.alpha_style import Alpha158Full
    from stock_selector_qlib.dip_rule import rule_event_rows

    xs: list[pd.DataFrame] = []
    raws: list[pd.DataFrame] = []
    for start in range(0, len(pool), CHUNK):
        batch = pool[start:start + CHUNK]
        t0 = time.time()
        handler = Alpha158Full(
            instruments=batch, start_time=beg, end_time=end,
            fit_start_time=beg, fit_end_time=end, label=[LABEL],
            infer_processors=[], learn_processors=[],
        )
        feat = handler.fetch(col_set="feature")
        px = D.features(batch, ["$close", "$open", "$low"], start_time=beg, end_time=end)
        px = px.rename(columns={"$close": "close", "$open": "open", "$low": "low"})
        ev = rule_event_rows(px, min_chg=min_chg, max_gap=max_gap)
        n_ev = len(ev)
        if n_ev:
            # 用同一份日线算 fwd_h：T+1 开盘买、T+h 收盘卖（h≥2 合规）。
            # px 索引是 (instrument, datetime)；先在这个层序上按 instrument 分组 shift，
            # 再把结果 swaplevel 成 (datetime, instrument) 对齐 ev。
            closes = px["close"].sort_index()
            opens = px["open"].sort_index()
            entry_o = opens.groupby(level="instrument").shift(-1)     # open[T+1]
            exit_c = closes.groupby(level="instrument").shift(-horizon)  # close[T+h]
            entry = entry_o.swaplevel().sort_index()
            exitc = exit_c.swaplevel().sort_index()
            # ev 索引是 (datetime=T, instrument)，对齐
            idx = ev.index
            fwd = (exitc.reindex(idx).to_numpy() / entry.reindex(idx).to_numpy()) - 1.0
            ev = ev.copy()
            ev["fwd_raw"] = fwd
            keep = ev.index.intersection(feat.index)
            keep = ev.loc[keep].dropna(subset=["fwd_raw"]).index
            xs.append(feat.loc[keep].astype("float32"))
            raws.append(ev.loc[keep])
            del ev, feat
        print(f"  [{start + len(batch)}/{len(pool)}] 事件 {n_ev} 笔，{time.time() - t0:.0f}s",
              flush=True)
    X = pd.concat(xs).sort_index()
    y = pd.concat(raws).sort_index()
    assert (X.index == y.index).all(), "特征与事件行对齐失败"
    # 当日横截面分位排名（事件池内），并列用平均名次；0~1，越高越强
    y["label"] = y.groupby(level="datetime")["fwd_raw"].rank(pct=True).astype("float32")
    return X, y


def head_readout(y, score, beg, end) -> dict:
    """区间内按分数在「同日事件」里排头部，比的是真实 fwd_raw（不是排名标签）。"""
    d = y.index.get_level_values("datetime")
    sel = y[(d >= beg) & (d < end)].assign(score=score[(d >= beg) & (d < end)])
    if not len(sel):
        return {}
    base = sel.groupby(level="datetime")["fwd_raw"].mean()
    out = {"n": int(len(sel)), "days": int(sel.index.get_level_values("datetime").nunique())}
    for n in (3, 5, 10, 20):
        head = sel.groupby(level="datetime", sort=False).apply(
            lambda g: g.nlargest(min(n, len(g)), "score")["fwd_raw"].mean(), include_groups=False)
        diff = (head - base).dropna()
        t = float(diff.mean() / (diff.std(ddof=1) / np.sqrt(len(diff)))) if len(diff) > 2 else float("nan")
        out[f"head{n}"] = {"gross": float(head.mean()), "net": float(head.mean() - COST),
                           "paired_pp": float(diff.mean() * 100), "t": t}
    out["base"] = {"gross": float(sel["fwd_raw"].mean()), "net": float(sel["fwd_raw"].mean() - COST)}
    return out


def show(tag, ro):
    if not ro:
        print(f"[{tag}] 区间内 0 笔事件")
        return
    print(f"[{tag}] {ro['n']} 笔 / {ro['days']} 日，全体均值 毛 {ro['base']['gross'] * 100:+.3f}% "
          f"净 {ro['base']['net'] * 100:+.3f}%")
    for n in (3, 5, 10, 20):
        h = ro[f"head{n}"]
        print(f"    头 {n:>2}：毛 {h['gross'] * 100:+.3f}% 净 {h['net'] * 100:+.3f}%，"
              f"同日配对 {h['paired_pp']:+.3f}pp t {h['t']:+.2f}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pool", default="liq900.txt")
    ap.add_argument("--beg", default="2016-01-01")
    ap.add_argument("--end", default="2026-11-19")
    ap.add_argument("--min-chg", type=float, default=0.05, help="信号日涨幅下界（+5% 人群闸门）")
    ap.add_argument("--max-gap", type=float, default=0.0, help="T+1 开盘相对 T 收的上界（低开买）")
    ap.add_argument("--horizon", type=int, default=5, help="T+1 开盘买后第几根收盘卖；≥2 合规")
    ap.add_argument("--valid-beg", default="2026-08-20", help="验证集起点（train 到前一天）")
    ap.add_argument("--test-beg", default="2026-09-20", help="干净样本外起点")
    ap.add_argument("--out-name", default="batchFwd_h5")
    args = ap.parse_args()
    if args.horizon < 2:
        raise SystemExit("--horizon 必须 ≥2（A 股 T+1：T+1 买入最早 T+2 卖，当天卖违规）")

    import qlib
    qlib.init(provider_uri=str(QLIB_DIR), kernels=1)
    pool = load_pool(args.pool)
    print(f"[池] {args.pool} → {len(pool)} 只，窗口 {args.beg}→{args.end}，标签 "
          f"T+1开盘买→T+{args.horizon}收盘卖 的当日横截面排名，"
          f"闸门 涨≥{args.min_chg * 100:.1f}% ∩ 明开<{args.max_gap * 100:.1f}%", flush=True)

    t0 = time.time()
    X, y = build_events(pool, args.beg, args.end, args.min_chg, args.max_gap, args.horizon)
    d = y.index.get_level_values("datetime")
    print(f"[事件] 合计 {len(y)} 笔 / {d.nunique()} 日（{time.time() - t0:.0f}s），"
          f"fwd_h 均值 {y['fwd_raw'].mean() * 100:+.3f}%、胜率 {(y['fwd_raw'] > 0).mean() * 100:.1f}%",
          flush=True)

    import lightgbm as lgb
    vb, tb = pd.Timestamp(args.valid_beg), pd.Timestamp(args.test_beg)
    tr = d < vb
    va = (d >= vb) & (d < tb)
    te = d >= tb
    print(f"[切分] train {tr.sum()} / valid {va.sum()} / test {te.sum()} "
          f"(train≤{args.valid_beg}-1, valid→{args.test_beg}-1, test≥{args.test_beg})", flush=True)
    if min(tr.sum(), va.sum(), te.sum()) < 100:
        raise SystemExit("事件样本太薄，训练不成立")

    from qlib.data.dataset.processor import EPS
    center = np.nanmedian(X.loc[tr].to_numpy(dtype="float64"), axis=0)
    scale = np.nanmedian(np.abs(X.loc[tr].to_numpy(dtype="float64") - center), axis=0) + EPS
    scale *= 1.4826
    Xn = pd.DataFrame(np.clip((X.to_numpy(dtype="float64") - center) / scale, -3, 3),
                      index=X.index, columns=X.columns).fillna(0.0).astype("float32")

    dtr = lgb.Dataset(Xn[tr], y.loc[tr, "label"].to_numpy(), free_raw_data=False)
    dva = lgb.Dataset(Xn[va], y.loc[va, "label"].to_numpy(), reference=dtr, free_raw_data=False)
    booster = lgb.train(PARAMS, dtr, num_boost_round=2000, valid_sets=[dtr, dva],
                        callbacks=[lgb.early_stopping(100, verbose=False), lgb.log_evaluation(0)])
    iters = int(booster.best_iteration or 400)
    score = pd.Series(booster.predict(Xn, num_iteration=iters), index=Xn.index, name="score")
    print(f"[训练] iters={iters} valid_rmse={booster.best_score['valid_1']['rmse']:.5f}", flush=True)

    ro_test = head_readout(y, score, tb, pd.Timestamp("2099-01-01"))
    show(f"干净样本外 ≥{args.test_beg}", ro_test)
    ro_old = head_readout(y, score, pd.Timestamp("2024-01-01"), tb)
    show("历史段 2024→验收集前（仅对照，同模型）", ro_old)

    name = Path(args.out_name)
    pred = score.rename("score").reset_index()
    pred.columns = ["datetime", "instrument", "score"]
    pred.to_parquet(OUT_DIR / f"pred_{name}.parquet")

    from stock_selector_qlib import artifacts
    dest = artifacts.save(
        booster, list(X.columns), center, scale, pool,
        {"run_id": args.out_name,
         "label": f"fwd_rank(T+1开盘买→T+{args.horizon}收盘卖，当日横截面分位)",
         "rule_spec": {"min_chg": args.min_chg, "max_gap": args.max_gap,
                       "horizon": args.horizon, "cost": COST,
                       "label_kind": "fwd_rank"},
         "train_end": (vb - pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
         "valid_beg": args.valid_beg, "test_beg": args.test_beg,
         "readout": {"test_n": int(ro_test["n"]), "test_days": int(ro_test["days"]),
                     "head5": ro_test["head5"], "head10": ro_test["head10"],
                     "base": ro_test["base"]},
         "iters": iters, "n_events": int(len(y)),
         "exported_at": time.strftime("%Y-%m-%d %H:%M:%S")},
        dest=OUT_DIR / f"model_{name}")
    (OUT_DIR / f"run_{args.out_name}.json").write_text(json.dumps(
        {"run_id": args.out_name, "pool": args.pool, "window": [args.beg, args.end],
         "label": f"fwd_rank(h={args.horizon})",
         "rule_spec": {"min_chg": args.min_chg, "max_gap": args.max_gap,
                       "horizon": args.horizon, "cost": COST,
                       "label_kind": "fwd_rank"},
         "n": {"train": int(tr.sum()), "valid": int(va.sum()), "test": int(te.sum())},
         "iters": iters, "rmse_valid": float(booster.best_score["valid_1"]["rmse"]),
         "fwd_mean": float(y["fwd_raw"].mean()), "win_rate": float((y["fwd_raw"] > 0).mean()),
         "head_test": ro_test, "head_history": ro_old,
         "built_at": time.strftime("%Y-%m-%d %H:%M:%S")},
        ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"[产物] {dest} + pred_{name}.parquet + run_{args.out_name}.json", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
