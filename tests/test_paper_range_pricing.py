"""概率区间动态挂单的防漂移测试（2026-12-16 口径）。

钉住六件事：
  1. 分时序列解析（腾讯 minute/query 结构）/ 历史 5m 日聚合分位（纯函数，可注入）；
  2. 区间估计：分位价单调不降、钳在 [跌停,涨停]、受已见高低点约束、早盘宽尾盘收敛；
  3. 买入保守分位选价（P25 更低）+ max_dip_from_last 防接飞刀闸；注入假分位/假闸跟着变；
  4. 卖出分档 P90/P75/P50 由高到低、累计比例递增、整手股数；注入假档位跟着变；
  5. 重挂判定：15 分钟超时 / 价格移动超阈值才撤旧挂新，未到则保持；注入假阈值跟着变；
  6. refresh_buy_limit 写独立状态文件、绝不碰 state.json/book.jsonl（账本不变）。
"""
from __future__ import annotations

import copy
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import paper_range_pricing as rp              # noqa: E402
from scripts.paper_book import active_rules                # noqa: E402

DAY = "2026-12-16"
SYM = "sh601126"
QUOTE = {"prev_close": 29.61, "price": 29.91, "high": 30.33, "low": 28.37,
         "limit_up": 32.57, "limit_down": 26.65, "vol_ratio": 1.2,
         "outer_volume": 6000, "inner_volume": 4000, "avg_price": 29.5}
SERIES = [{"minute": "0930", "price": 29.0, "cum_volume": 100},
          {"minute": "0935", "price": 28.37, "cum_volume": 300},
          {"minute": "1000", "price": 30.33, "cum_volume": 600},
          {"minute": "1030", "price": 29.91, "cum_volume": 900}]


@pytest.fixture(scope="module")
def rules():
    return active_rules()


@pytest.fixture(scope="module")
def conf(rules):
    return rules["range_pricing"]


def test_parse_minute_series(conf):
    payload = {"data": {SYM: {"data": {"data": [
        "0930 29.00 100", "0935 28.37 300", "0931 bad 200", "0940 0.00 400"]}}}}
    got = rp.parse_minute_series(payload, SYM)
    assert got == [
        {"minute": "0930", "price": 29.0, "cum_volume": 100.0},
        {"minute": "0935", "price": 28.37, "cum_volume": 300.0},
    ]
    assert rp.parse_minute_series({}, SYM) == []
    assert rp.series_extremes(got) == {"high": 29.0, "low": 28.37, "last": 28.37}


def test_hist_range_quantiles_monotonic(rules, conf):
    bars = []
    for d in range(1, 11):
        day = f"2026-10-{d:02d}"
        bars += [
            {"date": f"{day} 09:35", "high": 30.0 + d, "low": 28.0 - d, "close": 29.0 + d},
            {"date": f"{day} 15:00", "high": 30.5 + d, "low": 28.5 - d, "close": 29.5 + d},
        ]
    h = rp.hist_range_quantiles(bars, conf)
    assert h["source"] == "hist_5m"
    assert h["n_days"] >= conf["interval"]["min_samples"]
    lows = [h["low_q"][k] for k in ("0.1", "0.25", "0.5", "0.75", "0.9")]
    highs = [h["high_q"][k] for k in ("0.1", "0.25", "0.5", "0.75", "0.9")]
    assert lows == sorted(lows) and all(x <= 0 for x in lows)
    assert highs == sorted(highs) and all(x >= 0 for x in highs)


def test_hist_range_fallback_when_empty(conf):
    h = rp.hist_range_quantiles([], conf)
    assert h["source"] == "fallback_amp"
    assert h["low_q"]["0.5"] < 0 < h["high_q"]["0.5"]


def test_estimate_range_clamped_and_monotonic(rules, conf):
    hist = rp.hist_range_quantiles([], conf)
    iv = rp.estimate_range(QUOTE, SERIES, hist, rules, elapsed=0.5)
    qs = [str(q) for q in conf["interval"]["quantiles"]]
    lows = [iv["low_px"][k] for k in qs]
    highs = [iv["high_px"][k] for k in qs]
    assert lows == sorted(lows)
    assert highs == sorted(highs)
    for p in lows + highs:
        assert QUOTE["limit_down"] <= p <= QUOTE["limit_up"]
    for p in lows:
        assert p <= QUOTE["price"]
    for p in highs:
        assert p >= QUOTE["price"]


def test_estimate_range_follows_elapsed(rules, conf):
    hist = rp.hist_range_quantiles([], conf)
    early = rp.estimate_range(QUOTE, SERIES, hist, rules, elapsed=0.1)
    late = rp.estimate_range(QUOTE, SERIES, hist, rules, elapsed=0.95)
    w_early = early["high_px"]["0.9"] - early["low_px"]["0.1"]
    w_late = late["high_px"]["0.9"] - late["low_px"]["0.1"]
    assert w_early >= w_late     # 尾盘区间收敛


def test_choose_bid_conservative_and_floor(rules, conf):
    iv = {"low_px": {"0.1": 27.0, "0.25": 27.69, "0.5": 28.13,
                     "0.75": 28.37, "0.9": 28.37}}
    bid = rp.choose_bid(iv, 29.91, rules)
    floor = 29.91 * (1 - conf["buy"]["max_dip_from_last"])
    assert bid == pytest.approx(max(27.69, round(floor, 2)))
    assert bid >= floor - 0.01


def test_choose_bid_follows_injected_quantile(rules):
    iv = {"low_px": {"0.1": 27.0, "0.25": 27.69, "0.5": 28.13,
                     "0.75": 28.37, "0.9": 28.37}}
    fake = copy.deepcopy(rules)
    fake["range_pricing"]["buy"]["quantile"] = 0.5
    fake["range_pricing"]["buy"]["max_dip_from_last"] = 0.20   # 抬高闸，让分位价生效
    assert rp.choose_bid(iv, 29.91, fake) == pytest.approx(28.13)


def test_build_ask_ladder(rules, conf):
    iv = {"high_px": {"0.9": 31.80, "0.75": 31.53, "0.5": 31.09}}
    ladder = rp.build_ask_ladder(iv, rules, 900, 0)
    assert [r["price"] for r in ladder] == [31.80, 31.53, 31.09]
    assert [r["target_cum_ratio"] for r in ladder] == [0.25, 0.5, 1.0]
    assert [r["sell_qty"] for r in ladder] == [200, 400, 900]
    assert all(isinstance(r["rung"], int) for r in ladder)


def test_build_ask_ladder_follows_injected(rules):
    iv = {"high_px": {"0.8": 32.0, "0.6": 31.5}}
    fake = copy.deepcopy(rules)
    fake["range_pricing"]["sell"]["ladder_quantiles"] = [0.8, 0.6]
    fake["range_pricing"]["sell"]["ladder_cum_ratio"] = [0.5, 1.0]
    ladder = rp.build_ask_ladder(iv, fake, 900, 0)
    assert [r["price"] for r in ladder] == [32.0, 31.5]
    assert ladder[0]["sell_qty"] == 400


def test_should_rehang(rules, conf):
    now = datetime(2026, 12, 16, 10, 0, 0)
    timed = {"placed_at": (now - timedelta(minutes=conf["buy"]["rehang"]["timeout_minutes"] + 1)).isoformat(),
             "price": 28.5, "rehangs": 0}
    do, why = rp.should_rehang(timed, 28.6, now, rules)
    assert do and why.startswith("timeout")

    fresh = {"placed_at": now.isoformat(), "price": 28.5, "rehangs": 0}
    do, why = rp.should_rehang(fresh, 28.6, now, rules)
    assert not do

    big_jump = 28.5 * (1 + conf["buy"]["rehang"]["repricing_threshold_pct"] + 0.01)
    do, why = rp.should_rehang(fresh, round(big_jump, 2), now, rules)
    assert do and why.startswith("repriced")


def test_should_rehang_follows_injected_timeout(rules):
    now = datetime(2026, 12, 16, 10, 0, 0)
    fake = copy.deepcopy(rules)
    fake["range_pricing"]["buy"]["rehang"]["timeout_minutes"] = 60
    st = {"placed_at": (now - timedelta(minutes=20)).isoformat(), "price": 28.5, "rehangs": 0}
    do, why = rp.should_rehang(st, 28.5, now, fake)
    assert not do and why == "hold"


def test_resolve_bid_fallback(rules):
    iv = {"low_px": {"0.25": 27.69}}
    px, src = rp.resolve_bid_price(iv, 29.91, 29.02, rules)
    assert src == "range_p25" and px > 0
    px2, src2 = rp.resolve_bid_price({}, 29.91, 29.02, rules)
    assert src2 == "fallback_fixed" and px2 == 29.02


def test_no_ledger_write_in_pure_functions(tmp_path, rules):
    """纯函数不写任何账本文件（账本不动铁律）。"""
    state = ROOT / "data" / "paper_book" / "state.json"
    book = ROOT / "data" / "paper_book" / "book.jsonl"
    before = (state.read_bytes(), book.read_bytes())
    hist = rp.hist_range_quantiles([], rules["range_pricing"])
    iv = rp.estimate_range(QUOTE, SERIES, hist, rules, elapsed=0.5)
    rp.choose_bid(iv, QUOTE["price"], rules)
    rp.build_ask_ladder(iv, rules, 900, 0)
    assert (state.read_bytes(), book.read_bytes()) == before


def test_should_rehang_cap_enforced(rules, conf):
    """2027-01-02：重挂满 max_rehangs_per_day 次后必须冻结，超时/移动都不能再触发。"""
    now = datetime(2026, 12, 16, 10, 0, 0)
    cap = int(conf["buy"]["rehang"]["max_rehangs_per_day"])
    old_placed = (now - timedelta(minutes=conf["buy"]["rehang"]["timeout_minutes"] + 5)).isoformat()
    st = {"placed_at": old_placed, "price": 28.5, "rehangs": cap}
    do, why = rp.should_rehang(st, 30.0, now, rules)
    assert not do and why == "max_rehangs_reached"
    st2 = {"placed_at": now.isoformat(), "price": 28.5, "rehangs": cap}
    do2, why2 = rp.should_rehang(st2, 30.0, now, rules)
    assert not do2 and why2 == "max_rehangs_reached"
    # 注入更小的上限：第 2 次就冻结（证明读真源而不是写死 8）
    fake = copy.deepcopy(rules)
    fake["range_pricing"]["buy"]["rehang"]["max_rehangs_per_day"] = 2
    do3, why3 = rp.should_rehang({"placed_at": now.isoformat(), "price": 28.5, "rehangs": 1},
                                 30.0, now, fake)
    assert do3 and why3.startswith("repriced")
    do4, why4 = rp.should_rehang({"placed_at": now.isoformat(), "price": 28.5, "rehangs": 2},
                                 30.0, now, fake)
    assert not do4 and why4 == "max_rehangs_reached"


def test_breakeven_gate_and_fallback_breakeven(rules):
    """2027-01-02：止盈分支保本闸——现价 < 保本价不卖，注入假规则跟着变。"""
    fee = rules["cost"]["sell_total_pct"]
    cb = 28.024
    floor = rp.fallback_breakeven(cb, rules)
    assert floor == pytest.approx(cb / (1 - fee))
    h = {"cost_basis": cb, "entry": 28.01}
    ok, why = rp.breakeven_gate(27.70, h, rules)          # 603882 12-25 兜底价
    assert not ok and why.startswith("below_breakeven")
    ok2, _ = rp.breakeven_gate(floor + 0.01, h, rules)
    assert ok2
    fake = copy.deepcopy(rules)
    fake["range_pricing"]["sell"]["fallback"]["require_breakeven"] = False
    assert rp.breakeven_gate(27.70, h, fake)[0] is True
    fake2 = copy.deepcopy(rules)
    fake2["cost"]["sell_total_pct"] = 0.01
    assert rp.breakeven_gate(27.70, h, fake2)[1].startswith("below_breakeven")
    assert rp.fallback_breakeven(cb, fake2) == pytest.approx(cb / 0.99)
