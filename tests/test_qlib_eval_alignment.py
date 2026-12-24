"""qlib 验收仪器必须与训练标签同源（2026-11-10）。

上一轮复核结论：线上模型 `batchW_c3` 的标签是 entry=open/H=1，训练链路**没有**
基准日错位；真正的问题是分层表写死 T+1→T+5 收盘收益、文案写「真实 5 日收益」、
回测按 T 日收盘成交——验收量的不是标签那一段，会把模型好坏判反。

这里钉住：
  1. 线上 meta.json 的标签 = label_formula(1, "open")，且与验收 spec 的买卖腿一致；
  2. 五种 entry 的标签表达式与 LABEL_LEGS 逐一对得上，任一侧单独改就报错；
  3. 注入假面板，各口径的收益窗口跟着 entry/horizon 变（不是硬编码 5 日）；
  4. 历史默认 next/H=5 与旧公式逐值相同 ⇒ 历史读数仍可比；
  5. dip 的条件交易：非触发日 0，阈值由 spec 注入；
  6. 回测口径说明：entry≠next 明确标注「不可用年化/回撤判定模型」。
"""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from scripts import qlib_eval_spec as ev
from scripts import qlib_run

ROOT = Path(__file__).resolve().parents[1]
META = ROOT / "data" / "qlib" / "model" / "meta.json"


# ---------------------------------------------------------------------------
# 一张可手算的假面板：两只票、8 个交易日。价格刻意让 open/close 差别明显，
# 好让「买在开盘」与「买在收盘」给出不同的数，抓出写死取 $close 的回归。
# ---------------------------------------------------------------------------
DATES = pd.date_range("2026-01-05", periods=8, freq="B")
CLOSE = {
    "SH600001": [10.0, 11.0, 12.1, 13.31, 14.64, 16.10, 17.71, 19.48],
    "SZ000001": [20.0, 20.4, 20.8, 21.2, 21.6, 22.0, 22.4, 22.8],
}
OPEN = {
    "SH600001": [9.8, 10.9, 12.0, 13.2, 14.5, 16.0, 17.6, 19.3],
    "SZ000001": [19.9, 20.3, 20.7, 21.1, 21.5, 21.9, 22.3, 22.7],
}


def _panel() -> pd.DataFrame:
    idx = pd.MultiIndex.from_product([DATES, list(CLOSE)], names=["datetime", "instrument"])
    return pd.DataFrame({
        "$close": [CLOSE[i][d] for d in range(len(DATES)) for i in list(CLOSE)],
        "$open": [OPEN[i][d] for d in range(len(DATES)) for i in list(CLOSE)],
    }, index=idx)


class _FakeQlib:
    """替身：记录 forward_returns 请求的行情列，返回固定假面板。"""

    requested: list[str] = []

    class data:
        class D:
            @staticmethod
            def features(instruments, fields, start_time=None, end_time=None):
                _FakeQlib.requested = list(fields)
                return _panel()[list(fields)]


# ---------------------------------------------------------------------------
# 1. 线上模型口径：训练没被污染，验收必须对上它
# ---------------------------------------------------------------------------
def test_live_model_label_is_open_h1_and_matches_eval_spec():
    meta = json.loads(META.read_text(encoding="utf-8"))
    assert meta["run_id"] == "batchW_c3"
    assert meta["label"] == qlib_run.label_formula(1, "open")
    spec = ev.eval_return_spec(1, "open")
    ev.check_label_matches_legs(meta["label"], spec)
    assert (spec.buy_field, spec.buy_shift) == ("$open", -1)
    assert (spec.sell_field, spec.sell_shift) == ("$close", -1)
    assert "T+1 开盘" in spec.description


def test_every_label_formula_matches_its_legs():
    """五种 entry 全部对得上；这是 LABEL_LEGS 与 label_formula() 的防漂移闸。"""
    cases = [("next", 5), ("next", 10), ("close", 1), ("close", 3),
             ("open", 1), ("open", 2), ("dir", 1), ("dir", 2), ("dip", 1)]
    for entry, h in cases:
        spec = ev.eval_return_spec(h, entry,
                                   board_pct=qlib_run.DIP_BOARD_PCT,
                                   gap_max=qlib_run.DIP_GAP_MAX)
        ev.check_label_matches_legs(qlib_run.label_formula(h, entry), spec)


def test_check_rejects_a_label_that_drifted_from_the_legs():
    """故意拿旧口径的标签配新口径的 spec —— 必须炸，不能静默出一张漂亮分层表。"""
    spec = ev.eval_return_spec(1, "open")
    with pytest.raises(ValueError, match="错位"):
        ev.check_label_matches_legs(qlib_run.label_formula(5, "next"), spec)
    with pytest.raises(ValueError, match="错位"):
        ev.check_label_matches_legs("Ref($close, -1) / $close - 1", spec)


def test_check_rejects_malformed_label_and_unknown_entry():
    with pytest.raises(ValueError, match="形式"):
        ev.check_label_matches_legs("Ref($close,-1)/Ref($open,-1)", ev.eval_return_spec(1, "open"))
    with pytest.raises(ValueError, match="入场口径"):
        ev.eval_return_spec(1, "gap")
    with pytest.raises(ValueError, match="H 至少为 2"):
        ev.eval_return_spec(1, "next")
    with pytest.raises(ValueError, match="固定 H=1"):
        ev.eval_return_spec(2, "dip")


# ---------------------------------------------------------------------------
# 2. 注入假面板：取数窗口跟着 entry/horizon 变
# ---------------------------------------------------------------------------
def test_next_h5_is_bitwise_identical_to_the_old_hardcoded_formula():
    """历史默认口径必须逐值不变，否则所有旧 run_*.json 的五分档读数都失去可比性。"""
    frame = _panel()
    grp = frame.groupby(level="instrument", group_keys=False)["$close"]
    legacy = (grp.shift(-5) / grp.shift(-1) - 1.0).dropna().rename("ret")
    got = ev.forward_returns_from_frame(frame, ev.eval_return_spec(5, "next"))
    pd.testing.assert_series_equal(got, legacy)


def test_open_h1_buys_at_next_open_not_next_close():
    frame = _panel()
    spec = ev.eval_return_spec(1, "open")
    grp_close = frame.groupby(level="instrument", group_keys=False)["$close"]
    grp_open = frame.groupby(level="instrument", group_keys=False)["$open"]
    expected = (grp_close.shift(-1) / grp_open.shift(-1) - 1.0).dropna().rename("ret")
    got = ev.forward_returns_from_frame(frame, spec)
    pd.testing.assert_series_equal(got, expected)
    # 与「T+1 收盘买」的那段收益必须不同，证明没有被写死回旧口径
    wrong = (grp_close.shift(-1) / grp_close.shift(0) - 1.0).dropna()
    assert not got.equals(wrong.rename("ret"))


def test_horizon_changes_the_sell_leg_and_entry_changes_the_buy_leg():
    frame = _panel()
    h1 = ev.forward_returns_from_frame(frame, ev.eval_return_spec(1, "open"))
    h2 = ev.forward_returns_from_frame(frame, ev.eval_return_spec(2, "open"))
    assert len(h2) < len(h1)  # 卖点更远，尾部少一行
    assert not h1.head(len(h2)).equals(h2.head(len(h2)).rename("ret"))
    close_entry = ev.forward_returns_from_frame(frame, ev.eval_return_spec(1, "close"))
    assert not h1.equals(close_entry)  # 买点不同


def test_dir_uses_raw_return_not_the_sign_label():
    """dir 的标签是 ±1，但分层表要量真实收益幅度，不能被压成 ±1。"""
    frame = _panel()
    got = ev.forward_returns_from_frame(frame, ev.eval_return_spec(1, "dir"))
    assert ev.eval_return_spec(1, "dir").signed_label is True
    assert set(got.unique()) != {-1.0, 0.0, 1.0}
    assert got.abs().max() < 0.1


def test_forward_returns_requests_only_the_columns_its_spec_needs():
    """通过替身 qlib 注入，证明取数列随口径变（open 要 $open，next 只要 $close）。"""
    _FakeQlib.requested = []
    qlib_run.forward_returns(_FakeQlib, list(CLOSE), "2026-01-05", "2026-01-14",
                             entry="open", horizon=1)
    assert "$open" in _FakeQlib.requested and "$close" in _FakeQlib.requested
    _FakeQlib.requested = []
    qlib_run.forward_returns(_FakeQlib, list(CLOSE), "2026-01-05", "2026-01-14",
                             entry="next", horizon=5)
    assert _FakeQlib.requested == ["$close"]


def test_forward_returns_from_frame_rejects_missing_columns_and_bad_index():
    with pytest.raises(ValueError, match="缺列"):
        ev.forward_returns_from_frame(_panel()[["$close"]], ev.eval_return_spec(1, "open"))
    with pytest.raises(ValueError, match="索引层"):
        ev.forward_returns_from_frame(_panel().reset_index(drop=True),
                                      ev.eval_return_spec(5, "next"))


# ---------------------------------------------------------------------------
# 3. dip 条件交易：非触发日 0；阈值由 spec 注入（不是硬编码在验收侧）
# ---------------------------------------------------------------------------
def test_dip_only_credits_triggered_days_and_thresholds_are_injectable():
    frame = _panel()  # SH600001 每天 +10%（涨停），SZ000001 每天 +2%（不板）
    spec = ev.eval_return_spec(1, "dip", board_pct=0.0975, gap_max=0.95)
    got = ev.forward_returns_from_frame(frame, spec)
    # 板票：明开/今收 约 0.98~0.99，未低开到 0.95 以下 ⇒ 仍不触发，收益 0
    assert (got == 0.0).all()
    # 把低开门放到 2.0（等于不设门）后，板票的交易日应出现非零收益
    loose = ev.eval_return_spec(1, "dip", board_pct=0.0975, gap_max=2.0)
    loose_got = ev.forward_returns_from_frame(frame, loose)
    assert (loose_got != 0.0).any()
    # 把板门抬到 100%（等于没有板票）⇒ 全为 0
    strict = ev.eval_return_spec(1, "dip", board_pct=1.0, gap_max=2.0)
    assert (ev.forward_returns_from_frame(frame, strict) == 0.0).all()
    # 阈值改了，标签侧的校验也要跟着拦下（防一处改一处不改）
    with pytest.raises(ValueError, match="缺成分"):
        ev.check_label_matches_legs(qlib_run.label_formula(1, "dip"), loose)


def test_dip_spec_shares_thresholds_with_the_label_constants():
    """阈值只有一份：qlib_run 从 qlib_eval_spec 导入，不许再自带数字。"""
    assert qlib_run.DIP_BOARD_PCT is ev.DIP_BOARD_PCT
    assert qlib_run.DIP_GAP_MAX is ev.DIP_GAP_MAX
    spec = ev.eval_return_spec(1, "dip", board_pct=qlib_run.DIP_BOARD_PCT,
                               gap_max=qlib_run.DIP_GAP_MAX)
    ev.check_label_matches_legs(qlib_run.label_formula(1, "dip"), spec)
    # 标签表达式里用的就是这两个常量，不是另写的字面量
    assert str(ev.DIP_BOARD_PCT) in qlib_run.label_formula(1, "dip")
    assert str(ev.DIP_GAP_MAX) in qlib_run.label_formula(1, "dip")


# ---------------------------------------------------------------------------
# 4. 回测口径：不偷偷改撮合，但必须明说「这段不是标签那段」
# ---------------------------------------------------------------------------
def test_backtest_alignment_flags_non_next_entries():
    hist = ev.backtest_alignment(ev.eval_return_spec(5, "next"))
    assert hist["buy_point_aligned"] is True
    live = ev.backtest_alignment(ev.eval_return_spec(1, "open"))
    assert live["buy_point_aligned"] is False
    assert live["usable_for_label_judgement"] is False
    assert "不要用本次回测的年化/回撤下结论" in live["note"]
    for entry in ("close", "dir", "dip"):
        h = 1 if entry in ("dir", "dip") else 1
        assert ev.backtest_alignment(ev.eval_return_spec(h, entry))["buy_point_aligned"] is False


def test_main_wires_label_entry_and_horizon_into_the_eval_instrument():
    """静态钉住主流程接线：不许有人把 forward_returns 改回不传口径。"""
    import inspect

    src = inspect.getsource(qlib_run.main)
    assert "forward_returns(qlib, pool" in src
    assert "entry=args.label_entry" in src
    assert "horizon=args.label_horizon" in src
    assert '"evaluation"' in src
    assert "真实 5 日收益" not in src
    assert "check_label_matches_legs(label, eval_spec)" in src


def test_module_docstring_no_longer_claims_a_fixed_5_day_label():
    doc = qlib_run.__doc__
    assert "entry=open / H=1" in doc
    assert "验收仪器必须跟随标签口径" in doc
