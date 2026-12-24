"""卖出后接续买入的防漂移测试（2026-11-28 口径，真源 entry.reentry_after_sell）。

钉住：
 1. 按 rank 选第一只触及低吸的观察票；跳过刚卖出票 / 已买票 / 涨停 / 快照过期；
 2. 开关关闭、注入假规则时行为跟着变（证明没在代码里藏第二份口径）；
 3. build_reentry_order 字段自洽（供 run_round 复用同一套撮合）。
"""
from __future__ import annotations

import copy
import sys
from datetime import time as dtime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import paper_reentry as pr       # noqa: E402
from scripts import paper_book as pb          # noqa: E402


@pytest.fixture(scope="module")
def rules():
    return pb.active_rules()


def _q(price, *, low=None, high=None, volume=1000, limit_up=None, asks=None):
    low = price if low is None else low
    high = price if high is None else high
    lu = price * 1.1 if limit_up is None else limit_up
    return {"price": price, "low": low, "high": high, "volume": volume,
            "limit_up": lu, "limit_down": round(price * 0.9, 3),
            "asks": asks if asks is not None else [[price, 500]]}


def watch():
    return [
        {"code": "600001", "rank": 1, "limit_price": 10.00, "name": "一号"},
        {"code": "600002", "rank": 2, "limit_price": 20.00, "name": "二号"},
        {"code": "600003", "rank": 3, "limit_price": 30.00, "name": "三号"},
    ]


# ------------------------------------------------------------------ 选票
def test_picks_first_rank_touching_limit(rules):
    quotes = {"600001": _q(10.50), "600002": _q(19.50), "600003": _q(29.00)}
    c = pr.pick_reentry_candidate(watch(), quotes, rules,
                                  at=dtime(10, 30))
    assert c is not None and c["code"] == "600002"   # 一号没到低吸，二号到了
    assert abs(c["fill_price"] - 19.50) < 0.001


def test_skips_sold_bought_done_codes(rules):
    quotes = {"600001": _q(9.90), "600002": _q(19.80), "600003": _q(29.50)}
    c = pr.pick_reentry_candidate(watch(), quotes, rules,
                                  sold_today={"600001"}, bought_today={"600002"},
                                  at=dtime(10, 30))
    assert c is not None and c["code"] == "600003"   # 前两个被排除


def test_skips_sealed_limit_up_and_no_volume(rules):
    quotes = {
        "600001": _q(11.00, limit_up=11.00, asks=[[11.00, 0]]),  # 涨停封板
        "600002": _q(19.50, volume=0),                            # 无成交量
        "600003": _q(29.50),
    }
    c = pr.pick_reentry_candidate(watch(), quotes, rules, at=dtime(10, 30))
    assert c is not None and c["code"] == "600003"


def test_auction_pending_returns_none(rules):
    quotes = {"600001": _q(9.90)}
    assert pr.pick_reentry_candidate(watch(), quotes, rules,
                                     at=dtime(9, 20)) is None   # 集合竞价只挂单不判成交


def test_no_candidate_when_no_touch(rules):
    quotes = {"600001": _q(11.00), "600002": _q(21.00), "600003": _q(31.00)}
    assert pr.pick_reentry_candidate(watch(), quotes, rules,
                                     at=dtime(10, 30)) is None


# ------------------------------------------------------------------ 防漂移
def test_injected_fake_rules_toggle_behavior(rules):
    """注入假规则：关掉开关就必须不接；改排除/价格口径要跟着变。"""
    fake = copy.deepcopy(rules)
    fake["entry"]["reentry_after_sell"]["enabled"] = False
    quotes = {"600001": _q(9.90)}
    assert pr.pick_reentry_candidate(watch(), quotes, fake, at=dtime(10, 30)) is None

    # 打开但把 buy_dip 规则改掉，build_reentry_order 的 prev_close 应跟着变
    fake["entry"]["reentry_after_sell"]["enabled"] = True
    cand = pr.pick_reentry_candidate(watch(), quotes, fake, at=dtime(10, 30))
    assert cand is not None
    fake["entry"]["buy_dip"] = -0.05
    order = pr.build_reentry_order(cand, fake)
    assert abs(order["prev_close"] - 10.00 / 0.95) < 0.01
    assert order["buy_dip"] == -0.05


def test_regime_filter_default_off_passes(rules):
    ok, why = pr.regime_ok(rules, _q(10.0))
    assert ok is True and why == "regime_filter_disabled"


def test_build_reentry_order_validates(rules):
    with pytest.raises(ValueError):
        pr.build_reentry_order({"code": "BAD", "limit_price": 10}, rules)
    with pytest.raises(ValueError):
        pr.build_reentry_order({"code": "600001", "limit_price": 0}, rules)
    o = pr.build_reentry_order({"code": "600001", "limit_price": 9.80,
                                "name": "一号", "reason": "x"}, rules)
    assert o["reentry"] is True and o["code"] == "600001"
    assert abs(o["limit_price"] - 9.80) < 0.001
