"""入场环境过滤影子模式（2027-01-02 口径）的防漂移测试。

钉住四件事：
  1. evaluate_entry_regime 纯函数：深跌（20日跌幅 / 偏离MA20）与急涨（5日涨幅）命中，
     正常样本放行，样本不足/无数据不判拦截（宁可不判，不拿缺数据当利空）；
  2. 阈值全部读真源 reliability.buy_regime_filter.thresholds，注入假阈值结果跟着变；
  3. parse_daily_closes 只取 <= signal_day 的行（不用未来数据）；
  4. 影子写盘：_log_regime_shadow 只追加 regime_shadow.jsonl，不碰账本，异常不抛。
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import paper_regime as rg          # noqa: E402
from scripts import paper_watcher as pw         # noqa: E402
from scripts.paper_book import active_rules     # noqa: E402


@pytest.fixture(scope="module")
def rules():
    return active_rules()


def _flat(n, v=10.0):
    return [v] * n


def test_deep_drop_blocked(rules):
    closes = _flat(25, 10.0)
    closes[-1] = 6.0                               # 20 日 -40%，远低于 MA20
    ev = rg.evaluate_entry_regime(closes, rules)
    assert ev["would_block"] is True and ev["enough_history"] is True
    assert "ret20_deep_drop" in ev["reasons"] and "dev_ma20_low" in ev["reasons"]
    assert ev["metrics"]["ret20"] == pytest.approx(-0.4, abs=1e-6)


def test_surge_blocked(rules):
    closes = _flat(25, 10.0)
    closes[-1] = 13.0                             # 5 日 +30%
    ev = rg.evaluate_entry_regime(closes, rules)
    assert ev["would_block"] is True
    assert ev["reasons"] == ["ret5_surge"]


def test_normal_passes(rules):
    closes = _flat(25, 10.0)
    ev = rg.evaluate_entry_regime(closes, rules)
    assert ev["would_block"] is False and ev["reasons"] == []
    assert ev["metrics"]["ret20"] == 0 and ev["metrics"]["dev_ma20"] == 0


def test_insufficient_or_empty_not_blocked(rules):
    ev = rg.evaluate_entry_regime(_flat(10, 10.0), rules)
    assert ev["would_block"] is False and ev["reasons"] == ["insufficient_history"]
    ev2 = rg.evaluate_entry_regime([], rules)
    assert ev2["would_block"] is False and ev2["reasons"] == ["no_data"]


def test_thresholds_follow_truth_source(rules):
    closes = _flat(25, 10.0)
    closes[-1] = 9.0                              # 20 日 -10%
    assert rg.evaluate_entry_regime(closes, rules)["would_block"] is False
    fake = copy.deepcopy(rules)
    fake["reliability"]["buy_regime_filter"]["thresholds"]["ret20_max_loss"] = -0.05
    assert rg.evaluate_entry_regime(closes, fake)["would_block"] is True
    fake2 = copy.deepcopy(rules)
    fake2["reliability"]["buy_regime_filter"]["thresholds"]["dev_ma20_min"] = -0.95
    fake2["reliability"]["buy_regime_filter"]["thresholds"]["ret20_max_loss"] = -0.5
    closes2 = _flat(25, 10.0)
    closes2[-1] = 6.0
    assert rg.evaluate_entry_regime(closes2, fake2)["would_block"] is False


def test_parse_daily_closes_no_future():
    payload = {"data": {"sz000938": {"qfqday": [
        ["2026-12-29", 22.71, "24.26", 24.90, 22.66],
        ["2026-12-30", 24.47, "25.36", 25.76, 24.30],
        ["2026-12-31", 25.71, "27.90", 27.90, 25.60],
        ["2026-12-32", 1, "bad", 1, 1],
    ]}}}
    got = rg.parse_daily_closes(payload, "sz000938", "2026-12-30")
    assert got == [24.26, 25.36]
    assert rg.parse_daily_closes({}, "sz000938", "2026-12-30") == []


def test_shadow_log_never_touches_ledger(tmp_path, monkeypatch, rules):
    state = ROOT / "data" / "paper_book" / "state.json"
    book = ROOT / "data" / "paper_book" / "book.jsonl"
    before = (state.read_bytes(), book.read_bytes())
    log = tmp_path / "regime_shadow.jsonl"
    monkeypatch.setattr(pw, "REGIME_SHADOW", log)
    closes = _flat(25, 10.0) + [6.0]
    monkeypatch.setattr(rg, "fetch_daily_closes", lambda *a, **k: closes)
    order = {"code": "603358", "signal_day": "2026-11-30"}
    rec = pw._log_regime_shadow(order, rules)
    assert rec["would_block"] is True and "ret20_deep_drop" in rec["reasons"]
    assert rec["code"] == "603358" and rec["signal_day"] == "2026-11-30"
    line = json.loads(log.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert line["would_block"] is True and line["rule_version"] == rules["revision"]
    assert (state.read_bytes(), book.read_bytes()) == before
    # 取数失败/抛异常也不能影响成交流程
    monkeypatch.setattr(rg, "fetch_daily_closes", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert pw._log_regime_shadow(order, rules) is None
