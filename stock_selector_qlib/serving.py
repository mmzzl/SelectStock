"""qlib 打分服务：短窗 Alpha158 + 落盘模型 → 当日分数。不训练、不读全历史。

口径必须与 scripts/qlib_run.py 逐字对齐，所以这里不重新定义任何常量：
LABEL / 面板目录 / Alpha158 配置都从那个脚本 import（Celery 任务先用过同一套
sys.path 手法引 scripts/backtest_main.py）。

内存：Alpha158 最长滚动窗口是 60 日，取 WARMUP_DAYS 根 K 线足够让最后一个交易日的
158 个因子和全历史算法一致；300 只 × 130 天 ≈ 3.9 万行，比训练段的千万行小两个数量级。
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pandas as pd

from stock_selector_qlib import artifacts, entry_quality, guardrails, pref

logger = logging.getLogger("qlib_serving")
# 每天靠这一条 INFO 确认「真的给整个名单打了分、几只进榜、耗时多少」，而模块自建的 logger
# 没有 handler 时，logging 的 lastResort 只放 WARNING 以上 ⇒ 这条会被静默丢掉（2026-10-19 04:2x
# 上线复验时就是这样：预热跑完了，日志里只有 qlib 自己的计时行）。补一个 stderr handler，
# 并关掉 propagate，避免 uvicorn 之后接管根 logger 时同一行打两遍。
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stderr)
    _handler.setFormatter(logging.Formatter("[%(levelname)s %(asctime)s] %(message)s"))
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False

REPO = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

# Alpha158 的滚动窗口最长 60 日，留一倍余量让首行也是「看过足够多历史」的状态
WARMUP_DAYS = 130
DEFAULT_TOPK = int(os.environ.get("QLIB_TOPK", "30"))
# 打分名单的来源：model=模型产物里冻结的 pool.txt（训练段流动性前 300，历史口径）；
# universe=data/qlib/universe.txt（scripts/qlib_daily_universe.py 每天按规则重算的全市场名单）
POOL_SOURCE = os.environ.get("QLIB_POOL_SOURCE", "model")
UNIVERSE_FILE = REPO / "data" / "qlib" / "universe.txt"
# 全市场约 5,000 只一次算会吃 2.5 GB 以上，切批送因子引擎；打分/归一化都是逐行运算，
# 切批与整批逐位等价（rank 在拼回之后才算），已经用 300 只的池验过
SCORE_CHUNK = int(os.environ.get("QLIB_SCORE_CHUNK", "1000"))
# 一行因子里 NaN 超过这个数，说明这只票的窗口根本没被行情填满（长停牌/刚上市/日线断档），
# 归一化会把这些格子填成 0，模型就得到一个「看起来中性」的假分数——这类票不进榜，只计数
MAX_NAN_FACTORS = int(os.environ.get("QLIB_MAX_NAN", "20"))

_cache: dict = {}
_cache_lock = threading.Lock()
# 单飞锁：全市场冷打分要几百秒、约 1 GB，两个请求各算一遍会把内存翻倍、把 earlyoom 叫醒。
# 拿锁后再看一次缓存，排队的人直接命中前一个人的结果。
_score_lock = threading.Lock()
_warming = False
_qlib_ready = False
# (日历文件的 mtime_ns, 大小, 解析出来的日期表)：面板每天增量更新后文件必变，靠这个键决定重读
_calendar_cache: tuple[int, int, list[str]] | None = None


def init_qlib(provider_uri: str | None = None) -> None:
    """幂等初始化 qlib 数据层（服务进程只读 bin 面板，不碰 mlflow）。"""
    global _qlib_ready
    with _cache_lock:
        if _qlib_ready:
            return
        import qlib
        from qlib.constant import REG_CN

        qlib.init(provider_uri=str(provider_uri or _qlib_dir()), region=REG_CN, kernels=1,
                  expression_cache=None, dataset_cache=None)
        _qlib_ready = True


def _qlib_dir() -> Path:
    from qlib_run import QLIB_DIR  # 面板目录的唯一出处

    return Path(os.environ.get("QLIB_PROVIDER_URI", str(QLIB_DIR)))


def calendar_dir() -> Path:
    return _qlib_dir() / "calendars"


def calendar() -> list[str]:
    """交易日历直接读 calendars/day.txt，按 (mtime, 大小) 决定要不要重读。

    为什么不走 qlib.data.D.calendar()：那条结果在进程内缓存一小时（qlib 的
    mem_cache_expire=3600），而收盘后的增量更新恰恰就是往这个文件里追加一天。
    常驻进程在这一小时里会坚持认为「今天还不是交易日」，选股名单停在昨天。
    """
    global _calendar_cache
    path = calendar_dir() / "day.txt"
    st = path.stat()
    key = (st.st_mtime_ns, st.st_size)
    with _cache_lock:
        if _calendar_cache is not None and _calendar_cache[:2] == key:
            return _calendar_cache[2]
    if not path.exists():
        raise RuntimeError(f"qlib 面板没有交易日历文件：{path}（先跑 dump_all）")
    with path.open() as fp:
        days = [line.strip()[:10] for line in fp if line.strip()]
    if not days:
        raise RuntimeError(f"qlib 面板的交易日历是空的：{path}")
    with _cache_lock:
        _calendar_cache = (key[0], key[1], days)
    return days


def refresh() -> dict:
    """面板刚写完时清掉进程内缓存，让常驻服务认账新的交易日。

    为什么必须显式清：除了上面那个自己管自己的日历文件缓存，qlib 内部把
    D.calendar()/D.instruments()/表达式 的结果都存在 MemCache（H）里，过期前要一小时。
    根调度器是普通用户跑的，重启不了本进程（supervisorctl 要 root），所以只能自己清。
    """
    global _qlib_ready, _calendar_cache
    with _cache_lock:
        _cache.clear()
    _calendar_cache = None
    from qlib.data.cache import H

    H.clear()
    _qlib_ready = False
    init_qlib()
    days = calendar()
    logger.info("qlib 缓存已刷新：日历 %d 天，最后一天 %s", len(days), days[-1])
    return {"calendar_days": len(days), "calendar_end": days[-1], "model": artifacts.load().describe()}


def raw_features(pool: list[str], beg: str, end: str) -> pd.DataFrame:
    """未归一化因子超集：Alpha158 + 批次N(tf_) + 批次O(so_)，175 列。

    打分固定用超集：normalize 按 art.columns 取训练时的列子集，
    base/trend/style/full 四代 artifact 在这里共用一个取数路径不漂移。
    """
    from qlib_run import LABEL

    from .alpha_style import Alpha158Full

    handler = Alpha158Full(
        instruments=list(pool),
        start_time=beg,
        end_time=end,
        # 服务段不做 fit（归一化用的是训练段存下来的 mean/std），这两个参数只是 handler 必填项
        fit_start_time=beg,
        fit_end_time=end,
        label=[LABEL],
        infer_processors=[],
        learn_processors=[],
    )
    return handler.fetch(col_set="feature")


def normalize(frame: pd.DataFrame, art: artifacts.Artifacts) -> np.ndarray:
    """复刻训练期的 RobustZScoreNorm(clip_outlier=True) + Fillna(0)：
    (X-mean)/std → clip(−3,3) → NaN 填 0。顺序不能换，clip 之前/之后的 NaN 行为不同。"""
    missing = [c for c in art.columns if c not in frame.columns]
    if missing:
        raise RuntimeError(f"因子缺列 {missing[:5]}（共 {len(missing)} 个），与训练产物不一致")
    X = frame.reindex(columns=art.columns).to_numpy(dtype="float64", copy=True)
    X = (X - art.mean) / art.std
    X = np.clip(X, -3.0, 3.0)
    X[np.isnan(X)] = 0.0
    return X


# 用户交易权限（2026-10-26 拍板）：科创板 688/689、创业板 300/301 没有开通，
# 推荐了也买不了。在 score_pool 源头剔，名单/名次/回测共用同一份名单。
BOARD_EXCLUDE = ("688", "689", "300", "301")


def board_excluded(inst: str) -> bool:
    """SH688498/SZ300308 这类 8 位交易所前缀码与 6 位裸码都能判。"""
    return (inst[2:5] if len(inst) >= 8 else inst[:3]) in BOARD_EXCLUDE


def score_pool(art: artifacts.Artifacts) -> list[str]:
    """今天给哪些票打分。universe 模式读每天重算的全市场名单，model 模式沿用训练池。

    板块过滤在源头做（2026-10-26 拍板）：科创板 688/689、创业板 300/301 用户没有交易
    权限，推荐了也买不了；名单/名次/回测三层共用本名单，避免回测与线上各说各话。
    """
    if POOL_SOURCE == "universe":
        if not UNIVERSE_FILE.exists():
            raise RuntimeError(f"QLIB_POOL_SOURCE=universe，但没有 {UNIVERSE_FILE}"
                               "（先跑 scripts/qlib_daily_universe.py）")
        syms = [line.strip() for line in UNIVERSE_FILE.read_text(encoding="utf-8").splitlines()
                if line.strip()]
        if not syms:
            raise RuntimeError(f"{UNIVERSE_FILE} 是空名单")
        return [s for s in syms if not board_excluded(s)]
    return [s for s in art.pool if not board_excluded(s)]


def score_frame(art: artifacts.Artifacts, beg: str | None = None,
                end: str | None = None, pool: list[str] | None = None,
                chunk: int | None = None) -> tuple[pd.Series, dict]:
    """给 [beg, end] 区间内票池每只股票打分，返回 (datetime, instrument) 两层索引的 Series 和计数。

    切批只为了压内存：normalize 是逐行、predict 是逐行，批次之间没有横截面运算，
    所以切批结果与整批一次算逐位一致（名次在拼回之后才排）。
    """
    days = calendar()
    end = end or days[-1]
    if end not in days:
        raise RuntimeError(f"结束日 {end} 不在 qlib 交易日历里")
    idx = days.index(end)
    beg = beg or days[max(0, idx - WARMUP_DAYS + 1)]
    pool = list(pool or score_pool(art))
    chunk = chunk or SCORE_CHUNK
    parts: list[pd.Series] = []
    thin = missing = 0
    for start in range(0, len(pool), chunk):
        batch = pool[start:start + chunk]
        frame = raw_features(batch, beg, end)
        keep = frame.isna().sum(axis=1) <= MAX_NAN_FACTORS
        thin += int((~keep).sum())
        if not keep.any():
            missing += len(batch)
            continue
        kept = frame[keep]
        parts.append(pd.Series(art.booster.predict(normalize(kept, art)), index=kept.index))
    pred = pd.concat(parts).reorder_levels(["datetime", "instrument"]).sort_index()
    stats = {"pool": len(pool), "chunk": chunk, "thin_rows": thin, "no_row": missing,
             "scored": int(len(pred)), "max_nan": MAX_NAN_FACTORS}
    return pred, stats


# ---------------------------------------------------------------------------
# 名单护栏（薄流动 / 拉升后阴跌）：定义在 stock_selector_qlib/guardrails.py，与回测四臂同源
# ---------------------------------------------------------------------------
# 往回看的 K 线数：妖痕要在 71 根里找 20 日拉升，流动性要 20 日均额，取最大再加拉升步长
GUARD_WARM = max(guardrails.SPIKE_SPAN, guardrails.AMT_WINDOW) + guardrails.SPIKE_STEP


def guardrails_enabled() -> bool:
    """总开关：环境变量 `QLIB_GUARDRAILS=off` 就整个关掉（读一次调一次，改环境不用改代码）。"""
    return os.environ.get("QLIB_GUARDRAILS", "on").strip().lower() not in ("off", "0", "false", "no")


def _judge(flags: pd.Series, tail: pd.Series) -> pd.Series:
    """把护栏判定对齐到名单上：判不了（NaN / 这只票不在护栏表里）一律算「不拦」。"""
    if flags is None or len(flags) == 0:
        return pd.Series(False, index=tail.index)
    hit = pd.to_numeric(flags, errors="coerce").reindex(tail.index).fillna(0.0)
    return hit.astype(bool)


THIN_REASON = "薄流动"
YAO_REASON = "拉升后阴跌"


def apply_guardrails(tail: pd.Series, thin: pd.Series, yao: pd.Series) -> tuple[pd.Series, dict]:
    """当日名单上的两条护栏。

    `tail` 是当日全池分数（index=代码，已按分数降序）。返回剔过之后的分数和计数；
    计数里带 `guard_notes`（代码 → 被谁拦、拦之前排第几），持仓页查名次时要靠它解释
    「明明在池里、也打了分，名单上怎么没有」。
    """
    stats = {"guard_thin": 0, "guard_yao": 0, "guard_dropped": 0, "guard_notes": {},
             "guard_off": False}
    if not guardrails_enabled():
        stats["guard_off"] = True
        return tail, stats
    t, y = _judge(thin, tail), _judge(yao, tail)
    stats["guard_thin"], stats["guard_yao"] = int(t.sum()), int(y.sum())
    hit = t | y
    stats["guard_dropped"] = int(hit.sum())
    order = {code: position + 1 for position, code in enumerate(tail.index)}
    stats["guard_notes"] = {
        code: {"rank_raw": order[code],
               "reason": "、".join(w for w, on in ((THIN_REASON, t[code]), (YAO_REASON, y[code])) if on)}
        for code in tail.index[hit]}
    return tail[~hit], stats


def guardrail_flags(date: str, pool: list[str]) -> tuple[pd.Series, pd.Series]:
    """往回取 GUARD_WARM 根 K 线，算出 `date` 那天两条护栏的判定（布尔 Series，index=代码）。

    面板停在别的日子就直接报错：护栏读的是行情，行情迟一天，判定就是拿昨天挡今天。
    """
    import qlib.data

    days = calendar()
    beg = days[max(0, days.index(date) - GUARD_WARM)]
    frame = qlib.data.D.features(list(pool), ["$close", "$amount"], start_time=beg, end_time=date)
    if frame is None or frame.empty:
        raise RuntimeError(f"护栏要的两项行情（{beg}→{date}，{len(pool)} 只）一行都没取到")
    wide = {}
    for field in ("$close", "$amount"):
        w = frame[field].unstack("instrument")
        w.index = pd.to_datetime(w.index)
        wide[field] = w.sort_index()
    thin = guardrails.thin_liquidity(wide["$amount"])
    yao = guardrails.spike_fade(wide["$close"])
    if str(thin.index[-1])[:10] != date:
        raise RuntimeError(f"护栏面板最后一天是 {thin.index[-1]}，不是打分日 {date}")
    return thin.iloc[-1], yao.iloc[-1]


def guard_notes() -> dict:
    """最近一次打分里被护栏挡下的票（代码 → {rank_raw, reason}）；没开护栏时是空表。"""
    with _cache_lock:
        return dict(_cache.get("guard") or {})


_alerted_news_dates: set[str] = set()


def alert_news_stale(date: str, used_date: str) -> bool:
    """当天盘前新闻快评没落盘、退回了旧闻时推一条钉钉，同一天只推一次。"""
    with _cache_lock:
        if date in _alerted_news_dates:
            return False
        _alerted_news_dates.add(date)
    text = (f"{date} 盘前新闻快评没赶上，入场质量层退回了 {used_date or '更早'} 的新闻。\n"
            "当天新到的利好/利空没进选股。查 scripts/news_flash.py 的调度与日志；"
            "LLM 全失败时它会以退出码 3 收场并保留旧文件，这是预期的降级，不是选股崩了。")
    try:
        _send_alert("选股新闻降级提醒", text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("新闻降级告警发不出去：%s", exc)
    return True


def quality_notes() -> dict:
    """最近一次打分里被入场质量层挡下的票（代码 → reason）；关掉时是空表。"""
    with _cache_lock:
        return dict(_cache.get("quality_notes") or {})


class RankingNotReady(RuntimeError):
    """当日全票池的分数还没算好，而这条调用明确说了「不等」。

    为什么要专门有这么个异常而不是让它慢慢算：`/api/selector/rank` 是持仓页**同步在等**的接口
    （App 侧 60 秒、后端 120 秒），而放开全市场之后第一次冷打分要几百秒。把它打死的方式是
    让 App 显示「都没上榜」——那是假结论。未就绪必须是看得见的一个状态。
    """


# 进榜只数低于名单的这个比例 = 面板那天有成片缺日线，名单只剩半个市场（2026-10-22 实测
# 沪市 1,326 只整天空着，1,554/2,882 = 54% 照样出得出名单）。上游那条覆盖率告警是自己数的，
# 这里数的是「真正进了榜的只数」，两者不重复：因子算不出来、整批无数据都只会在这里露出来。
RANK_MIN_RATIO = float(os.environ.get("QLIB_RANK_MIN_RATIO", "0.8"))
# 已经报过的交易日：预热、/health、每次冷请求都会走这里，同一天刷屏等于没人看
_alerted_dates: set[str] = set()


def ranking_coverage_problem(date: str, ranked: int, pool: int,
                             min_ratio: float = RANK_MIN_RATIO,
                             label: str = "打分进榜") -> dict | None:
    """进榜只数明显少于名单时给出读数（含分子分母），否则 None。名单为空不判（上游是硬错）。"""
    if pool <= 0:
        return None
    ratio = ranked / pool
    if ratio >= min_ratio:
        return None
    return {"date": date, "ranked": ranked, "pool": pool, "label": label,
            "ratio": round(ratio, 3), "min_ratio": min_ratio}


def bar_coverage_problem(date: str, with_bar: int, pool: int,
                         min_ratio: float = RANK_MIN_RATIO) -> dict | None:
    """**闸门前**的行情覆盖：名单里有多少只那天真的落在面板上。

    为什么不能只看「打分进榜 x/y」：主榜有人群闸门（涨幅≥5%）后，分母 y 已经被闸门缩到
    几只，2/3、3/3 这种读数永远 ≥ 下限、永远不响。2026-11-02 就是这么静默过去的——
    日线只落库 595/6922 只，池内 42/900 只有柱子，榜上出 2 只，日志看着却像正常。
    """
    return ranking_coverage_problem(date, with_bar, pool, min_ratio=min_ratio,
                                    label="当日面板有日线")


def _send_alert(title: str, text: str) -> None:
    """钉钉运维群。scripts/ 已经在本模块开头加进 sys.path，与 16:00 那条链路同一个机器人。"""
    import alert_pusher

    name, url, secret = alert_pusher.resolve_webhook(alert_pusher.DINGTALK, "ding_ops")
    alert_pusher.send(alert_pusher.DINGTALK, url, secret, title, text)


def alert_ranking_coverage(problem: dict | None) -> bool:
    """把打分覆盖问题推出去，同一天只推第一条。返回 True = 这条真的发了。"""
    if not problem:
        return False
    label = problem.get("label", "打分进榜")
    with _cache_lock:
        if problem["date"] in _alerted_dates:
            return False
        _alerted_dates.add(problem["date"])
    head = (f"{problem['date']} {label} {problem['ranked']}/{problem['pool']} 只"
            f"（{problem['ratio'] * 100:.1f}%，下限 {problem['min_ratio'] * 100:.0f}%）\n")
    if "日线" in label:
        text = head + ("面板那天大面积没柱子：先看 scripts/kline_spider.py 那轮的 "
                       "success/skipped/failed（skipped 里混着「主源回 200 但没给数据」），"
                       "再把缺的那几天增量回补进面板。\n"
                       "行情没到齐时，主榜的人口闸门只会从少数有柱子的票里挑，榜上只剩几只＝缺数的必然结果，"
                       "别当全市场结论用。")
    else:
        text = head + ("先查 scripts/qlib_update_bin.py 那条日线覆盖率读数：多半是行情迟到、面板那天留了空洞，"
                       "下一次增量会自动回补。\n这份名单只覆盖了部分市场，别当全市场结论用。")
    try:
        _send_alert("qlib 打分覆盖异常", text)
    except Exception as exc:  # noqa: BLE001 - 告警发不出去也不能把榜单带崩
        logger.warning("打分覆盖告警发不出去：%s", exc)
    return True


def _cached_rows(key: tuple) -> list[dict] | None:
    with _cache_lock:
        return list(_cache["rows"]) if _cache.get("key") == key else None


def day_ranking(refresh: bool = False, wait: bool = True) -> list[dict]:
    """最近一个交易日的分数与名次（不含价格）。同一天内命中缓存。

    名次是分数降序的位次，所以「今日名单」= 前 topk 条、「某只票排第几」= 在这张表里查一行，
    两者共用同一次打分。以前缓存键里带着 topk，名单和查名次会各算一遍全池因子。

    **出榜人口跟着线上模型自己的口径走**（`population_gate`）：模型 meta 带 `rule_spec`/
    `event_spec`（低吸臂）时，先按「当日涨幅 ≥ 闸门」把打分名单筛窄再打分，之后的名次、
    分位、板榜切片、持仓页查名次全在同一张筛过的人群里说——这条表就是唯一的人口口径。
    老臂（没有 spec）一个字都不变：整个票池排序。

    `wait=False`：缓存没命中就抛 `RankingNotReady`，不在这条调用里算几百秒（同步接口用）；
    `wait=True`（默认，给 17:30 那条后台作业用）：在 `_score_lock` 上排队，让同一时刻只有
    一个人在算全池。
    """
    art = artifacts.load()
    init_qlib()
    date = calendar()[-1]
    key = (art.run_id, date)
    if not refresh:
        rows = _cached_rows(key)
        if rows is not None:
            return rows
        if not wait:
            raise RankingNotReady(f"{date} 的全票池打分还在计算中，稍后再查名次")
    with _score_lock:
        # 拿到锁之后再看一次：排队这几分钟里，前一个人多半已经把结果放好了
        if not refresh:
            rows = _cached_rows(key)
            if rows is not None:
                return rows
        started = time.time()
        pool = score_pool(art)
        line = population_gate(art)
        chg: dict[str, float] = {}
        gate_pool = len(pool)   # 闸门前的名单：行情薄日要用它做分母，见 bar_coverage_problem
        bars: int | None = None
        if line is not None:
            # 筛在打分之前：臂只学过「今天涨过线」的那批票，把跌票喂给它就是在给它没学过的样本要答案
            pct = pct_of_day(pool, date)
            bars = sum(1 for v in pct.values() if v is not None)
            chg = {s: float(v) for s, v in pct.items() if v is not None and float(v) >= line}
            pool = [s for s in pool if s in chg]
            if not pool:
                logger.warning("qlib 主榜 %s：今天没有符合人群的票（模型 %s 的口径=当日涨幅 ≥+%.1f%%，"
                               "名单 %d 只一只没过线），出空榜——这是口径的正常结果，不是缺数",
                               date, art.run_id, line * 100, gate_pool)
                # 但「一只都没有」也可能是那天压根没几根柱子：薄日该报还是得报
                alert_ranking_coverage(bar_coverage_problem(date, bars, gate_pool))
                return []
        pred, score_stats = score_frame(art, end=date, pool=pool)
        day = pd.Timestamp(date)
        if not (pred.index.get_level_values("datetime") == day).any():
            raise RuntimeError(f"{date} 票池里没有可打分的股票（日线断档或票池过期）")
        # 同分必须按代码升序兜底：只按分数排序时，同分顺序取决于行情表/插入顺序，
        # 换台机器或换一次面板就可能换出另一个 #1，页面和台账都没法复现。
        tail = (pred.xs(day, level="datetime").sort_index()
                .sort_values(ascending=False, kind="mergesort"))
        raw_order = {inst: position + 1 for position, inst in enumerate(tail.index)}
        scored = len(tail)  # 护栏之前真正打到分的只数：覆盖率告警看的是它，不是剔过之后的数
        tail, guard = apply_guardrails(tail, *guardrail_flags(date, list(tail.index)))
        guard_stats = {k: v for k, v in guard.items() if k != "guard_notes"}
        # 入场质量层：把「涨到头」的票拦下/降权，再按调整分重排。放在护栏之后，
        # 两条护栏与它的判定互不干扰；关掉开关（QLIB_ENTRY_QUALITY=off）即逐位回到旧榜。
        model_scores = tail.copy()
        tail, quality = entry_quality.apply_entry_quality(tail, date)
        quality_stats = {k: v for k, v in quality.items() if k != "quality_notes"}
        # 当天新闻快评没赶上 ⇒ 退回 T-1 了，这件事必须说出来（不能静默用旧闻当今天用）
        if quality_stats.get("quality_news_stale"):
            alert_news_stale(date, quality_stats.get("quality_news_date", ""))
        total = len(tail)
        rows = [{
            "code": str(inst)[2:],
            "qlib_symbol": str(inst),
            "date": date,
            # score_raw 是模型原始分；score_adjusted 才是质量层扣分后的分（页面排序用它）
            "score_raw": float(model_scores[inst]),
            "score_adjusted": float(raw),
            # score 是给页面排序用的 0~1 分位，用「整只票池里的位置」而不是「名单内的名次」，
            # 否则 topk 一改分位数就变，前后两批结果没法比
            "score": float((total - position) / total),
            "rank": position + 1,
            # 护栏前的名次：被挡下的原始第一不会出现在 rows 里，但留下的票能说清自己原来第几
            "raw_rank": raw_order[inst],
            "universe": total,
            # 臂的人口涨幅随行带上：reason 与低吸价位块都要用它，不能到了 api 再猜
            "chg": chg.get(inst),
        } for position, (inst, raw) in enumerate(tail.items())]
        with _cache_lock:
            _cache["key"] = key
            _cache["rows"] = rows
            _cache["guard"] = {str(sym)[2:]: note for sym, note in guard["guard_notes"].items()}
            _cache["quality"] = dict(quality_stats)
            _cache["quality_notes"] = dict(quality["quality_notes"])
            _cache["stats"] = {**score_stats, **guard_stats, **quality_stats, "scored_names": scored,
                               "universe": total, "seconds": round(time.time() - started, 1),
                               "gate": line, "population": len(pool),
                               "gate_pool": gate_pool, "panel_bars": bars}
        gate_note = ("" if line is None else
                     f"；人群闸门 涨幅≥+{line * 100:.1f}%（{art.run_id} 自带口径，"
                     f"名单 {gate_pool} 只里当日有日线 {bars} 只、过线 {len(pool)} 只）")
        logger.info("qlib 打分 %s：%d/%d 只进榜（因子不足 %d 行、整批无数据 %d 只；护栏挡下 %d 只："
                    "薄流动 %d、拉升后阴跌 %d；入场质量拦下 %d 只），耗时 %.1f 秒%s",
                    date, total, score_stats["pool"], score_stats["thin_rows"], score_stats["no_row"],
                    guard_stats["guard_dropped"], guard_stats["guard_thin"],
                    guard_stats["guard_yao"], quality_stats.get("quality_vetoed", 0),
                    time.time() - started, gate_note)
        # 分数照样返回（半市场的名单也比没有强），但「只剩半个市场」这件事必须自己说出口。
        # 有闸门时两条读数一起看：闸门把分母缩到几只之后，「打分进榜 2/3」永远不响，
        # 真正的缺口在闸门**前面**（2026-11-02 那天榜上只剩 2 只就是这么静默过去的）。
        problems = [ranking_coverage_problem(date, scored, score_stats["pool"])]
        if bars is not None:
            problems.append(bar_coverage_problem(date, bars, gate_pool))
        problems = [p for p in problems if p]
        # 同一天只发一条（告警自带去重），发比例更差的那条——那才是原因所在
        alert_ranking_coverage(min(problems, key=lambda p: p["ratio"]) if problems else None)
        return rows


def warm_ranking() -> bool:
    """后台把当日榜单算出来填进缓存。返回 False = 已经有一个预热线程在跑，不重复起。

    起后台线程是为了让同步接口立刻回「未就绪」：冷打分要几百秒，把它放在 HTTP 请求里
    一定被超时打断，而打断后 App 拿到的是失败，不是「还没算好」。
    """
    global _warming
    with _cache_lock:
        if _warming:
            return False
        _warming = True
    threading.Thread(target=_warm_job, daemon=True, name="qlib-warm").start()
    return True


def _warm_job() -> None:
    global _warming
    try:
        day_ranking()
    except Exception:  # noqa: BLE001 - 预热失败不能带崩线程；下一次请求会再触发，且日志里有
        logger.exception("qlib 后台预热失败：榜单仍未就绪")
    finally:
        with _cache_lock:
            _warming = False


def last_score_stats() -> dict:
    """最近一次打分的计数，给 /health 用：放开全市场之后，「进了多少只、为什么少」必须看得见。"""
    with _cache_lock:
        return dict(_cache.get("stats") or {})


def latest_scores(topk: int = DEFAULT_TOPK, refresh: bool = False) -> list[dict]:
    """最近一个交易日的选股名单（前 topk 只，补上基准日收盘价）。"""
    rows = [dict(row) for row in day_ranking(refresh)[:topk]]
    if rows:
        closes = _closes([row["qlib_symbol"] for row in rows], rows[0]["date"])
        for row in rows:
            row["price"] = closes.get(row["qlib_symbol"])
        # 原始第一被护栏挡下时，名单上的护栏后第一要能说清「谁被谁挡了」；
        # 否则页面只看到第 1 名换了一只票，却不知道原第一根本没进名单。
        blocked_top = next(({"code": str(sym), **note}
                            for sym, note in guard_notes().items()
                            if note.get("rank_raw") == 1), None)
        if blocked_top:
            rows[0]["guard_blocked_top"] = blocked_top
    return rows


def board_scores(topk: int = DEFAULT_TOPK, refresh: bool = False) -> list[dict]:
    """今日板票的模型分切片（板后低吸榜的数据源，2026-10-29 用户拍板「必须通过模型进榜」）。

    行集 = day_ranking()（两条护栏已挡在前面）再按「当日涨停」过滤——过滤用的是
    base_columns.is_limit_up 同一函数，与价位块规则价同源；名次 = 模型分在板内的名次。
    这是模型自己的分数换个人群切，不是往名单里塞票。board_pct 随行带上，页面上要能
    说清这只票今天板在多少。
    """
    from stock_selector.features.base_columns import is_limit_up

    rows = day_ranking(refresh)
    if not rows:
        return []
    pcts = pct_of_day([r["qlib_symbol"] for r in rows], rows[0]["date"])
    board_rows = []
    for r in rows:
        p = pcts.get(r["qlib_symbol"])
        if p is None or not is_limit_up(r["code"], p * 100):
            continue
        board_rows.append({**r, "board_pct": round(p * 100, 2), "raw_rank": r["rank"]})
    n_boards = len(board_rows)
    out = board_rows[:topk]
    if out:
        for i, r in enumerate(out, 1):
            r["rank"] = i                      # 板内名次；raw_rank 保留全榜名次
        closes = _closes([r["qlib_symbol"] for r in out], out[0]["date"])
        for r in out:
            r["price"] = closes.get(r["qlib_symbol"])
            r["universe"] = n_boards           # reason 里「票池 N 只」按板数说
    return out


def pref_enabled() -> bool:
    """热门偏好榜的总开关：默认下线，`PREF_LIST=on` 才启用（改环境+重启，不动代码）。"""
    return os.environ.get("PREF_LIST", "off").strip().lower() not in ("off", "0", "false", "no")


# ---------------------------------------------------------------------------
# 批次 G2「低开买入榜」（2026-10-29 用户点名口径）
# ---------------------------------------------------------------------------
# 用户原话：「模型应该学，今天涨停，或者上涨，明天低开买入后，是否赚钱」。
# 事件臂（`stock_selector_qlib/dip_event.py` + `scripts/qlib_dip_event_train.py`）只在
# 「今日涨 ≥+0.1% ∩ 明日低开」的事件行上训练，标签=明开→明收（E1）。
# 它**不是**全市场排序模型：非事件行不在它的训练人群里，所以这条榜先按「今天涨」筛人，
# 再按事件臂的分排——主榜（qlib_alpha158）的模型和名次一律不动。
DIP_MIN_CHG = 0.001          # 兜底值：只在模型 meta 没带口径时用（老产物/手工放的目录）


def arm_spec(art) -> dict:
    """这个模型自带的口径块（`rule_spec` 或 `event_spec`）；空表 = 全市场横截面臂。

    人口闸门、买法、卖法都从这里读。写死在服务侧的常量在换臂时一定会骗人——
    batchG_evt 训在「涨 ≥+0.1%」、batchH_r1 训在「涨 ≥+5%」，同一个入口两种人口。
    """
    meta = getattr(art, "meta", None) or {}
    return dict(meta.get("rule_spec") or meta.get("event_spec") or {})


def arm_kind(art) -> str:
    """`rule`=低吸持有臂（拿着等涨、跌 5% 止损）／`event`=事件臂（当天收盘无条件出）／``=没有。"""
    meta = getattr(art, "meta", None) or {}
    if meta.get("rule_spec"):
        return "rule"
    return "event" if meta.get("event_spec") else ""


def population_gate(art) -> float | None:
    """这条臂的训练人口下界（当日涨幅 ≥ 它才可能被选中）；老臂返回 None = 不设闸门。"""
    value = arm_spec(art).get("min_chg")
    return None if value is None else float(value)


def dip_min_chg(art) -> float:
    """这条榜的人群闸门 = **这个臂自己训练时用的那条**，不是服务侧写死的常量。

    闸门继续用 +0.1% 去排一个只学过 +5% 人口的模型，等于把它没学过的样本当好答案，
    而且换臂时没人会记得改这一行 ⇒ 从 meta 的 `rule_spec`/`event_spec` 里读。
    """
    line = population_gate(art)
    return DIP_MIN_CHG if line is None else line


def dip_artifact() -> tuple[artifacts.Artifacts | None, str]:
    """这条榜用哪个模型：只认 `QLIB_DIP_MODEL_DIR`，没配/配错就是「不出现」。

    为什么不退回线上模型：线上那臂和事件臂的人口、卖法都不是一条（§44 拿全市场排序去排
    「低开买入」就是把两个口径说成同一件事）。宁可不出现，也不冒充。

    §46 之后主榜本身可能就是这条臂：`QLIB_DIP_MODEL_DIR` 指到线上模型同一个目录时
    这条榜**并入主榜**（返回 None），不再单独立一条——同一份产物落两套一模一样的
    1–30 名次，看的人会以为是两个模型的两个结论。删掉 `QLIB_MODEL_DIR` 那一行换回老臂，
    这一行没动，榜就又自己回来了。
    """
    raw = (os.environ.get("QLIB_DIP_MODEL_DIR") or "").strip()
    if not raw:
        return None, "off"
    dest = Path(raw)
    if dest.resolve() == Path(artifacts.MODEL_DIR).resolve():
        logger.info("低开买入榜并入主榜：QLIB_DIP_MODEL_DIR 就是线上模型目录（%s）", raw)
        return None, "off(与主榜同一个模型，已并入主榜)"
    if not artifacts.exists(dest):
        logger.warning("低开买入榜不下线原因：QLIB_DIP_MODEL_DIR=%s 里没有模型产物", raw)
        return None, "off"
    try:
        return artifacts.load(dest), str(dest)
    except Exception:  # noqa: BLE001 - 事件臂坏了只关这条榜，主榜照常出票
        logger.exception("低开买入榜模型加载失败（%s），本条榜下线", raw)
        return None, "off(加载失败)"


def rank_dip(pred: pd.Series, chg: pd.Series, topk: int = DEFAULT_TOPK,
             min_chg: float | None = None, date: str = "") -> list[dict]:
    """在「今天涨」的人群里按事件臂的分排名次（纯函数，不碰行情）。

    人群闸门必须在这里，不能在调用方记着做：事件臂的训练行就是这批票，
    排到跌票身上等于把它没学过的样本当好答案。`min_chg` 由调用方从模型 meta 带进来
    （`dip_min_chg`），不传才用兜底值。
    `date` 同理：调用方在护栏前做过 `xs()`，传进来的已经是单层索引，
    不接这个参数行就会带空 asof 落库（App 上那期没有信号日）。
    """
    line = DIP_MIN_CHG if min_chg is None else float(min_chg)
    if isinstance(pred.index, pd.MultiIndex):
        day = pred.index.get_level_values("datetime").max()
        scores = pred.xs(day, level="datetime")
        date = str(pd.Timestamp(day).date())
    else:
        scores = pred
    scores = scores.sort_index()
    keep = [inst for inst in scores.index
            if chg.get(inst) is not None and float(chg[inst]) >= line]
    tail = scores[keep].sort_values(ascending=False, kind="mergesort")
    total = len(tail)
    rows = [{
        "code": str(inst)[2:],
        "qlib_symbol": str(inst),
        "date": date,
        "score_raw": float(raw),
        "score": (total - position) / total,
        "rank": position + 1,
        "raw_rank": position + 1,
        "universe": total,
        "chg": float(chg[inst]),
    } for position, (inst, raw) in enumerate(tail.items())]
    return rows[:topk]


def dip_scores(topk: int = DEFAULT_TOPK, refresh: bool = False) -> list[dict]:
    """今日上涨票 × 事件臂打分 × 两条护栏 ⇒ 低开买入榜。事件臂没配就返回空榜。"""
    art, source = dip_artifact()
    if art is None:
        return []
    init_qlib()
    date = calendar()[-1]
    key = ("dip", art.run_id, date)
    if not refresh:
        with _cache_lock:
            if _cache.get("key") == key and _cache.get("dip_rows") is not None:
                return [dict(r) for r in _cache["dip_rows"]]
    started = time.time()
    pool = score_pool(art)
    line = dip_min_chg(art)
    chg = pd.Series(pct_of_day(pool, date), dtype="float64")
    ups = [s for s in pool if pd.notna(chg.get(s)) and float(chg[s]) >= line]
    if not ups:
        logger.warning("低开买入榜：%s 今日没有一只涨 ≥%.1f%% 的票（池 %d 只），空榜",
                       date, line * 100, len(pool))
        return []
    pred, stats = score_frame(art, beg=date, end=date, pool=ups)
    day = pd.Timestamp(date)
    if not (pred.index.get_level_values("datetime") == day).any():
        raise RuntimeError(f"低开买入榜：{date} 事件人群 {len(ups)} 只里一只都没打到分")
    tail = pred.xs(day, level="datetime").sort_values(ascending=False, kind="mergesort")
    thin, yao = guardrail_flags(date, list(tail.index))
    kept, guard = apply_guardrails(tail, thin, yao)
    rows = rank_dip(kept, chg, topk=topk, min_chg=line,
                    date=str(pd.Timestamp(date).date()))
    if rows:
        closes = _closes([r["qlib_symbol"] for r in rows], date)
        for r in rows:
            r["price"] = closes.get(r["qlib_symbol"])
    logger.info("低开买入榜 %s：事件人群 %d/%d 只、打分 %d、护栏挡下 %d、进榜 %d，模型 %s，%.1f 秒",
                date, len(ups), len(pool), stats["scored"], guard["guard_dropped"],
                len(rows), art.run_id, time.time() - started)
    with _cache_lock:
        if _cache.get("key") == key:
            _cache["dip_rows"] = [dict(r) for r in rows]
            _cache["dip_stats"] = {"population": len(ups), "pool": len(pool),
                                   "scored": stats["scored"], "guard_dropped": guard["guard_dropped"],
                                   "model": art.run_id, "seconds": round(time.time() - started, 1)}
    return rows


def latest_pref(topk: int | None = None, refresh: bool = False) -> list[dict]:
    """用户点名的那条榜：热门板块 + 新闻利好 + 排除小市值 + 趋势向上。

    不重新打分——它读的就是 `day_ranking()` 那一次全池打分的结果（所以自动带着两条护栏），
    然后在榜内按他的四条判据重排。判据与装载都在 `pref.py`，这里只管接线和补收盘价。

    每一路各挡了多少、热度/新闻是哪天的，都存进 `_cache["pref"]` 给 /health 和台账看：
    静默筛数是缺陷，静默用昨天的数据当今天说的也是。
    """
    rows = day_ranking(refresh)
    if not rows:
        return []
    res = pref.build_from_rows(rows, day=rows[0]["date"], top=topk or pref.DEFAULT_TOPK)
    out = res.rows
    if out:
        closes = _closes([r["qlib_symbol"] for r in out if r.get("qlib_symbol")], rows[0]["date"])
        for r in out:
            r["price"] = closes.get(r.get("qlib_symbol")) or r.get("price")
    with _cache_lock:
        _cache["pref"] = res.stats
    logger.info("热门偏好榜 %s：候选 %d 只 → 出榜 %d 只（无热门板块 %d、小市值 %d、市值缺数 %d、"
                "趋势向下 %d、趋势判不了 %d）；热度取自 %s、新闻取自 %s",
                rows[0]["date"], res.stats["candidates"], res.stats["out"],
                res.stats["no_hot_board"], res.stats["small_cap"], res.stats["mv_missing"],
                res.stats["trend_down"], res.stats["trend_unknown"],
                res.stats.get("heat_day"), res.stats.get("news_day"))
    if res.stats.get("data_missing"):
        logger.warning("热门偏好榜的输入整路是空的：%s（出榜 %d 只不代表「今天没有票」，"
                       "是那些数据没落盘）", "、".join(res.stats["data_missing"]), res.stats["out"])
    return out


def last_pref_stats() -> dict:
    """最近一次热门偏好榜的筛数与数据时点；没跑过返回空表（不编一个零）。"""
    with _cache_lock:
        return dict(_cache.get("pref") or {})


def ranks_by_code(codes: list[str], wait: bool = True) -> dict:
    """按 6 位代码查「当日榜内名次」，给持仓页用。

    红线：票池外的代码**不编名次**。持仓里没进候选池的票（基金、ST、上市太新、成交额太薄）
    模型从来没给它们打过分，硬排一个"第 301 名"就是把猜测说成结论。
    在池里但当日没有可打分行情（停牌/日线断档）也照样不给名次，只说原因。
    主榜换成臂之后（§46）多一类：在名单里、当日也有行情，却**没过本榜的人口线**（今天没涨够），
    这类票的话要说成「没过人口线」，不能说成「缺行情」——前者是规则，后者才要去查数据。

    `wait=False` 时可能抛 `RankingNotReady`（当日还没算过），由调用方回「未就绪 + 后台预热」。
    """
    art = artifacts.load()
    rows = day_ranking(wait=wait)
    by_code = {row["code"]: row for row in rows}
    blocked = guard_notes()
    # 成员判定必须跟 day_ranking 用的是同一份名单：universe 模式下 art.pool 是训练池（300 只），
    # 实际打分的是 universe.txt（约 5,000 只），拿 art.pool 判会把「今天真被打过分」的票说成没打过。
    scored_pool = score_pool(art)
    pool_codes = {str(symbol)[2:] for symbol in scored_pool}
    universe = rows[0]["universe"] if rows else 0
    pool_size = len(scored_pool)
    date = rows[0]["date"] if rows else calendar()[-1]
    # 线上是臂时，「在名单里却没名次」要先分清是没过人口线还是真缺行情 ⇒ 补一次当日涨幅
    line = population_gate(art)
    pcts: dict[str, float] = {}
    if line is not None:
        sym_by_code = {str(s)[2:]: s for s in scored_pool}
        miss = [sym_by_code[c] for c in codes
                if c in sym_by_code and c not in by_code and c not in blocked]
        if miss:
            try:
                pcts = {str(s)[2:]: v for s, v in pct_of_day(miss, date).items()}
            except Exception:  # noqa: BLE001 - 补不到涨幅也不能不给持仓页回话，按「判不出」说
                logger.warning("持仓页补当日涨幅失败（%d 只），人口判定改说「判不出」", len(miss),
                               exc_info=True)
    items = []
    for code in codes:
        hit = by_code.get(code)
        if hit is not None:
            items.append({"code": code, "in_pool": True, "rank": hit["rank"],
                          "universe": universe, "score_raw": round(hit["score_raw"], 6)})
        elif code in blocked:
            # 被护栏挡下 ≠ 没打分、也 ≠ 没行情：这句话必须分清，不然持仓页看到的是同一个「没上榜」，
            # 而三件事的应对完全不一样（模型不给分 / 行情缺数 / 名单规则拦住了）
            why = blocked[code]
            items.append({"code": code, "in_pool": True, "rank": None, "universe": universe,
                          "note": f"当日排第 {why['rank_raw']} 名，但被名单护栏挡下"
                                  f"（{why['reason']}），不进名单"})
        elif code in pool_codes:
            if line is None:
                note = f"在 {pool_size} 只候选池里，但当日没有可打分的行情（停牌或日线断档）"
            elif pcts.get(code) is None:
                note = f"在 {pool_size} 只名单里，但当日涨幅判不出（停牌或日线断档）⇒ 进不了本榜人口"
            elif float(pcts[code]) < line:
                note = (f"今天涨 {float(pcts[code]) * 100:+.1f}%，没过本榜的人口线"
                        f"（≥+{line * 100:.1f}%）⇒ 不参与排名，不是缺行情")
            else:
                note = (f"过了人口线（今天涨 {float(pcts[code]) * 100:+.1f}%），"
                        "但当日行情或因子不足以打分")
            items.append({"code": code, "in_pool": True, "rank": None, "universe": universe,
                          "note": note})
        else:
            note = (f"不在当前 {pool_size} 只候选池里，模型没给这只打过分")
            if board_excluded(code):
                # 这类票是被板块权限筛子剔掉的（2026-10-26），不是缺行情，别说成「模型没打过」
                note = (f"{code[:3]} 开头按你的交易权限剔出了名单（科创板 688/689、"
                        f"创业板 300/301），模型不给这些票打分")
            items.append({"code": code, "in_pool": False, "rank": None, "universe": universe,
                          "note": note})
    return {"ready": True, "date": date,
            "pool_size": pool_size, "universe": universe, "items": items}


def _closes(symbols: list[str], date: str) -> dict[str, float]:
    import qlib.data

    frame = qlib.data.D.features(list(symbols), ["$close"], start_time=date, end_time=date)
    if frame is None or frame.empty:
        return {}
    frame = frame.droplevel("datetime")
    return {str(inst): (None if pd.isna(v) else float(v))
            for inst, v in frame["$close"].items()}


def pct_of_day(symbols: list[str], date: str) -> dict[str, float | None]:
    """信号日涨幅（今收/昨收−1），给「当日涨停」判定用。

    昨收缺（新上市/停牌）⇒ None——「判不了」必须与「没涨」分开，调用方按 None 走非板路径。
    """
    cal = calendar()
    i = cal.index(date) if date in cal else -1
    prev = cal[i - 1] if i > 0 else None
    if not prev:
        return {s: None for s in symbols}
    frame = _d_features(list(symbols), ["$close"], prev, date)
    if frame is None or frame.empty:
        return {s: None for s in symbols}
    close = frame["$close"].unstack("instrument")
    out: dict[str, float | None] = {}
    for s in symbols:
        col = close.get(s)
        if col is None:
            out[s] = None
            continue
        a, b = col.get(pd.Timestamp(prev)), col.get(pd.Timestamp(date))
        out[s] = (b / a - 1) if (a is not None and b is not None
                                 and not pd.isna(a) and not pd.isna(b) and a > 0) else None
    return out


# 筹码成本分布的窗口：用户点名的「近 60 日筹码主峰」。价位口径见 stock_selector/features/chips.py
CHIP_WINDOW = 60
_PANEL_BAR_FIELDS = ("$high", "$low", "$close", "$amount")


def _d_features(symbols: list[str], fields: list[str], beg: str, date: str) -> pd.DataFrame:
    """面板读取的唯一接缝：qlib 的 `D` 要 init 之后才有 `features`，单测打桩就打这一层。"""
    import qlib.data

    return qlib.data.D.features(list(symbols), list(fields), start_time=beg, end_time=date)


def panel_bars(symbols: list[str], date: str,
               window: int = CHIP_WINDOW) -> dict[str, pd.DataFrame | None]:
    """取「信号日及之前」window+1 根高/低/收/额，按票切好。

    `end_time` 钉死在信号日：面板里已经写进明天的行时也不能多取一根，否则买入价就是用未来价
    算的。多要的那一根给 ATR 的真实波幅当假想前收。缺数的行原样留着（NaN），由 chips 过滤。
    """
    cal = calendar()
    i = cal.index(date) if date in cal else len(cal) - 1
    beg = cal[max(0, i - window)]
    frame = _d_features(list(symbols), list(_PANEL_BAR_FIELDS), beg, date)
    if frame is None or frame.empty:
        return {str(s): None for s in symbols}
    wide = {field: frame[field].unstack("instrument").sort_index() for field in _PANEL_BAR_FIELDS}
    out: dict[str, pd.DataFrame | None] = {}
    for symbol in symbols:
        inst = str(symbol)
        cols = {}
        for field in _PANEL_BAR_FIELDS:
            block = wide[field]
            cols[field.lstrip("$")] = block[inst] if inst in block.columns else pd.Series(
                index=block.index, dtype=float)
        df = pd.DataFrame(cols)
        df["date"] = df.index.strftime("%Y-%m-%d")
        df = df.tail(window + 1).reset_index(drop=True)
        out[inst] = df if df["close"].notna().any() else None
    return out


def chip_levels(symbols: list[str], date: str,
                window: int = CHIP_WINDOW) -> dict[str, dict]:
    """逐票的三档价位（主峰下沿买 / 主峰上沿止盈 / 买入价−2ATR 止损）。

    算不出来的票**直接从结果里缺席**（新上市、面板缺数、一字整段、止损算出非正数），
    调用方按「没有价位」处理——不能给一个补出来的价。
    """
    from stock_selector.features import chips

    out: dict[str, dict] = {}
    for symbol, bars in panel_bars(list(symbols), date, window=window).items():
        if bars is None:
            continue
        levels = chips.price_levels(bars, window=window)
        if levels:
            out[symbol] = levels
    return out


def _names_from_live(codes: list[str]) -> dict[str, str]:
    """腾讯现名快照（与 8002 那条链的剔 ST 判据同源）。取不到的代码不出现在结果里。"""
    from stock_selector.quote import tencent

    return tencent.fetch_names(list(codes), timeout=8.0)


def _names_from_mongo(codes: list[str]) -> dict[str, str]:
    """兜底：Mongo bk_stocks。这张表靠人工触发导入，最近一次是 2026-05-19，会过期。"""
    import pymongo

    db = pymongo.MongoClient("127.0.0.1", 27017,
                             serverSelectionTimeoutMS=4000)["eastmoney_news"]
    cursor = db["bk_stocks"].find({}, {"_id": 0, "stock_code": 1, "stock_name": 1})
    wanted = {str(c).zfill(6) for c in codes}
    out: dict[str, str] = {}
    for doc in cursor:
        code = str(doc.get("stock_code", "")).zfill(6)[-6:]
        if code in wanted and doc.get("stock_name"):
            out.setdefault(code, str(doc["stock_name"]))
    return out


def stock_names(codes: list[str]) -> dict[str, str]:
    """股票名：先问现名，现名答不上来的那几只才翻 bk_stocks。

    顺序不能反。bk_stocks 是 2026-05-19 那次导入的冻结表，改名/摘帽在它眼里不会发生；
    现名接口一次挂掉也不该让名单发成一片空名字，所以它只兜「这一只没答上来」，
    整批失败时退回它。名字是展示字段，取不到就留空，绝不编一个。
    """
    wanted = sorted({str(c).zfill(6)[-6:] for c in codes})
    try:
        live = _names_from_live(wanted)
    except Exception as exc:  # noqa: BLE001 - 网络失败退旧表，不能打断选股
        logger.warning("现名整批取不到，退回 bk_stocks：%s", exc)
        live = {}
    out = {c: live[c] for c in wanted if live.get(c)}
    missing = [c for c in wanted if c not in out]
    if missing:
        try:
            stale = _names_from_mongo(missing)
        except Exception as exc:  # noqa: BLE001 - 名称缺失不该让整次选股失败
            logger.warning("股票名兜底也取不到（bk_stocks）：%s", exc)
            stale = {}
        out.update(stale)
        if len(missing) != len(stale):
            logger.info("股票名：现名 %d/%d，旧表补 %d，仍缺 %d",
                        len(out) - len(stale), len(wanted), len(stale),
                        len(missing) - len(stale))
    return out
