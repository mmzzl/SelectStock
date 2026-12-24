"""诊断可信度的「判据分歧提示」：规则判 hold 但下行支持度 <50% 时，文案必须把分歧说破。

口径定稿（2026-11-03 用户拍板）：可信度 = 对当前动作的支持度（sell=P、hold=1−P）。
600272 的动作翻转跳变是口径本意，靠文案（事件原值 + 分歧提示）说破，不改数字。
"""
from portfolio.conviction import _downside_action, _split_note


def _dmeta() -> dict:
    return {
        "label_contract": {"horizon": 10, "drop": 0.10},
        "validation": {"pooled": {"auc": 0.73}},
        "base_rate_pct": 18.0,
    }


def _seg(rate: float) -> dict:
    return {"rate": rate, "n": 1234}


def test_hold_with_weak_support_says_split():
    note = _split_note("hold", 20.0, 0.80)
    assert "分歧" in note
    assert "80.0%" in note          # 原值要露出来：跌破概率 80%
    assert "持有" in note


def test_hold_at_boundary_50_is_not_a_split():
    # 支持度恰在 50（=中档下沿）不算打架，不添加提示
    assert _split_note("hold", 50.0, 0.50) == ""


def test_hold_with_strong_support_is_silent():
    assert _split_note("hold", 78.5, 0.215) == ""


def test_sell_with_weak_support_also_says_split():
    note = _split_note("sell", 30.0, 0.30)
    assert "分歧" in note
    assert "30.0%" in note
    assert "卖出" in note


# ------------------------------------------------------------------ 支持度口径


def test_hold_pct_is_support_complement():
    pct, level, text = _downside_action("hold", _seg(0.026), _dmeta())
    assert pct == 97.4                                   # 崩的概率 2.6% ⇒ 持有可信度 97.4%
    assert level == "高"
    assert "持有可信度 97.4%" in text
    assert "2.6%" in text                                # 事件原值照旧露出


def test_hold_low_support_prints_split_note():
    pct, level, text = _downside_action("hold", _seg(0.80), _dmeta())
    assert pct == 20.0
    assert level == "低"
    assert "分歧" in text


def test_sell_pct_is_the_risk_itself():
    pct, level, _ = _downside_action("sell", _seg(0.754), _dmeta())
    assert pct == 75.4 and level == "高"
