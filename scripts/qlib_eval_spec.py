"""qlib 验收收益口径：让分层表量的是**训练标签那一段**，而不是写死的 5 日收益。

背景（2026-11-10 复核）：线上模型 `data/qlib/model/meta.json` 的标签是
`Ref($close,-1)/Ref($open,-1)-1`（entry=open / H=1，T+1 开盘买、T+1 收盘卖），
但 `scripts/qlib_run.py` 的分层表一直用 `shift(-5)/shift(-1)-1`（T+1 收盘→T+5 收盘），
文案写「真实 5 日收益」，回测的 TopkDropout 又按 T 日收盘成交并持有组合。
**验收仪器与标签不同源 ⇒ 读数会把模型好坏判反。** IC 用的是 dataset 的 label，
本来就跟随 --label-entry，那条是对的，不用改。

本模块不 import qlib、不碰行情库、不读磁盘：只负责
  1. 描述「买哪一根 / 卖哪一根」的 ReturnSpec；
  2. 给定一张 (datetime, instrument) 面板，按 spec 算出前向收益（可注入假数据）；
  3. 校验 qlib 标签表达式与 spec 的买卖腿是否一致（防止任一侧单独漂移）；
  4. 生成回测口径对齐说明（回测撮合不改，只把「不可用于判定该标签」写进报告）。

shift 语义与 qlib 的 `Ref()` 对齐：`Ref($x,-1)` = 未来一根 = pandas `shift(-1)`；
`Ref($x,1)` = 过去一根 = `shift(1)`；裸 `$x` = `shift(0)`。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import pandas as pd

# 条件交易（entry=dip）触发带的**唯一真源**：训练标签表达式与验收收益共用，
# qlib_run.py 从这里 import 去拼 LABEL_DIP_FMT，不再自带一份数字。
DIP_BOARD_PCT = 0.0975
DIP_GAP_MAX = 0.95


@dataclass(frozen=True)
class ReturnSpec:
    """验收用的前向收益定义。字段是 pandas shift 语义（负数=未来）。"""

    entry: str
    horizon: int
    buy_field: str
    buy_shift: int
    sell_field: str
    sell_shift: int
    description: str
    # 标签是不是被 Sign() 压成了 ±1（entry=dir）。分层表要看**原始收益**的单调性，
    # 不能用 ±1 当收益，所以这里只是标注，计算仍走完整收益。
    signed_label: bool = False
    # 条件交易（entry=dip）：非触发日标签为 0，验收收益也必须置 0，
    # 否则分层表会把「根本没交易」的日子算成有盈亏。
    conditional: bool = False
    board_pct: float | None = None
    gap_max: float | None = None

    @property
    def fields(self) -> tuple[str, ...]:
        """取数需要的行情列（去重、稳定顺序）。"""
        out: list[str] = []
        for f in (self.buy_field, self.sell_field, "$close", "$open" if self.conditional else ""):
            if f and f not in out:
                out.append(f)
        return tuple(out)

    @property
    def return_formula(self) -> str:
        """给报告看的人类可读式子，不用于计算。"""
        def leg(field: str, shift: int) -> str:
            return field if shift == 0 else f"{field}.shift({shift})"
        return (f"{leg(self.sell_field, self.sell_shift)} / "
                f"{leg(self.buy_field, self.buy_shift)} - 1")


# entry → 买卖腿。这份表是**唯一真源**：`qlib_run.label_formula()` 的表达式必须与它一致，
# 启动时由 `check_label_matches_legs()` 硬校验，测试也会逐组合钉住。
# 分子（卖出）在前，分母（买入）在后，与 qlib 表达式一致。
LABEL_LEGS: dict[str, tuple[tuple[str, str], tuple[str, str]]] = {
    # entry: ((buy_field, "shift expr"), (sell_field, "shift expr"))  —— 用字符串是为了
    # 让 horizon 可以格式化进去；"0" 表示裸 $close。
    "next":  (("$close", "-1"), ("$close", "-{h}")),
    "close": (("$close", "0"),  ("$close", "-{h}")),
    "open":  (("$open", "-1"),  ("$close", "-{h}")),
    "dir":   (("$open", "-1"),  ("$close", "-{h}")),
    "dip":   (("$open", "-1"),  ("$close", "-1")),
}

_ENTRY_DESC = {
    "next":  "T+1 收盘买 → T+{h} 收盘卖（历史口径）",
    "close": "T 收盘买 → T+{h} 收盘卖（含交易不到的隔夜腿）",
    "open":  "T+1 开盘买 → T+{h} 收盘卖" ,
    "dir":   "T+1 开盘买 → T+{h} 收盘卖（标签为 Sign，验收用原始收益）",
    "dip":   "仅『今日涨停 ∩ 明开/今收 < {gap}』的触发日：T+1 开盘买 → T+1 收盘卖，其余日 0",
}


def eval_return_spec(horizon: int, entry: str, *, board_pct: float = DIP_BOARD_PCT,
                     gap_max: float = DIP_GAP_MAX) -> ReturnSpec:
    """由 (horizon, entry) 生成验收收益定义。非法组合直接抛错，不静默回退。"""
    if entry not in LABEL_LEGS:
        raise ValueError(f"入场口径只认 {tuple(LABEL_LEGS)}，收到 {entry!r}")
    if horizon < 1:
        raise ValueError(f"标签周期至少 1 天，收到 {horizon}")
    if entry == "next" and horizon == 1:
        raise ValueError("entry=next 时 H 至少为 2：H=1 会让标签恒等于 0")
    if entry == "dip" and horizon != 1:
        raise ValueError("entry=dip 固定 H=1（低开买、当天收盘卖）")
    (buy_field, buy_s), (sell_field, sell_s) = LABEL_LEGS[entry]
    desc = _ENTRY_DESC[entry].format(h=horizon, gap=gap_max)
    return ReturnSpec(
        entry=entry, horizon=horizon,
        buy_field=buy_field, buy_shift=int(buy_s.format(h=horizon)),
        sell_field=sell_field, sell_shift=int(sell_s.format(h=horizon)),
        description=desc,
        signed_label=entry == "dir",
        conditional=entry == "dip",
        board_pct=board_pct if entry == "dip" else None,
        gap_max=gap_max if entry == "dip" else None,
    )


def forward_returns_from_frame(frame: pd.DataFrame, spec: ReturnSpec) -> pd.Series:
    """按 spec 从 (datetime, instrument) 两层索引面板算前向收益。

    `frame` 需含 `$close`，买点在开盘时还需 `$open`。纯计算、无 IO，
    测试可以直接塞一张假面板进来验证各 entry 的取数窗口。
    """
    if set(frame.index.names) != {"datetime", "instrument"}:
        raise ValueError(f"意料之外的索引层：{frame.index.names}")
    frame = frame.reorder_levels(["datetime", "instrument"]).sort_index()
    missing = [f for f in spec.fields if f not in frame.columns]
    if missing:
        raise ValueError(f"面板缺列 {missing}，算不了 {spec.entry}/H={spec.horizon} 的验收收益")
    grp = frame.groupby(level="instrument", group_keys=False)
    buy = grp[spec.buy_field].shift(spec.buy_shift)
    sell = grp[spec.sell_field].shift(spec.sell_shift)
    ret = sell / buy - 1.0
    if spec.conditional:
        # 与 LABEL_DIP_FMT 同源：今收/昨收-1 > board_pct 且 明开/今收 < gap_max 才交易
        board = frame["$close"] / grp["$close"].shift(1) - 1.0 > spec.board_pct
        gap = grp["$open"].shift(-1) / frame["$close"] < spec.gap_max
        cond = board & gap
        ret = ret.where(cond, 0.0)
        # 条件本身算不出来的边界行（首日无昨收、末日无明开）不该被当成「没交易」
        ret = ret.mask(board.isna() | gap.isna())
    return ret.dropna().rename("ret")


_REF = re.compile(r"^Ref\((\$\w+),\s*(-?\d+)\)$")
_PLAIN = re.compile(r"^\$(\w+)$")


def _parse_leg(text: str) -> tuple[str, int]:
    """把 qlib 表达式的一条腿解析成 (字段, pandas shift)。"""
    m = _REF.match(text.strip())
    if m:
        return m.group(1), int(m.group(2))
    m = _PLAIN.match(text.strip())
    if m:
        return "$" + m.group(1), 0
    raise ValueError(f"无法解析标签腿：{text!r}")


def check_label_matches_legs(label: str, spec: ReturnSpec) -> None:
    """硬校验：qlib 训练标签的买卖腿必须与验收 spec 一致，否则直接抛错。

    这是防漂移的关键——`label_formula()` 或 `LABEL_LEGS` 任一侧被单独改动，
    训练在跑 / 验收在量之前就会炸，而不是等几小时后拿一张漂亮的分层表骗人。
    """
    s = label.strip()
    if spec.conditional:
        # dip 是 If(And(...), Div(Sub(明收, 明开), 明开), 0)，无法按 "A / B - 1" 拆，
        # 改为钉住它的三个关键成分 + 阈值数字（阈值同样由 spec 带入，防一处改一处不改）。
        for token in ("If(And(", "Ref($open, -1)", "Ref($close, -1)",
                      str(spec.board_pct), str(spec.gap_max)):
            if token not in s:
                raise ValueError(f"dip 标签缺成分 {token!r}：{s}")
        return
    if spec.signed_label:
        if not (s.startswith("Sign(") and s.endswith(")")):
            raise ValueError(f"dir 标签应为 Sign(...)，收到：{s}")
        s = s[5:-1]
    parts = s.split(" / ")
    if len(parts) != 2 or not parts[1].endswith(" - 1"):
        raise ValueError(f"标签不是『分子 / 分母 - 1』形式：{s}")
    sell_field, sell_shift = _parse_leg(parts[0])
    buy_field, buy_shift = _parse_leg(parts[1][:-4])
    got = (buy_field, buy_shift, sell_field, sell_shift)
    want = (spec.buy_field, spec.buy_shift, spec.sell_field, spec.sell_shift)
    if got != want:
        raise ValueError(
            f"标签与验收口径错位：标签腿 {got}，验收 spec {want}（{spec.entry}/H={spec.horizon}）。"
            "改标签必须同步改 LABEL_LEGS / eval_return_spec()")


def backtest_alignment(spec: ReturnSpec) -> dict:
    """回测撮合与标签是否对齐的**说明**，不改撮合本身。

    TopkDropout 恒在「特征日 F 的下一交易日收盘」成交并持有组合；
    只有 entry=next 的买点（T+1 收盘）与之重合。entry=open/close/dir/dip
    的买点都不在收盘，尤其线上 H=1 日内标签是「明开买、明收卖」——
    回测恰好在那个收盘价才建仓，量的完全是另一段收益。
    """
    aligned_buy = spec.entry == "next"
    return {
        "strategy_fill": "TopkDropout 读 T−1 日信号、按 T 日收盘成交并持有组合",
        "label_window": spec.description,
        "buy_point_aligned": aligned_buy,
        "holding_aligned": False,  # 组合换仓持有 ≠ 标签固定持有 H 天
        # 历史批次（entry=next）一直拿回测当验收仪器，保留这个事实；
        # 新口径下回测只作组合层参考，判定模型好坏请看 IC + 对齐后的分层表。
        "usable_for_label_judgement": aligned_buy,
        "note": (
            "回测买点与标签一致，但持有期由 TopkDropout 换仓决定、不等于固定 H 天；"
            "年化/回撤只作组合层参考。" if aligned_buy else
            "回测按收盘成交，标签买点在开盘/信号日收盘，两者不是同一段收益；"
            "该标签下的模型好坏请以 IC 与对齐后的分层表判定，"
            "不要用本次回测的年化/回撤下结论。"
        ),
    }
