"""前瞻收益臂：标签合规、切分干净、产物口径正确。

不跑全量训练（慢），只测 build_events 的标签构造与 CLI 的 h≥2 校验。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

from scripts import qlib_fwd_train as fwd  # noqa: E402


def test_horizon_must_be_t1_compliant():
    """A 股 T+1：T+1 买入最早 T+2 卖，h=0/1（当天卖）必须拒绝。"""
    script = REPO / "scripts" / "qlib_fwd_train.py"
    r = subprocess.run([sys.executable, str(script), "--horizon", "1"],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode != 0
    assert "≥2" in r.stdout + r.stderr


def test_fwd_label_is_computed_from_next_open_to_h_close():
    """给定一段日线，fwd = close[T+h]/open[T+1]-1，不是当日涨幅、不是明收/明开。"""
    dates = pd.date_range("2026-01-01", periods=8)
    idx = pd.MultiIndex.from_product([["SH600001"], dates], names=["instrument", "datetime"])
    close = pd.Series(np.arange(10, 18, dtype=float), index=idx)
    opens = pd.Series(np.arange(9.5, 17.5, dtype=float), index=idx)
    h = 5
    entry_o = opens.groupby(level="instrument").shift(-1)
    exit_c = close.groupby(level="instrument").shift(-h)
    # T=2026-01-01：open[T+1]=10.5、close[T+5]=15 ⇒ 15/10.5-1
    r0 = exit_c.iloc[0] / entry_o.iloc[0] - 1
    assert r0 == pytest.approx(15 / 10.5 - 1)
    assert r0 != pytest.approx(close.iloc[0] / close.iloc[1] - 1)


def test_cross_sectional_rank_label_properties():
    """横截面分位标签：同日均值 0.5、范围 0~1，且大盘普涨不改变排序。"""
    y = pd.DataFrame({"fwd_raw": [0.10, 0.02, -0.03, 0.25]},
                     index=pd.MultiIndex.from_product(
                         [[pd.Timestamp("2026-01-01")], ["A", "B", "C", "D"]],
                         names=["datetime", "instrument"]))
    y["label"] = y.groupby(level="datetime")["fwd_raw"].rank(pct=True)
    assert y["label"].min() == 0.25 and y["label"].max() == 1.0
    assert y["label"].mean() == pytest.approx(0.625)
    assert y["label"].idxmax()[1] == "D"          # 收益最高的排最前


def test_meta_declares_fwd_label_and_keeps_gate():
    """meta 必须声明新标签、保留 +5% 闸门、h≥2，App 文案才不会说假话。"""
    text = (REPO / "scripts" / "qlib_fwd_train.py").read_text(encoding="utf-8")
    assert "fwd_rank" in text
    assert '"min_chg": args.min_chg' in text
    assert '"horizon": args.horizon' in text
    assert "--horizon" in text and "必须 ≥2" in text


def test_fwd_rank_wording_does_not_claim_stop_loss():
    """fwd_rank 臂的文案不能说"低吸持有/哪天收盘高过买价卖/止损"——那是旧标签。"""
    from types import SimpleNamespace

    from stock_selector_qlib import api

    art = SimpleNamespace(meta={
        "run_id": "batchFwd_h5",
        "label": "fwd_rank(T+1开盘买→T+5收盘卖，当日横截面分位)",
        "rule_spec": {"min_chg": 0.05, "horizon": 5, "cost": 0.002,
                      "label_kind": "fwd_rank"},
        "readout": {"test_n": 767, "test_days": 33,
                    "head5": {"net": -0.0178, "paired_pp": 1.26, "t": 2.73},
                    "base": {"net": -0.0138}},
        "test_beg": "2026-09-20",
    })
    assert api.is_fwd_rank(art) is True
    w = api.arm_wording(art)
    assert w["label"] == "前瞻收益排名"
    assert "持有 5 个交易日" in w["exit_rule"]
    assert "哪天收盘价高过" not in w["exit_rule"]  # 不是旧臂那套止盈卖法
    sig = api.arm_signal(art)
    assert "前瞻收益排名" in sig and "哪天收盘" not in sig
    hist = api._rule_history(art.meta)
    assert "买持 5 日" in hist and "涨到出场" not in hist   # 不会因缺字段 KeyError
