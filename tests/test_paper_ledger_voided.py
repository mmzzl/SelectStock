"""控制台流水必须剔除作废行。

事故：2026-11-12 09:15:20 的 601188「止损 3.86」是跌停价 + 集合竞价虚拟价，
全天最低 4.14、收 4.72，3.86 从未成交。账本冲正时按 append-only 原则只给原行
打 `voided` 标记、不删行（审计要留痕），于是 `/paper-book/ledger` 照旧把
「3.86 / 6600 / -10.58% / -3010」当有效成交吐给前端，页面上就一直挂着这条。

钉住四件事：
  1. 默认剔除 voided 行，用冲正后的四档止盈替代；
  2. `include_voided=true` 能取回原行（复盘/审计用），不毁证据；
  3. 分页 total 按过滤后的条数算，否则前端页码与内容错位；
  4. 空行/坏 JSON 不炸接口（历史账本被手工改过也不能 500）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "stock_selector_api" / "backend"))

from api.v1 import paper                              # noqa: E402
from core import dependencies                         # noqa: E402


BOOK = [
    # 11-11 开仓
    {"kind": "buy", "date": "2026-11-11", "code": "601188", "name": "龙江交通",
     "price": 4.31, "qty": 6600, "fee": 9.10, "cost_basis": 4.3122},
    # 09:15 假止损，已作废
    {"kind": "sell", "date": "2026-11-12", "code": "601188", "name": "龙江交通",
     "price": 3.86, "qty": 6600, "realized": -3010.0, "cost_basis": 4.3122,
     "voided": True, "void_reason": "跌停价 + 集合竞价虚拟价，全天未成交"},
    # 冲正回填的四档止盈
    {"kind": "sell", "date": "2026-11-12", "code": "601188", "name": "龙江交通",
     "price": 4.37, "qty": 1600, "realized": 85.49, "cost_basis": 4.3122},
    {"kind": "sell", "date": "2026-11-12", "code": "601188", "name": "龙江交通",
     "price": 4.43, "qty": 1700, "realized": 192.73, "cost_basis": 4.3122},
    {"kind": "sell", "date": "2026-11-12", "code": "601188", "name": "龙江交通",
     "price": 4.49, "qty": 1600, "realized": 277.30, "cost_basis": 4.3122},
    {"kind": "sell", "date": "2026-11-12", "code": "601188", "name": "龙江交通",
     "price": 4.54, "qty": 1700, "realized": 379.54, "cost_basis": 4.3122},
]


@pytest.fixture
def client(tmp_path, monkeypatch):
    lines = [json.dumps(r, ensure_ascii=False) for r in BOOK]
    lines.insert(2, "   ")                      # 空行
    lines.insert(3, "{坏掉的半行")               # 坏 JSON
    (tmp_path / "book.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(paper, "PAPER_DIR", tmp_path)

    app = FastAPI()
    app.include_router(paper.router)
    app.dependency_overrides[dependencies.get_current_user] = lambda: (
        dependencies.CurrentUser(id="t", username="t"))
    return TestClient(app)


def _items(resp):
    body = resp.json()
    return body["data"]["items"], body["data"]


def test_voided_row_is_hidden_by_default(client):
    items, meta = _items(client.get("/paper-book/ledger"))
    prices = [round(float(r["price"]), 2) for r in items if r["kind"] == "sell"]
    assert 3.86 not in prices, "作废的假止损不能出现在控制台"
    assert prices == [4.37, 4.43, 4.49, 4.54], "应只保留冲正后的四档止盈"
    assert meta["total"] == 5                   # 1 买 + 4 卖
    assert meta["voided_excluded"] == 1


def test_voided_row_still_available_for_audit(client):
    items, meta = _items(client.get("/paper-book/ledger?include_voided=true"))
    assert any(r.get("voided") and float(r["price"]) == 3.86 for r in items)
    assert meta["total"] == 6
    assert meta["voided_excluded"] == 0


def test_pagination_counts_filtered_rows(client):
    # size=2 时第 3 页应为最后一条，若 total 仍按 6 算会多出一个空页
    items, meta = _items(client.get("/paper-book/ledger?page=3&size=2"))
    assert meta["total"] == 5
    assert len(items) == 1
    assert items[0]["date"] == "2026-11-11"


def test_broken_lines_do_not_break_endpoint(client):
    assert client.get("/paper-book/ledger").status_code == 200


def test_missing_book_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(paper, "PAPER_DIR", tmp_path / "nope")
    app = FastAPI()
    app.include_router(paper.router)
    app.dependency_overrides[dependencies.get_current_user] = lambda: (
        dependencies.CurrentUser(id="t", username="t"))
    items, meta = _items(TestClient(app).get("/paper-book/ledger"))
    assert items == [] and meta["total"] == 0
