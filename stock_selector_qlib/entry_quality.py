"""入场质量层：模型打完分之后，先把「涨到头」的票拦下来，再按调整分重排。

为什么有这一层（2026-11-20 用户「选出的股票有时有问题，有的都上涨到头了，
很容易接盘后大跌；新闻和资金流用不上，感觉完全瞎蒙」）：

线上模型 batchH_r1 只在「信号日涨幅 ≥ +5%」的人群里打分，闸门本身就是在追涨；
旧的两条护栏只管「妖痕高位阴跌」和「薄流动」，没有任何常规的「位置过热」判据。
历史归因（pred_batchH_r1 2024-01 起、T+1 开盘买持有 5 日，约 1,900 个 Top3 信号）：

  RSI14 > 85        命中组 -1.8% / 坏率 49%   vs   保留组 +0.4% / 28%
  20 日涨幅 > 35%   命中组 -0.1% / 坏率 37%   vs   保留组 +0.4% / 27%
  bias20 > 15%      坏率 34%                  vs   27%
  pos60 > 0.98      坏率 33%                  vs   27%
  上影线 > 8%       命中组 +0.5% / 坏率 28%   vs   保留组 -0.6% / 32%  ← 反向，不能拦

所以这里只做数据支持的事：RSI 极端高硬拦；20 日涨幅、MA20 乖离、60 日位置按
渐进扣分；主力资金净流出扣分、净流入加分；T-1 晚间新闻里的明确利空硬拦。
上影线、放量不拦——前者是反向指标，后者命中组的收益反而更好。

2026-11-20 第二轮：当日涨幅本身也进软扣（9% 起、9.9% 扣满，权重 1.0 个 score 标准差）。
依据（同一份 pred 2024 起、T+1 开盘买持 5 日，按区间内按分数取 Top1）：

  5-7%  +0.52% / 7-9%  +1.11% / 9-9.9%  +0.26% / ≥9.9%  +0.04%、坏率 33%

现状选出的 Top1 里 ≥9.9% 那批是 -0.72% / 坏率 37%，是「涨到头接盘」的主要来源。
回测叠加本层后：Top1 +0.41% → +0.69%，Top3 坏率 27.1% → 26.0%。
**不做硬顶**：直接剔除 ≥9.9% 虽让全样本 Top1 到 +0.70%，但 2026 年从 -0.13%
退化到 -0.22%——涨停票有惯性，硬砍在近期误伤，所以用软扣不用硬顶。

口径约束：
- 一切只读「信号日及以前」的数据。新闻 T 日 22:00 才落，17:30 选股只能用 T-1 那批。
- 资金流 T 日 16:30 采集，17:30 通常已落盘；当天分区缺失就只走行情质量，不报错。
- 数据缺失一律「不罚不拦」，只在 stats 里计数——不能在行情断供时把榜清空。
"""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]

# ---------------------------------------------------------------------------
# 硬拦：命中即出局（只留数据最支持的两条 + 新闻明确利空）
# ---------------------------------------------------------------------------
RSI_HARD = 85.0          # RSI14 > 85：归因里最干净的坏票信号（-1.8% / 49% 坏率）
LU_HARD = False          # 涨停当天不拦：归因里涨停组与其余无差别，交易层已有 limit_up_veto

# ---------------------------------------------------------------------------
# 软扣：每项 0~1，按当日模型分数的横截面标准差缩放后从分数里减
# ---------------------------------------------------------------------------
RSI_SOFT_FROM, RSI_SOFT_TO = 70.0, 90.0       # 0 at 70, 1 at 90
RET20_FROM, RET20_TO = 0.15, 0.40             # 20 日涨幅 15%→40%
BIAS20_FROM, BIAS20_TO = 0.08, 0.22           # 收盘对 MA20 乖离 8%→22%
POS60_FROM, POS60_TO = 0.90, 1.00             # 60 日高低分位 0.90→1.00
W_RSI, W_RET20, W_BIAS20, W_POS60 = 0.55, 0.60, 0.50, 0.40
# 资金流：主力净额/成交额。现行（默认）：净流出 ≥15% 满扣，净流入 ≥5% 满奖。
MAIN_OUTFLOW_FROM, MAIN_OUTFLOW_FULL = -0.05, -0.15
MAIN_INFLOW_FROM, MAIN_INFLOW_FULL = 0.02, 0.08
W_MAIN_OUTFLOW, W_MAIN_INFLOW = 0.45, 0.30

# 加强版（2026-12-02 用户要求做的 AB 变体，默认关）：流出 2% 起扣、8% 满扣，
# 权重翻倍到 1.0；流入 1% 起奖、5% 满奖，权重 0.5。
# AB 结论：全窗 Top1 +0.68%→+0.12%，9-11 月 +0.196%→-1.244%，与 FF-1
# 「留出段反号」一致 ⇒ **不默认开启**。保留开关供复现/实验，不写死进真源。
FUND_STRONG_OUTFLOW_FROM, FUND_STRONG_OUTFLOW_FULL = -0.02, -0.08
FUND_STRONG_INFLOW_FROM, FUND_STRONG_INFLOW_FULL = 0.01, 0.05
W_FUND_STRONG_OUTFLOW, W_FUND_STRONG_INFLOW = 1.00, 0.50

# 3 日资金流排序因子（2026-12-02 用户要求：让流入/流出真正改变排名，而不是只剔除）。
# 与当日加强版同参数，但作用在 T/T-1/T-2 累计 ratio 上，作为 soft_penalty 的 main3 分项。
# AB（entry_quality_fund3_ab.py 的 d3soft）：全窗 Top1 -0.09%、9-11 月 -1.60%，比基线差 ⇒
# 同样**默认关**，只作可开关实验项，不写死进真源。
FUND3_RANK_OUTFLOW_FROM, FUND3_RANK_OUTFLOW_FULL = -0.02, -0.08
FUND3_RANK_INFLOW_FROM, FUND3_RANK_INFLOW_FULL = 0.01, 0.05
W_FUND3_RANK_OUTFLOW, W_FUND3_RANK_INFLOW = 1.00, 0.50


def fund3_rank_enabled() -> bool:
    """3 日资金流排序因子开关，默认关（历史 AB 不支持默认开启）。"""
    return os.environ.get("QLIB_FUND3_RANK", "off").strip().lower() not in (
        "off", "0", "false", "no")

# 当日涨幅软扣：9% 起、9.9%（涨停附近）扣满。单位是百分数（kline 的 pct 列）。
# 7-9% 是甜区不扣；≥9.9% 命中组 Top1 +0.04%/坏率 33%，是接盘主要来源。
PCT_FROM, PCT_TO, W_PCT = 9.0, 9.9, 1.0

# 新闻：T-1 那批里 bearish 条目按代码命中；score ≤ 这个数算明确利空（score 是负分）
NEWS_BEARISH_SCORE = -4
NEWS_LOOKBACK = 3        # T-1 文件缺失时最多往前找几天（周末/采集失败）

# 面板取数：kline parquet 里这些列已经是当日收盘后算好的，直接用，不与 qlib 因子重算
KLINE_COLS = ("date", "close", "ma20", "pos60", "rsi14", "pct")
KLINE_TAIL = 25          # 算 20 日涨幅要多读几根


def pct_penalty_enabled() -> bool:
    """当日涨幅软扣可单独关（A/B 用）；关掉时其余质量项照旧。

    2026-11-20：换 fwd_rank 模型后默认关——那项扣分是基于旧 r1 分数归因出来的，
    新标签本身就在学当日相对强弱、已内含反追高，实测叠加后历史段收益反降
    （+0.92%→+0.80%）。要用随时 `QLIB_PCT_PENALTY=on` 打开。
    """
    return os.environ.get("QLIB_PCT_PENALTY", "off").strip().lower() not in (
        "off", "0", "false", "no")


def enabled() -> bool:
    return os.environ.get("QLIB_ENTRY_QUALITY", "on").strip().lower() not in (
        "off", "0", "false", "no")


def fund_strong() -> bool:
    """资金流加强软扣开关，默认关（AB 不支持默认开启，见上方注释）。"""
    return os.environ.get("QLIB_FUND_STRONG", "off").strip().lower() not in (
        "off", "0", "false", "no")


def _code(symbol: str) -> str:
    s = str(symbol)
    return s[2:] if len(s) >= 8 else s


def _ramp(value: float, lo: float, hi: float) -> float:
    """lo 以下 0、hi 以上 1、中间线性。NaN → 0（判不了就不罚）。"""
    if not np.isfinite(value) or hi <= lo:
        return 0.0
    return float(np.clip((value - lo) / (hi - lo), 0.0, 1.0))


def soft_penalty(rsi14: float, ret20: float, bias20: float, pos60: float,
                 main_ratio: float | None = None,
                 pct: float | None = None,
                 main3_ratio: float | None = None) -> tuple[float, dict[str, float]]:
    """无量纲扣分（正数=扣分，负数=奖励）。各分项单独返回，便于页面解释。"""
    parts = {
        "rsi": W_RSI * _ramp(rsi14, RSI_SOFT_FROM, RSI_SOFT_TO),
        "ret20": W_RET20 * _ramp(ret20, RET20_FROM, RET20_TO),
        "bias20": W_BIAS20 * _ramp(bias20, BIAS20_FROM, BIAS20_TO),
        "pos60": W_POS60 * _ramp(pos60, POS60_FROM, POS60_TO),
        "pct": (W_PCT * _ramp(pct, PCT_FROM, PCT_TO)
                if pct is not None and pct_penalty_enabled() else 0.0),
        "main3": (W_FUND3_RANK_OUTFLOW * _ramp(-main3_ratio,
                                               -FUND3_RANK_OUTFLOW_FROM,
                                               -FUND3_RANK_OUTFLOW_FULL)
                  - W_FUND3_RANK_INFLOW * _ramp(main3_ratio,
                                                FUND3_RANK_INFLOW_FROM,
                                                FUND3_RANK_INFLOW_FULL)
                  if main3_ratio is not None and np.isfinite(main3_ratio)
                  and fund3_rank_enabled() else 0.0),
    }
    if main_ratio is not None and np.isfinite(main_ratio):
        if fund_strong():
            of_from, of_full, of_w = (-FUND_STRONG_OUTFLOW_FROM,
                                      -FUND_STRONG_OUTFLOW_FULL,
                                      W_FUND_STRONG_OUTFLOW)
            in_from, in_full, in_w = (FUND_STRONG_INFLOW_FROM,
                                      FUND_STRONG_INFLOW_FULL,
                                      W_FUND_STRONG_INFLOW)
        else:
            of_from, of_full, of_w = (-MAIN_OUTFLOW_FROM, -MAIN_OUTFLOW_FULL,
                                      W_MAIN_OUTFLOW)
            in_from, in_full, in_w = (MAIN_INFLOW_FROM, MAIN_INFLOW_FULL,
                                      W_MAIN_INFLOW)
        parts["main"] = (of_w * _ramp(-main_ratio, of_from, of_full)
                         - in_w * _ramp(main_ratio, in_from, in_full))
    else:
        parts["main"] = 0.0
    return sum(parts.values()), parts


def kline_features(date: str, symbols: list[str], repo: Path = REPO) -> pd.DataFrame:
    """从本地日线读信号日特征。index=代码，缺文件/缺那天的行直接不出现在结果里。"""
    rows: list[dict] = []
    for sym in symbols:
        code = _code(sym)
        path = Path(repo) / "data" / "stock_kline" / f"{code}.parquet"
        if not path.exists():
            continue
        try:
            d = pd.read_parquet(path, columns=list(KLINE_COLS))
        except Exception:  # noqa: BLE001 - 单个文件坏掉不该拖垮整张榜
            continue
        d = d[d["date"].astype(str).str[:10] == date]
        if d.empty:
            continue
        last = d.iloc[-1]
        close = float(last["close"])
        hist = d["close"].astype(float).tail(KLINE_TAIL + 1)
        ret20 = (close / float(hist.iloc[-21]) - 1.0) if len(hist) >= 21 else float("nan")
        rows.append({
            "code": code,
            "rsi14": float(last["rsi14"]),
            "ret20": ret20,
            "bias20": (close / float(last["ma20"]) - 1.0
                       if np.isfinite(float(last["ma20"])) and float(last["ma20"]) > 0 else float("nan")),
            "pos60": float(last["pos60"]),
            "pct": float(last["pct"]),
        })
    return pd.DataFrame(rows).set_index("code") if rows else pd.DataFrame(
        columns=["rsi14", "ret20", "bias20", "pos60", "pct"])


def fund_flow_ratios(date: str, symbols: list[str], repo: Path = REPO) -> pd.Series:
    """当日主力净额占成交额比。 index=代码；当天文件缺失返回空 Series（不罚不奖）。"""
    path = Path(repo) / "data" / "fund_flow" / "daily" / f"{date}.parquet"
    if not path.exists():
        return pd.Series(dtype="float64")
    try:
        d = pd.read_parquet(path, columns=["code", "main_ratio", "valid"])
    except Exception:  # noqa: BLE001
        return pd.Series(dtype="float64")
    d = d[d["valid"].fillna(False).astype(bool)] if "valid" in d else d
    return pd.to_numeric(d["main_ratio"], errors="coerce").groupby(
        d["code"].astype(str).str.zfill(6)).first()


def fund_flow_3d_ratios(date: str, symbols: list[str], repo: Path = REPO) -> pd.Series:
    """近 3 个交易日主力净额累计 / 成交额累计（成交额加权，FF-1 §八 ratio_3d 口径）。

    index=代码。三天里任一天缺分区/缺该票/valid=False ⇒ 该票不出现在结果里
    （缺数不放行也不罚，跟当日资金流一致）。这样 T 日 16:30 落盘、T+1 开盘买，
    三天窗口只用到 T、T-1、T-2，无前视。
    """
    from datetime import timedelta

    root = Path(repo) / "data" / "fund_flow" / "daily"
    want = {_code(s) for s in symbols}
    day = pd.Timestamp(date).normalize()
    days = [day - timedelta(days=k) for k in range(3)]
    frames = []
    for d in days:
        p = root / f"{d.date().isoformat()}.parquet"
        if not p.exists():
            return pd.Series(dtype="float64")
        try:
            f = pd.read_parquet(p, columns=["code", "main_net_inflow", "amount", "valid"])
        except Exception:  # noqa: BLE001
            return pd.Series(dtype="float64")
        f = f[f["valid"].fillna(False).astype(bool)]
        f["code"] = f["code"].astype(str).str.zfill(6)
        f = f[f["code"].isin(want)]
        frames.append(f.set_index("code"))
    if len(frames) != 3:
        return pd.Series(dtype="float64")
    net = sum(f["main_net_inflow"].reindex(sorted(want)) for f in frames)
    amt = sum(f["amount"].reindex(sorted(want)) for f in frames)
    ok = net.notna() & amt.notna() & (amt > 0)
    return (net / amt.where(amt > 0))[ok].dropna()


def fund3_pool_enabled() -> bool:
    """3 日主力净流出池闸，默认关（AB 4-8 月改善、9-11 月反号，见文档）。"""
    return os.environ.get("QLIB_FUND3_POOL", "off").strip().lower() not in (
        "off", "0", "false", "no")


FUND3_POOL_THRESHOLD = -0.03    # 3 日累计主力净额/成交额 < -3% ⇒ 不进池


def news_bearish_codes(date: str, symbols: list[str], repo: Path = REPO,
                       *, today_first: bool = True, found_date: list[str] | None = None) -> set[str]:
    """新闻明确利空的代码集合。只读 bearish 结构化字段，不碰利好。

    2026-11-20 起：优先读**当天**盘前快评（`news_flash.py` 在选股前跑）；当天没落盘才
    退回 T-1（旧行为）。`found_date` 回传实际读到的日期，供调用方判断是否要告警。
    """
    from datetime import datetime, timedelta

    want = {_code(s) for s in symbols}
    day = datetime.strptime(date, "%Y-%m-%d").date()
    offsets = range(0, NEWS_LOOKBACK + 1) if today_first else range(1, NEWS_LOOKBACK + 1)
    for back in offsets:
        d = (day - timedelta(days=back)).isoformat()
        path = Path(repo) / "data" / "news_analysis" / f"{d}.parquet"
        if not path.exists():
            continue
        try:
            frame = pd.read_parquet(path, columns=["bearish", "stock_hints"])
        except Exception:  # noqa: BLE001
            continue
        hits: set[str] = set()
        for raw in frame["bearish"]:
            if not isinstance(raw, (list, tuple, np.ndarray)):
                continue
            for item in raw:
                if not isinstance(item, dict):
                    continue
                if str(item.get("code", "")).strip() not in want:
                    continue
                try:
                    score = float(item.get("score", 0))
                except (TypeError, ValueError):
                    continue
                if score <= NEWS_BEARISH_SCORE:
                    hits.add(str(item["code"]).strip())
        if hits or back == 0:
            if found_date is not None:
                found_date.append(d)
            return hits
    if found_date is not None:
        found_date.append("")
    return set()


def apply_entry_quality(tail: pd.Series, date: str, repo: Path = REPO) -> tuple[pd.Series, dict]:
    """给当日模型分数（index=qlib symbol，降序）做质量调整并重排。

    返回 (调整后仍降序的分数, stats)。stats 里的 `quality_notes` 说明谁被拦、为什么。
    全被硬拦时退回原榜——宁可放一只高位票，也不能让当天没票可交易。
    """
    stats: dict = {"quality_off": False, "quality_vetoed": 0, "quality_notes": {},
                   "quality_missing": 0, "quality_news_lag": None, "quality_fund": 0,
                   "quality_fund3": 0, "quality_fund3_pool": False}
    if not enabled() or tail.empty:
        stats["quality_off"] = True
        return tail, stats

    symbols = [str(s) for s in tail.index]
    feat = kline_features(date, symbols, repo)
    flow = fund_flow_ratios(date, symbols, repo)
    flow3 = (fund_flow_3d_ratios(date, symbols, repo)
             if fund3_pool_enabled() or fund3_rank_enabled() else pd.Series(dtype="float64"))
    news_date: list[str] = []
    bearish = news_bearish_codes(date, symbols, repo, found_date=news_date)
    stats["quality_missing"] = max(0, len(symbols) - len(feat))
    stats["quality_fund"] = int(len(flow))
    stats["quality_fund3"] = int(len(flow3))
    stats["quality_fund3_pool"] = bool(fund3_pool_enabled())
    stats["quality_news_lag"] = len(bearish)
    stats["quality_news_date"] = news_date[0] if news_date else ""
    stats["quality_news_stale"] = bool(news_date and news_date[0] and news_date[0] != date)

    scale = float(tail.std()) or 0.004
    adjusted = tail.astype(float).copy()
    notes: dict[str, dict] = {}
    for sym in symbols:
        code = _code(sym)
        if code in bearish:
            notes[sym] = {"reason": "T-1新闻明确利空", "score": float(tail[sym])}
            continue
        if fund3_pool_enabled() and code in flow3.index and float(flow3[code]) < FUND3_POOL_THRESHOLD:
            notes[sym] = {"reason": f"3日主力净流出 {float(flow3[code])*100:.1f}%",
                          "score": float(tail[sym])}
            continue
        if code not in feat.index:
            continue
        row = feat.loc[code]
        rsi = float(row["rsi14"])
        if np.isfinite(rsi) and rsi > RSI_HARD:
            notes[sym] = {"reason": f"RSI14 {rsi:.0f} 过热", "score": float(tail[sym])}
            continue
        penalty, parts = soft_penalty(float(row["rsi14"]), float(row["ret20"]),
                                      float(row["bias20"]), float(row["pos60"]),
                                      float(flow.get(code, np.nan)) if code in flow.index else None,
                                      pct=float(row["pct"]),
                                      main3_ratio=(float(flow3[code]) if code in flow3.index else None))
        if penalty:
            adjusted[sym] = float(tail[sym]) - penalty * scale

    if len(notes) >= len(tail):
        stats["quality_vetoed"] = 0
        stats["quality_notes"] = {}
        stats["quality_all_vetoed"] = True
        return tail, stats

    kept = adjusted.drop(index=list(notes), errors="ignore")
    out = (kept.sort_index().sort_values(ascending=False, kind="mergesort"))
    stats["quality_vetoed"] = len(notes)
    stats["quality_notes"] = {str(k)[2:]: v for k, v in notes.items()}
    stats["quality_scale"] = round(scale, 6)
    return out, stats
