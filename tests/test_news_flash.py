"""盘前新闻快评：只分析命中候选票的当天新闻、按 news_id 合并、全失败不写空文件。"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import news_flash  # noqa: E402


def test_relevant_keeps_only_candidate_hints():
    items = [
        {"news_id": "1", "title": "命中", "hints": [{"code": "600001"}, {"code": "BK0001"}]},
        {"news_id": "2", "title": "无关", "hints": [{"code": "000999"}]},
        {"news_id": "3", "title": "纯字符串口径也兼容", "hints": ["600001"]},
    ]
    out = news_flash.relevant(items, {"600001"})
    # 板块码不是候选票；dict 与纯字符串两种 hints 口径都要认
    assert [n["news_id"] for n in out] == ["1", "3"]


def test_relevant_degrades_to_all_when_no_candidates():
    items = [{"news_id": "1", "hints": []}, {"news_id": "2", "hints": ["000999"]}]
    assert news_flash.relevant(items, set()) == items


def test_failed_analysis_rows_are_dropped_not_written(monkeypatch, tmp_path):
    """失败行必须丢掉：analyze_news 的空 bearish 占位会被质量层当成「确认无害」。"""
    rows = [
        {"news_id": "ok", "raw": "{...}", "bearish": [{"code": "600001", "score": -5}]},
        {"news_id": "fail", "raw": "", "bearish": []},
    ]
    seen: dict = {}
    monkeypatch.setattr(news_flash, "today_items", lambda *a, **k: [
        {"news_id": "ok", "title": "ok", "hints": [{"code": "600001"}]},
        {"news_id": "fail", "title": "fail", "hints": [{"code": "600001"}]},
    ])
    monkeypatch.setattr(news_flash, "candidate_codes", lambda: {"600001"})
    monkeypatch.setattr(news_flash, "connect_mongo", lambda cfg: None)
    monkeypatch.setattr(news_flash, "load_config", lambda: {"llm": {}, "mongodb": {}})
    monkeypatch.setattr(news_flash, "get_client", lambda cfg: None)
    monkeypatch.setattr(news_flash, "analyze_news",
                        lambda cfg, news, **kw: rows[0] if news["news_id"] == "ok" else rows[1])
    monkeypatch.setattr(news_flash, "save_analysis_parquet", lambda df, date, out: seen.setdefault("df", df))
    news_flash.OUTPUT_DIR = tmp_path
    news_flash.main([])
    assert list(seen["df"]["news_id"]) == ["ok"]


def test_today_items_filters_by_publish_time(monkeypatch):
    monkeypatch.setattr(news_flash, "connect_mongo", lambda cfg: {"news": object()})
    monkeypatch.setattr(news_flash, "fetch_news", lambda col, days, limit, name_maps: [
        {"news_id": "1", "publish_time": "2026-11-20 10:00:00"},
        {"news_id": "2", "publish_time": "2026-11-19 22:00:00"},
    ])
    out = news_flash.today_items({}, limit=100, name_maps=None)
    assert [n["news_id"] for n in out] == ["1"]
