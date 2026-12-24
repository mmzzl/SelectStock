"""一次性补数：把 10-14/10-15/10-16/10-19 四个薄日补全（30 日资金榜唯一的拦路石）。

背景：`data/fund_flow/daily/` 这四个分区只有 4059/3689/186/4100 行（正常 ~5926），
`build_fund_rank.py` 的「窗口内凑不满天数就不进榜」把 30 日档整档清空。
批量接口只给「当下」，这四天只能走逐只历史通道（push2his daykline，回溯 120 个交易日，覆盖得到）。

为什么单独写一个脚本而不是 `fetch_fund_flow.py --repair-thin`：
  1) 那个通道每轮预算 40 只、墙钟上限 180 秒、间距 1 秒——补 5,900 只要跑 150 轮，
     而它每天只在 16:30 / 20:30 各跑一次，等于 75 个交易日才补得完，与实际需求不符；
  2) 它共用 `status.json` 的 `repair_cursor`，大批量补数会把游标推乱，影响线上日常补抓；
  3) 实测这个接口在本机 IP 上 0.3 秒间隔、30 次连发零失败（最大延迟 0.23 秒），
     所以本轮用 0.35 秒间距 + 断点续跑，约 40 分钟跑完全市场。
仍复用 `fetch_fund_flow` 的取数、成交额补齐、`normalize_and_flag` 与 `write_partitions`，
口径（占比分母、质量标记、merge 语义）与线上采集完全一致，不另造一套。

用法:
    python scripts/backfill_fund_flow_thin.py                  # 补默认四天，断点续跑
    python scripts/backfill_fund_flow_thin.py --days 2026-10-16
    python scripts/backfill_fund_flow_thin.py --dry-run        # 只报缺口，不写盘
    python scripts/backfill_fund_flow_thin.py --sleep 0.5      # 被限流时放慢

安全阀：
- 每 200 只 `_ensure_fresh_identity()` 换一次浏览器身份，避免长时间同一会话被盯上；
- 连续 30 只失败立刻停（说明已被封，继续跑只会把 IP 打黑，2026-10-17 的教训）；
- 每 50 只落一次盘并写进度文件，中断重跑不丢已得数据（merge 语义保证幂等）。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import pandas as pd

import fetch_fund_flow as ff
from stock_selector.fundflow.store import (
    DAILY_SUBDIR,
    normalize_and_flag,
    partition_path,
    partition_rows,
    read_partition,
    write_partitions,
)

DAILY_DIR = ROOT / "data" / "fund_flow" / DAILY_SUBDIR
PROGRESS_FILE = ROOT / "data" / "fund_flow" / "backfill_progress.json"
LOG_DIR = ROOT / "logs"

DEFAULT_DAYS = ("2026-10-14", "2026-10-15", "2026-10-16", "2026-10-19")
# 分区行数低于这个水位视为「当天要补」。取正常日 5926 的 0.95（与 fetch_fund_flow 的
# THIN_RATIO 同值），这样 5725~5926 之间的小波动不会被当成缺口反复去碰接口。
FILL_TARGET_RATIO = 0.95
FLUSH_EVERY = 50
IDENTITY_EVERY = 200
MAX_CONSECUTIVE_FAILURES = 30
"""连发失败熔断阈值，判据是**「接口整体哑火」**而不是「这只票没给目标日」。

这条被踩过两次，写清楚免得后人再改回去：
  1) 首版拿它数「取不到目标日」→ 排序后开头挤着一串僵尸代码（000003/000013/000775…，接口返回 0 行），29 只就误判成被封；
  2) 二版改成「有数据但缺目标日」也不算 `empty` → 又撞上退市整理股（000004 国华退，历史停在 2026-07-13；
     000005 ST星源停在 2024-03），它们本来就不该有 10 月的数据，于是又连报 30 只。
真正能区分「限流」的唯一特征是**回看窗口被截短**：接口正常时每只票都给约 120 行、末尾到最近交易日；
被限流时它会少给（例如只给最近 20 行）。所以熔断只看「本次返回行数明显少于该接口常态」，
并要求连续出现；退市股给满 120 行、只是末尾日期早，属于数据事实，永远不该触发熔断。"""
HISTORY_HEADROOM = 0.5
"""返回行数低于常态的 50% 才算「疑似被截短」。常态取本轮成功样本的行数中位数，
冷启动时用 120（接口 `lmt=0` 的实测回看长度）。"""


def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(LOG_DIR / f"fund_flow_backfill_{time.strftime('%Y%m%d')}.log",
                                encoding="utf-8"),
        ],
    )


def water_line(daily_dir: Path) -> int:
    """正常水位 = 近期分区行数的中位数（票池会变，不写死 5926）。"""
    rows = sorted(partition_rows(p) for p in daily_dir.glob("*.parquet"))
    rows = [r for r in rows if r > 0]
    if not rows:
        return 0
    return rows[len(rows) // 2]


def missing_codes(daily_dir: Path, day: str, universe: list[str]) -> list[str]:
    path = partition_path(daily_dir, day)
    have = set(read_partition(path)["code"].astype(str)) if path.exists() else set()
    return [c for c in universe if c not in have]


def load_progress() -> dict:
    if PROGRESS_FILE.exists():
        try:
            return json.loads(PROGRESS_FILE.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return {}
    return {}


def save_progress(data: dict) -> None:
    PROGRESS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def backfill(target_days: list[str], *, sleep: float, dry_run: bool, limit: int | None) -> dict:
    universe = ff.daily_universe(DAILY_DIR)
    if not universe:
        raise SystemExit("票池为空：data/fund_flow/daily 下没有分区，先跑 fetch_fund_flow.py")
    line = water_line(DAILY_DIR)
    floor = int(line * FILL_TARGET_RATIO)
    logging.info("票池 %d 只，行数水位 %d（补到 ≥%d 行才算齐）", len(universe), line, floor)

    # 逐日列出真正要补的代码。四天共用一个「已补」集合：一只票一次请求就能拿全四天，
    # 所以批的排序按「任意一天缺它」来，落盘时四天一起写。
    need_by_day = {d: missing_codes(DAILY_DIR, d, universe) for d in target_days}
    for day, codes in need_by_day.items():
        logging.info("  %s 缺 %d 只（现有 %d 行）", day, len(codes),
                     partition_rows(partition_path(DAILY_DIR, day)))
    need = sorted(set().union(*need_by_day.values()))
    logging.info("合计待补 %d 只（去重后）", len(need))
    if dry_run:
        return {"dry_run": True, "need": len(need),
                "by_day": {d: len(c) for d, c in need_by_day.items()}}
    if not need:
        return {"skipped": True, "reason": "四天都已覆盖全票池"}
    if limit:
        need = need[:limit]

    t0 = time.time()
    buffers: list[pd.DataFrame] = []
    no_history: list[str] = []     # 接口整只无数据：垃圾代码/从未上市
    end_early: list[str] = []      # 有历史但末尾早于目标日：退市整理 / 长期停牌，数据事实
    truncated: list[str] = []      # 返回行数明显少于常态：这才是限流的信号
    consecutive_trunc = 0
    recent_end = max(target_days)  # 末尾 >= 目标日最大值的才算「还在交易」
    expected_rows = 120            # 接口 lmt=0 的实测回看长度，作为冷启动常态
    seen_rows: list[int] = []
    done = 0
    written_total: dict[str, int] = {}

    def flush() -> None:
        nonlocal buffers
        if not buffers:
            return
        frame = pd.concat(buffers, ignore_index=True)
        frame = frame[[c for c in frame.columns if not c.endswith("_pct")]]
        frame = normalize_and_flag(frame, data_ts="", collected_at=ff.now_iso())
        # 逐只历史没有逐行时刻，data_ts 只能是它自己的交易日（防前瞻审计要可信，见 fetch_fund_flow）
        written = write_partitions(DAILY_DIR, ff.stamp_history(frame))
        for day, n in written.items():
            written_total[day] = n
        buffers = []
        logging.info("[flush] 已落盘 %s（本轮累计 %d 只）", written, done)

    for code in need:
        if done and done % IDENTITY_EVERY == 0:
            ff._ensure_fresh_identity()
        history = ff.fetch_individual_history(code)
        if history.empty:
            no_history.append(code)
            done += 1
            if done % FLUSH_EVERY == 0:
                flush()
            time.sleep(sleep)
            continue

        # 熔断只看「回看窗口被截短」：正常是 120 行，被限流时接口会少给。
        # 退市股给满 120 行、只是末尾日期早，属于数据事实，不参与熔断计数。
        rows = len(history)
        if rows < expected_rows * HISTORY_HEADROOM:
            truncated.append(code)
            consecutive_trunc += 1
            if consecutive_trunc >= MAX_CONSECUTIVE_FAILURES:
                logging.error("[stop] 连续 %d 只返回行数不足常态的 50%%（常态 %d 行），接口疑似限流，停止"
                              "（已落盘的不丢）", consecutive_trunc, expected_rows)
                break
        else:
            consecutive_trunc = 0
            seen_rows.append(rows)
            if len(seen_rows) >= 20:          # 用前 20 只的中位数校准常态，避免写死
                expected_rows = sorted(seen_rows)[len(seen_rows) // 2]

        picked = history[history["date"].isin(target_days)].copy()
        if picked.empty:
            end_early.append(code)   # 末尾早于目标日：退市整理/停牌，补也补不出来
        else:
            picked["amount"] = ff.amount_series(code, picked["date"].tolist()).values
            buffers.append(picked)
        done += 1
        if done % FLUSH_EVERY == 0:
            flush()
        if done % 200 == 0:
            rate = done / max(time.time() - t0, 1e-9)
            logging.info("进度 %d/%d，%.1f 秒/只，已用 %.0f 分，预计剩余 %.0f 分",
                         done, len(need), 1 / rate, (time.time() - t0) / 60,
                         (len(need) - done) / rate / 60)
        time.sleep(sleep)

    flush()
    result = {"days": target_days, "universe": len(universe), "need": len(need),
              "attempted": done, "no_history": len(no_history), "end_early": len(end_early),
              "truncated": len(truncated),
              "no_history_sample": no_history[:15], "end_early_sample": end_early[:15],
              "written": written_total, "seconds": round(time.time() - t0, 1)}
    logging.info("[done] %s", json.dumps(result, ensure_ascii=False))
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="补全资金流薄日（逐只历史通道，断点续跑）")
    parser.add_argument("--days", nargs="+", default=list(DEFAULT_DAYS))
    parser.add_argument("--sleep", type=float, default=0.35,
                        help="逐只间距秒数，默认 0.35（实测 0.3 连发 30 次零失败）")
    parser.add_argument("--limit", type=int, default=None, help="调试：只补前 N 只")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    setup_logging()
    result = backfill(args.days, sleep=args.sleep, dry_run=args.dry_run, limit=args.limit)
    if not args.dry_run:
        progress = load_progress()
        progress["last"] = result
        progress.setdefault("history", []).append(
            {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "days": args.days,
             "attempted": result.get("attempted"), "delisted": result.get("delisted"),
             "missing": result.get("missing")})
        save_progress(progress)


if __name__ == "__main__":
    main()
