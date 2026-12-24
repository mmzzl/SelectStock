"""盘前新闻快评：选股前把「当天新到、且提到今天候选票」的新闻先分析出来。

为什么单独一条而不是把 22:00 那轮提前（2026-11-20 用户「新闻分析可以提前吧」）：
- 新闻爬虫 30 秒一次全天实时跑，原文早就进 Mongo 了；卡点只在 LLM 分析排 22:00。
- 22:00 那轮 171 条 × 2 并发实测 **49 分钟**，挪到收盘后也赶不上 17:30 选股。
- 本脚本只分析「publish_time 在当天、而且 hints 命中今天闸门后候选票」的那一小撮
  （实测十几~三十条），workers 提到 8，目标 17:20 前落盘。
- 写的是同一个 `data/news_analysis/<当天>.parquet`，用 `save_analysis_parquet` 按
  news_id 去重合并 ⇒ 22:00 那轮只补晚间新增，不会把快评覆盖掉，两条链路共存。

失败语义：一条都没分析成功 ⇒ 退出码 3、不写空文件（保住已有的 T-1/早批结果），
由调用方（entry_quality）退回 T-1 新闻并告警。
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd

from stock_selector.news.analyze import analyze_news, get_client
from stock_selector.news.fetch import fetch_news, news_to_item
from stock_selector.news.names import load_name_maps
from stock_selector.news.schema import ANALYSIS_SCHEMA
from stock_selector.news.store import save_analysis_parquet
from scripts.analyze_news_llm import connect_mongo, load_config

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT / "data" / "news_analysis"

logger = logging.getLogger("news_flash")


def today_items(mongo_cfg: dict, *, limit: int, name_maps) -> list[dict]:
    """只读当天发布的新闻（days 口径用 0 + 自己按 publish_time 过滤，避免跨日误收）。"""
    db = connect_mongo(mongo_cfg)
    if db is None:
        return []
    items = fetch_news(db[mongo_cfg.get("collection", "news")],
                       days=0, limit=limit, name_maps=name_maps)
    today = datetime.today().strftime("%Y-%m-%d")
    return [n for n in items if str(n.get("publish_time", "")).startswith(today)]


def candidate_codes() -> set[str]:
    """今天闸门后的候选票（+5% 且非排除板块）——读 qlib 名单文件拿代码。

    快评跑在 17:00 左右、面板 17:15 才更新，这里用**前一交易日**的 universe 文件即可：
    名单按流动性/ST 等客观规则日更，前后一天差异极小；真正的当日涨幅闸门在选股侧做，
    这里只用它把新闻从「全市场两百条」缩到「跟今天可能上榜的票有关的十几条」。
    """
    path = ROOT / "data" / "qlib" / "universe.txt"
    if not path.exists():
        return set()
    codes = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if len(s) >= 8:
            codes.add(s[2:])
        elif len(s) == 6 and s.isdigit():
            codes.add(s)
    return codes


def _hint_code(hint) -> str:
    """hints 是 dict 列表（{code,name,market}），兼容早期纯字符串口径。"""
    if isinstance(hint, dict):
        return str(hint.get("code", "")).strip()
    if isinstance(hint, (list, tuple)):
        return str(hint[0]).strip() if hint else ""
    return str(hint).strip()


def relevant(items: list[dict], codes: set[str]) -> list[dict]:
    """只留 hints 里带候选代码的新闻；没有候选名单时降级为全量（宁可多跑不漏利空）。"""
    if not codes:
        logger.warning("候选名单为空，本轮按全量新闻分析（可能超时）")
        return items
    out = []
    for n in items:
        hints = n.get("hints") or []
        # hints 里既有 6 位股票码也有 BKxxxx 板块码，只要有一个候选票命中就分析
        if any(_hint_code(h)[:6] in codes for h in hints):
            out.append(n)
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--limit", type=int, default=800, help="从 Mongo 最多取多少条当天新闻")
    ap.add_argument("--workers", type=int, default=8, help="LLM 并发数（快评批量小，可高于 22:00 那轮）")
    ap.add_argument("--no-mongo", action="store_true", help="只写 parquet")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                        handlers=[logging.StreamHandler(sys.stderr)])
    cfg = load_config()
    llm_cfg = cfg.get("llm", {})
    mongo_cfg = cfg.get("mongodb", {})

    name_maps = None
    if not args.no_mongo:
        db = connect_mongo(mongo_cfg)
        if db is not None:
            try:
                name_maps = load_name_maps(db)
            except Exception as exc:  # noqa: BLE001
                logger.warning("名称映射加载失败：%s", exc)
    items = today_items(mongo_cfg, limit=args.limit, name_maps=name_maps) if not args.no_mongo else []
    picked = relevant(items, candidate_codes())
    logger.info("当天新闻 %d 条，命中候选票 %d 条，开始快评（workers=%d）",
                len(items), len(picked), args.workers)
    if not picked:
        logger.warning("没有命中候选票的当天新闻，本轮不写文件（保留既有结果）")
        return

    get_client(llm_cfg)
    from concurrent.futures import ThreadPoolExecutor
    collect_date = datetime.today().strftime("%Y-%m-%d")
    hints_by_news = {n["news_id"]: n.get("hints", []) for n in picked}

    def one(news):
        try:
            return analyze_news(llm_cfg, news, hints=hints_by_news.get(news["news_id"], []),
                                collect_date=collect_date)
        except Exception as exc:  # noqa: BLE001
            logger.warning("分析失败 %s：%s", news.get("title", "")[:30], exc)
            return {"collect_date": collect_date, "news_id": news["news_id"],
                    "title": news.get("title", ""), "raw": ""}

    if args.workers <= 1:
        rows = [one(n) for n in picked]
    else:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            rows = list(pool.map(one, picked))

    # 只保留分析成功的行：失败时 analyze_news 会返回一条「中性/空 bearish」的占位行，
    # 写进去等于把没看懂的利空伪装成无害——比不写更危险。宁可让这条新闻没进选股，
    # 也不能让质量层以为「确认过了，没有利空」。
    rows = [r for r in rows if r.get("raw")]
    ok = len(rows)
    logger.info("快评完成：成功 %d/%d 条（失败的未写入）", ok, len(picked))
    if not ok:
        logger.error("全部失败，不写文件——让选股侧退回 T-1 新闻")
        raise SystemExit(3)

    save_analysis_parquet(pd.DataFrame(rows, columns=ANALYSIS_SCHEMA), collect_date, OUTPUT_DIR)


if __name__ == "__main__":
    main()
