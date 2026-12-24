"""入场质量层：反追高扣分、极端 RSI 硬拦、资金流、新闻利空、缺数放行。"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from stock_selector_qlib import entry_quality as eq


def test_ramp_is_clamped_and_nan_safe():
    assert eq._ramp(float("nan"), 0, 1) == 0.0
    assert eq._ramp(-1, 0, 1) == 0.0
    assert eq._ramp(2, 0, 1) == 1.0
    assert eq._ramp(0.5, 0, 1) == pytest.approx(0.5)


def test_soft_penalty_zero_when_cold_and_safe():
    score, parts = eq.soft_penalty(rsi14=50, ret20=0.05, bias20=0.03, pos60=0.5)
    assert score == 0.0
    assert all(v == 0.0 for v in parts.values())


def test_soft_penalty_rises_with_hot_position():
    cold, _ = eq.soft_penalty(60, 0.10, 0.05, 0.80)
    warm, _ = eq.soft_penalty(78, 0.28, 0.14, 0.95)
    hot, parts = eq.soft_penalty(85, 0.40, 0.22, 1.00)
    assert cold == 0.0          # 凉票一分不扣
    assert hot > warm > cold
    assert parts["ret20"] > 0 and parts["pos60"] > 0


def test_fund_flow_outflow_penalizes_inflow_rewards():
    out, parts = eq.soft_penalty(60, 0.10, 0.05, 0.80, main_ratio=-0.10)
    neutral, _ = eq.soft_penalty(60, 0.10, 0.05, 0.80, main_ratio=0.0)
    inn, _ = eq.soft_penalty(60, 0.10, 0.05, 0.80, main_ratio=0.08)
    assert out > neutral > inn
    assert parts["main"] > 0


def test_fund_strong_switch_defaults_off_and_bites_more(monkeypatch):
    """加强版资金流软扣默认关；打开后同样 -6.89% 净流出的扣分要明显变大。"""
    monkeypatch.delenv("QLIB_FUND_STRONG", raising=False)
    assert eq.fund_strong() is False
    base, bp = eq.soft_penalty(60, 0.10, 0.05, 0.80, main_ratio=-0.0689)
    assert bp["main"] == pytest.approx(eq.W_MAIN_OUTFLOW * 0.189, abs=1e-6)

    monkeypatch.setenv("QLIB_FUND_STRONG", "on")
    assert eq.fund_strong() is True
    strong, sp = eq.soft_penalty(60, 0.10, 0.05, 0.80, main_ratio=-0.0689)
    assert sp["main"] > bp["main"]
    # -6.89% 落在 2%→8% 之间的 (6.89-2)/(8-2)=0.815 处
    assert sp["main"] == pytest.approx(eq.W_FUND_STRONG_OUTFLOW * 0.815, abs=1e-6)
    assert strong > base
    monkeypatch.delenv("QLIB_FUND_STRONG", raising=False)


def test_fund3_pool_switch_defaults_off_and_vetoes_3d_outflow(monkeypatch, tmp_path):
    """3 日主力净流出池闸默认关；打开后 T/T-1/T-2 累计净流出 <-3% 的票剔除，缺数放行。"""
    monkeypatch.delenv("QLIB_FUND3_POOL", raising=False)
    assert eq.fund3_pool_enabled() is False

    from datetime import date as date_cls, timedelta
    fd = tmp_path / "data" / "fund_flow" / "daily"
    fd.mkdir(parents=True)
    day = date_cls(2026, 11, 30)
    for k in range(3):
        d = (day - timedelta(days=k)).isoformat()
        pd.DataFrame({
            "code": ["600001", "600002", "600003"],
            "main_net_inflow": [-1e7, 1e7, -1e7],
            "amount": [1e8, 1e8, 1e8],
            "valid": [True, True, True],
        }).to_parquet(fd / f"{d}.parquet", index=False)
    kd = tmp_path / "data" / "stock_kline"
    kd.mkdir(parents=True)

    def write(code, rsi):
        n = 30
        closes = np.linspace(10, 11, n)
        pd.DataFrame({
            "date": [(day - timedelta(days=n - 1 - i)).isoformat() for i in range(n)],
            "close": closes, "ma20": closes, "pos60": [0.5] * n,
            "rsi14": [rsi] * n, "pct": [6.0] * n,
        }).to_parquet(kd / f"{code}.parquet", index=False)

    for c in ("600001", "600002", "600003"):
        write(c, 50)
    tail = pd.Series({"SH600001": 0.010, "SH600002": 0.009, "SH600003": 0.008})

    off, stats_off = eq.apply_entry_quality(tail, "2026-11-30", repo=tmp_path)
    assert "SH600001" in off.index and stats_off["quality_fund3"] == 0
    assert stats_off["quality_fund3_pool"] is False

    monkeypatch.setenv("QLIB_FUND3_POOL", "on")
    out, stats = eq.apply_entry_quality(tail, "2026-11-30", repo=tmp_path)
    assert stats["quality_fund3"] == 3
    assert "SH600001" not in out.index       # 3 日 -10% 净流出，剔除
    assert "SH600003" not in out.index       # 同样 -10%
    assert "SH600002" in out.index           # 净流入，保留
    assert "3日主力净流出" in stats["quality_notes"]["600001"]["reason"]
    monkeypatch.delenv("QLIB_FUND3_POOL", raising=False)


def test_fund3_rank_switch_defaults_off_and_reorders(monkeypatch):
    """3 日资金流排序因子默认关；打开后净流入加分、净流出扣分，可改变排名。"""
    monkeypatch.delenv("QLIB_FUND3_RANK", raising=False)
    monkeypatch.delenv("QLIB_FUND3_POOL", raising=False)
    assert eq.fund3_rank_enabled() is False
    base, parts = eq.soft_penalty(60, 0.10, 0.05, 0.80, main3_ratio=-0.065)
    assert parts["main3"] == 0.0

    monkeypatch.setenv("QLIB_FUND3_RANK", "on")
    out, parts = eq.soft_penalty(60, 0.10, 0.05, 0.80, main3_ratio=-0.065)
    assert parts["main3"] == pytest.approx(eq.W_FUND3_RANK_OUTFLOW * 0.75, abs=1e-6)
    inn, parts_in = eq.soft_penalty(60, 0.10, 0.05, 0.80, main3_ratio=0.042)
    assert parts_in["main3"] == pytest.approx(-eq.W_FUND3_RANK_INFLOW * 0.8, abs=1e-6)
    assert inn < out                         # 净流入是奖励（负扣分）
    monkeypatch.delenv("QLIB_FUND3_RANK", raising=False)


def test_pct_penalty_only_bites_above_9(monkeypatch):
    """当日涨幅 9% 起软扣、9.9% 扣满；7-9% 甜区一分不扣；可单独关。"""
    monkeypatch.setenv("QLIB_PCT_PENALTY", "on")
    base, _ = eq.soft_penalty(60, 0.10, 0.05, 0.80, pct=7.5)
    assert base == 0.0                       # 甜区不扣
    warm, wp = eq.soft_penalty(60, 0.10, 0.05, 0.80, pct=9.5)
    hot, hp = eq.soft_penalty(60, 0.10, 0.05, 0.80, pct=10.0)
    assert 0 < warm < hot
    assert wp["pct"] > 0 and hp["pct"] > wp["pct"]
    monkeypatch.setenv("QLIB_PCT_PENALTY", "off")
    off, op = eq.soft_penalty(60, 0.10, 0.05, 0.80, pct=10.0)
    assert off == 0.0 and op["pct"] == 0.0   # 关掉后只剩其余冷票项（此处全为 0）


def test_apply_vetoes_extreme_rsi_and_reorders(monkeypatch, tmp_path):
    """RSI>85 硬拦；剩下的票按扣分后分数重排。"""
    monkeypatch.setenv("QLIB_ENTRY_QUALITY", "on")
    d = tmp_path / "data" / "stock_kline"
    d.mkdir(parents=True)

    def write(code, rsi, ret20, bias20, pos60):
        n = 30
        closes = np.linspace(10, 10 * (1 + ret20), n)
        pd.DataFrame({
            "date": [f"2026-11-{i + 1:02d}" for i in range(n)],
            "close": closes, "ma20": closes / (1 + bias20),
            "pos60": [pos60] * n, "rsi14": [rsi] * n, "pct": [6.0] * n,
        }).to_parquet(d / f"{code}.parquet", index=False)

    write("600001", 50, 0.05, 0.02, 0.5)   # 凉
    write("600002", 92, 0.50, 0.25, 1.0)   # 过热硬拦
    write("600003", 80, 0.38, 0.20, 0.99)  # 热，重扣

    tail = pd.Series({"SH600001": 0.010, "SH600002": 0.009, "SH600003": 0.008})
    out, stats = eq.apply_entry_quality(tail, "2026-11-30", repo=tmp_path)
    assert "SH600002" not in out.index
    assert stats["quality_vetoed"] == 1
    assert "RSI" in stats["quality_notes"]["600002"]["reason"]
    assert out.index[0] == "SH600001"
    assert out["SH600003"] < tail["SH600003"]


def test_apply_pct_penalty_reorders_hot_limit_up(monkeypatch, tmp_path):
    """同样模型分下，当日涨幅 10% 的票被扣分排到 6% 的票之后。"""
    monkeypatch.setenv("QLIB_ENTRY_QUALITY", "on")
    monkeypatch.setenv("QLIB_PCT_PENALTY", "on")
    d = tmp_path / "data" / "stock_kline"
    d.mkdir(parents=True)
    for code, pct in (("600001", 10.0), ("600002", 6.0)):
        pd.DataFrame({
            "date": ["2026-11-30"] * 30, "close": [10.0] * 30,
            "ma20": [9.8] * 30, "pos60": [0.85] * 30,
            "rsi14": [70.0] * 30, "pct": [pct] * 30,
        }).to_parquet(d / f"{code}.parquet", index=False)
    tail = pd.Series({"SH600001": 0.010, "SH600002": 0.010})
    out, stats = eq.apply_entry_quality(tail, "2026-11-30", repo=tmp_path)
    assert out.index[0] == "SH600002"    # 凉票升到第一
    assert out["SH600001"] < tail["SH600001"]
    assert stats["quality_vetoed"] == 0  # 软扣不硬拦


def test_apply_noop_when_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv("QLIB_ENTRY_QUALITY", "off")
    tail = pd.Series({"SH600001": 0.010, "SH600002": 0.009})
    out, stats = eq.apply_entry_quality(tail, "2026-11-30", repo=tmp_path)
    pd.testing.assert_series_equal(out, tail)
    assert stats["quality_off"] is True


def test_apply_noop_when_no_kline_data(monkeypatch, tmp_path):
    """行情断供时一张空 feat 不能把票全扣分，更不能清空榜单。"""
    monkeypatch.setenv("QLIB_ENTRY_QUALITY", "on")
    tail = pd.Series({"SH600001": 0.010, "SH600002": 0.009})
    out, stats = eq.apply_entry_quality(tail, "2026-11-30", repo=tmp_path)
    pd.testing.assert_series_equal(out, tail)
    assert stats["quality_missing"] == 2
    assert stats["quality_vetoed"] == 0


def test_apply_all_vetoed_falls_back(monkeypatch, tmp_path):
    """全被硬拦就退回原榜，保证当天有票可交易。"""
    monkeypatch.setenv("QLIB_ENTRY_QUALITY", "on")
    d = tmp_path / "data" / "stock_kline"
    d.mkdir(parents=True)
    for code in ("600001", "600002"):
        pd.DataFrame({
            "date": ["2026-11-30"], "close": [10.0], "ma20": [10.0],
            "pos60": [1.0], "rsi14": [95.0], "pct": [9.0],
        }).to_parquet(d / f"{code}.parquet", index=False)
    tail = pd.Series({"SH600001": 0.010, "SH600002": 0.009})
    out, stats = eq.apply_entry_quality(tail, "2026-11-30", repo=tmp_path)
    pd.testing.assert_series_equal(out, tail)
    assert stats["quality_all_vetoed"] is True


def test_news_prefers_today_flash_over_previous_night(monkeypatch, tmp_path):
    """16:xx 快评落盘后，17:30 选股必须用当天利空，不再拿 T-1 顶替。"""
    d = tmp_path / "data" / "news_analysis"
    d.mkdir(parents=True)
    one = [{"code": "600001", "score": -6, "reason": "当天盘中重大利空"}]
    pd.DataFrame({"bearish": [one], "stock_hints": [["600001"]]}).to_parquet(
        d / "2026-11-30.parquet", index=False)
    pd.DataFrame({"bearish": [[]], "stock_hints": [[]]}).to_parquet(
        d / "2026-11-29.parquet", index=False)
    used: list[str] = []
    hit = eq.news_bearish_codes("2026-11-30", ["SH600001"], repo=tmp_path, found_date=used)
    assert hit == {"600001"}
    assert used == ["2026-11-30"]


def test_news_falls_back_to_previous_when_flash_missing(monkeypatch, tmp_path):
    """当天快评没落盘 ⇒ 退回 T-1，且回传实际用的日期供告警。"""
    d = tmp_path / "data" / "news_analysis"
    d.mkdir(parents=True)
    pd.DataFrame({"bearish": [[{"code": "600001", "score": -5}]],
                  "stock_hints": [["600001"]]}).to_parquet(
        d / "2026-11-29.parquet", index=False)
    used: list[str] = []
    hit = eq.news_bearish_codes("2026-11-30", ["SH600001"], repo=tmp_path, found_date=used)
    assert hit == {"600001"}
    assert used == ["2026-11-29"]


def test_news_bearish_only_reads_bearish_field(monkeypatch, tmp_path):
    """17:30 选股只读利空字段，利好不进这一层。"""
    d = tmp_path / "data" / "news_analysis"
    d.mkdir(parents=True)
    pd.DataFrame({
        "bearish": [
            [{"code": "600001", "score": -5, "reason": "业绩预亏"}],
            [{"code": "600002", "score": -2, "reason": "小事"}],
        ],
        "stock_hints": [["600001"], ["600002"]],
    }).to_parquet(d / "2026-11-29.parquet", index=False)
    hit = eq.news_bearish_codes("2026-11-30", ["SH600001", "SH600002", "SH600003"],
                                repo=tmp_path)
    assert hit == {"600001"}
