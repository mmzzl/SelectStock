"""影子账号（纸面交易账本）只读接口。

数据全部来自磁盘文件（scripts/paper_book.py 每天定时落盘）：
  data/paper_book/state.json            账户状态（现金/持仓/权益）
  data/paper_book/book.jsonl            逐日流水（开仓/平仓/空仓日），append-only
  data/paper_book/nextday_order.json    明日委托单（scripts/nextday_order.py 生成）

这里不做任何计算，只读文件、兜底缺失字段——账本口径只有一份，在 paper_book.py。
"""
from __future__ import annotations

import json
from datetime import date as date_today, datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Query

from core.dependencies import CurrentUserDep
from core.response import ok

router = APIRouter(prefix="/paper-book", tags=["影子账号"])

PAPER_DIR = Path(__file__).resolve().parents[4] / "data" / "paper_book"


def _read_json(path: Path):
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


@router.get("/state", summary="账户状态（现金/持仓/权益）")
async def state(user: CurrentUserDep) -> dict:
    return ok(_read_json(PAPER_DIR / "state.json") or {})


@router.get("/order", summary="明日委托单")
async def order(user: CurrentUserDep) -> dict:
    return ok(_read_json(PAPER_DIR / "nextday_order.json") or {})


@router.get("/target", summary="今日盯价目标（盘中监控的输入）")
async def target(user: CurrentUserDep) -> dict:
    return ok(_read_json(PAPER_DIR / "target.json") or {})


@router.get("/intraday", summary="盘中复盘（挂单价/最低最高/是否成交）")
async def intraday(user: CurrentUserDep,
                   date: str = Query("", max_length=16)) -> dict:
    day = date or date_today().isoformat()
    return ok(_read_json(PAPER_DIR / "intraday" / f"{day}.json") or {})


def ledger_rows(path: Path, *, include_voided: bool = False) -> tuple[list[dict], int]:
    """读逐日流水，返回 (按日期倒序的行, 被剔除的作废行数)。

    账本是 append-only，冲正只给原行打 `voided` 标记、不删行（审计要留痕）。
    所以「作废」必须在这一层生效，否则控制台照旧把 -3010 那条显示成有效成交。
    2026-11-12 601188 就是实例：09:15 虚拟价 3.86 被判成止损，冲正后仍显示。
    """
    rows: list[dict] = []
    voided = 0
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("voided") and not include_voided:
                voided += 1
                continue
            rows.append(r)
    rows.sort(key=lambda r: str(r.get("date") or ""), reverse=True)
    return rows, voided


@router.get("/ledger", summary="逐日流水（按日期倒序分页）")
async def ledger(user: CurrentUserDep,
                 page: int = Query(1, ge=1),
                 size: int = Query(30, ge=1, le=200),
                 include_voided: bool = Query(False)) -> dict:
    rows, voided = ledger_rows(PAPER_DIR / "book.jsonl",
                               include_voided=include_voided)
    total = len(rows)
    start = (page - 1) * size
    return ok({"items": rows[start:start + size], "total": total,
               "voided_excluded": voided})


@router.get("/real-account", summary="东方财富实盘持仓快照（只读，供远程小助理）")
async def real_account(user: CurrentUserDep) -> dict:
    """把主机小助理 OCR 同步的实盘持仓快照整理成小助理用的结构。

    数据源 data/paper_book/real_account_holdings.json 由主机端小助理在每次
    OCR 刷新后写入；远程/Windows 客户端没有东方财富 MCP，靠这个接口拿到
    用户真实持仓（只读）。没有文件时返回空对象，客户端自行兜底。
    """
    doc = _read_json(PAPER_DIR / "real_account_holdings.json")
    if not isinstance(doc, dict) or not doc.get("holdings"):
        return ok({})
    cash = float(doc.get("cash_available") or 0)
    captured = str(doc.get("captured_at") or "")
    updated_at = ""
    if captured:
        try:
            dt = datetime.fromisoformat(captured)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
            updated_at = dt.isoformat()
        except ValueError:
            updated_at = ""
    positions = []
    market_value = 0.0
    total_pnl = 0.0
    for h in doc.get("holdings") or []:
        try:
            qty = int(h.get("qty") or 0)
            cost = float(h.get("cost_basis") or 0)
            price = float(h.get("last_price") or 0)
        except (TypeError, ValueError):
            continue
        if not h.get("code") or qty <= 0:
            continue
        pnl = (price - cost) * qty
        mkt = price * qty
        market_value += mkt
        total_pnl += pnl
        positions.append({
            "code": str(h.get("code")),
            "name": str(h.get("name") or ""),
            "qty": qty,
            "avail": qty,
            "cost": cost,
            "price": price,
            "pnl": round(pnl, 2),
            "pnl_pct": round(float(h.get("pnl_pct") or 0), 2),
            "day_pnl": 0.0,
            "market_value": round(mkt, 2),
        })
    return ok({
        "updated_at": updated_at,
        "total_assets": round(market_value + cash, 2),
        "market_value": round(market_value, 2),
        "cash": round(cash, 2),
        "total_pnl": round(total_pnl, 2),
        "day_pnl": 0.0,
        "positions": positions,
        "source": "host-ocr",
    })
