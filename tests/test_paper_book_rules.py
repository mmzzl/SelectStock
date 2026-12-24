"""现行交易规则的「防覆盖」测试。

用户 2026-11-09 23:07 要求：「把规矩记录一下，不然后面又被之前的规则覆盖了」。
唯一真源 = config/paper_book_rules.json；这里钉住三件事：
  1. 规则文件本身是 ACTIVE / 2026-11-10，且明确把 11-03 旧口径标为作废；
  2. 代码默认值、调度段名、费用常量都跟规则文件一致（改一处漏一处就红）；
  3. 规则文件缺失/损坏/非 ACTIVE 时直接报错退出，绝不静默回退 -8% / 无止盈。
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import paper_book as pb                                  # noqa: E402

RULES_FILE = ROOT / "config" / "paper_book_rules.json"


@pytest.fixture(scope="module")
def rules():
    return pb.active_rules()


# ------------------------------------------------------------------ 规则文件本身
def test_rules_file_is_active_and_current(rules):
    assert RULES_FILE.exists()
    assert rules["status"] == "ACTIVE"
    assert rules["version"] == "2026-11-12"
    assert rules["effective_from"] == "2026-11-09"
    assert rules["user_words"].startswith("止损是5%")


def test_rules_pin_the_2026_11_09_exit_calibre(rules):
    """三条线：止损 -5% / 浮盈即卖 / 最多 10 交易日。"""
    ex = rules["exit"]
    assert ex["stop_pct"] == -0.05
    assert ex["max_hold_trading_days"] == 10
    assert ex["priority"] == ["止损", "止盈", "到期"]
    assert ex["take_profit"]["enabled"] is True
    assert ex["take_profit"]["reason_label"] == "止盈"
    assert "保本价" in ex["take_profit"]["trigger"]
    assert "价格达到" in ex["take_profit"]["fill_rule"]
    assert rules["account"]["capital"] == 25000.0


def test_old_2026_11_03_calibre_is_explicitly_superseded(rules):
    """最容易把规则盖回去的就是 11-03 那套 -8% / 无止盈，必须写明作废。"""
    old = [s for s in rules["supersedes"] if s["version"] == "2026-11-03"]
    assert len(old) == 1
    assert "SUPERSEDED" in old[0]["status"]
    assert any("-8%" in x for x in old[0]["rules"])
    assert any("无止盈" in x for x in old[0]["rules"])
    assert "作废" in old[0]["why_invalid"]


def test_legacy_sources_are_called_out(rules):
    """历史日志 / 回填流水 / 研究文档里的 -8% 要被点名，避免以后误当现行规则。"""
    blob = "\n".join(rules["do_not_regress_from"])
    assert "2026-11-04.md" in blob
    assert "book.jsonl" in blob
    assert "README.md" in blob
    assert "-8%" in blob


def test_sync_checklist_covers_all_places_that_can_override(rules):
    blob = "\n".join(rules["sync_checklist"])
    for path in ("config/paper_book_rules.json", "scripts/paper_book.py",
                 "scripts/paper_exit_planner.py", "scripts/paper_watcher.py",
                 "scripts/paper_notify.py", "scripts/nextday_order.py",
                 "config/inputs.conf", "tests/test_paper_book_rules.py",
                 "tests/test_paper_notify.py", "tests/test_paper_book_exit.py",
                 "tests/test_paper_book_exit_sizing.py", "deploy/selectstock-"):
        assert path in blob, path


def test_rules_pin_partial_exit_interpretation(rules):
    """23:15 澄清：「具体卖多少」是股数 + 盘中算目标价，不能退回见价全卖。"""
    assert rules["clarification_2026_11_09_23_15"]["correct_meaning"].find("股") >= 0
    sz = rules["exit"]["sizing"]
    assert sz["enabled"] is True and sz["sealed_full_exit"] is True
    assert len(sz["ladder"]) == 4
    assert sz["module"] == "scripts/paper_exit_planner.py"
    assert any("22:55" in s["version"] and "SUPERSEDED" in s["status"]
               for s in rules["supersedes"])


# ------------------------------------------------------------------ 单一真源
def test_parser_defaults_equal_rules_file(rules):
    a = pb.build_parser().parse_args([])
    assert a.stop == rules["exit"]["stop_pct"]
    assert a.hold == rules["exit"]["max_hold_trading_days"]
    assert a.no_take_profit is (not rules["exit"]["take_profit"]["enabled"])


def test_parser_defaults_are_not_hardcoded(rules):
    """注入一份假规则，默认值必须跟着变 —— 证明代码没藏第二份口径。"""
    fake = copy.deepcopy(rules)
    fake["exit"]["stop_pct"] = -0.03
    fake["exit"]["max_hold_trading_days"] = 7
    fake["exit"]["take_profit"]["enabled"] = False
    a = pb.build_parser(fake).parse_args([])
    assert a.stop == -0.03
    assert a.hold == 7
    assert a.no_take_profit is True


def test_scheduler_command_matches_rules(rules):
    ex = rules["exit"]
    conf = (ROOT / "config" / "inputs.conf").read_text(encoding="utf-8")
    line = next(x for x in conf.splitlines()
                if x.startswith("[script://") and "paper_book.py" in x)
    assert "--settle" in line
    assert f"--stop {ex['stop_pct']}" in line
    assert f"--hold {ex['max_hold_trading_days']}" in line
    assert f"--stop {ex['stop_pct']}" in rules["settlement"]["command"]
    assert f"--hold {ex['max_hold_trading_days']}" in rules["settlement"]["command"]
    assert "config/paper_book_rules.json" in conf


def test_fee_constants_match_rules(rules):
    cost = rules["cost"]
    assert pb.SIDE_COST == cost["commission_pct"]
    assert pb.STAMP_TAX == cost["stamp_tax_pct"]
    assert pb.SELL_FEE == cost["sell_total_pct"]
    assert pb.SELL_FEE == pb.SIDE_COST + pb.STAMP_TAX


def test_plan_exit_uses_rules_values(rules):
    """用规则文件里的参数跑一遍：涨停日应触发浮盈即卖，而不是「仍持有」。"""
    import pandas as pd
    ex = rules["exit"]
    df = pd.DataFrame([
        {"date": "2026-11-06", "code": "002811", "open": 19.62, "high": 21.29,
         "low": 19.62, "close": 20.54},
        {"date": "2026-11-09", "code": "002811", "open": 20.96, "high": 22.59,
         "low": 20.96, "close": 22.59},
    ])
    row, reason, px = pb.plan_exit(
        df, 19.62, ex["stop_pct"], ex["max_hold_trading_days"],
        cost_basis=19.6298, take_profit=ex["take_profit"]["enabled"],
        quotes={"2026-11-09": {"last": 22.59}})
    assert reason == rules["exit"]["take_profit"]["reason_label"]
    assert str(row["date"]) == "2026-11-09" and px == pytest.approx(22.59)


# ------------------------------------------------------------------ 拒绝静默回退
def test_missing_rules_file_fails_loud(tmp_path, monkeypatch):
    monkeypatch.setattr(pb, "RULES_PATH", tmp_path / "no_such_rules.json")
    with pytest.raises(FileNotFoundError):
        pb.active_rules()
    with pytest.raises(FileNotFoundError):
        pb.build_parser()


def test_corrupt_rules_file_fails_loud(tmp_path, monkeypatch):
    p = tmp_path / "rules.json"
    p.write_text("{ this is not json", encoding="utf-8")
    monkeypatch.setattr(pb, "RULES_PATH", p)
    with pytest.raises(ValueError, match="解析失败"):
        pb.active_rules()


def test_non_active_rules_file_fails_loud(tmp_path, monkeypatch):
    p = tmp_path / "rules.json"
    p.write_text(json.dumps({"status": "DRAFT", "exit": {}}), encoding="utf-8")
    monkeypatch.setattr(pb, "RULES_PATH", p)
    with pytest.raises(ValueError, match="ACTIVE"):
        pb.active_rules()


def test_help_renders_percent_without_argparse_error(rules):
    """help 里写 -5% 会被 argparse 当格式化符，必须写成 -5%%。"""
    with pytest.raises(SystemExit) as exc:
        pb.build_parser().parse_args(["--help"])
    assert exc.value.code == 0


def test_report_banner_uses_rules_version(rules):
    """--report 的口径提示也必须来自规则文件，不能写死 -5% / 10。"""
    import subprocess
    out = subprocess.run(
        [sys.executable, "scripts/paper_book.py", "--report"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert f"现行口径 {rules['version']}" in out.stdout
    assert "config/paper_book_rules.json" in out.stdout
    # 作废行只留审计痕迹，不进收益统计（11-12 601188 的 3.86 假止损 -3010）
    book = ROOT / "data" / "paper_book" / "book.jsonl"
    rows = [json.loads(x) for x in book.read_text(encoding="utf-8").splitlines() if x.strip()]
    expect = sum(float(r["realized"]) for r in rows
                 if r.get("kind") == "sell" and not r.get("voided"))
    assert f"累计已实现 ¥{expect:+,.0f}" in out.stdout
