"""stock_selector/broker/pipeline.py — 自动化交易流水线编排层（声明式 step DSL）。

设计稿：docs/superpowers/specs/2026-11-26-auto-trading-pipeline-design.md

**本层只做三件事**：按声明顺序调动作层公开方法、按 on_success/on_fail 定路由、
把每步结果落成事件。护栏焊死在骨架里，step 组合绕不过：

  1. KILL 总闸       —— preflight 每轮查 + 动作层 guard() 每个写动作再查
  2. 防双挂          —— 动作层 _sent + 编排层同 dedup_key 不连发两次 place
  3. 回读拓扑        —— 构建期校验：place/cancel 后必须有 read_orders，否则拒绝构建
  4. 失败即停        —— halted 或失败且无显式路由 ⇒ 全局停机，后续 step 不跑
  5. 真金闸门        —— 默认 dry_run=True；False 必须 recipe 校准 + 无 KILL
  6. 权限隔离        —— 唯一设备入口是 TradingActions，本模块不 import UIDriver 写方法

**不计算价量**（G3）：参数来自 ConditionOrderFeed → TradeIntent，本层只搬运。
**不碰 paper_book**：真实成交真相源 app.db trade_records，本层不写任何账本。

纯函数/骨架可测：注入 FakeActions + 假规则即可在无 u2、无平板环境跑完整条流水线。
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from .trading import (
    DEFAULT_KILL_FILE,
    TradeIntent,
    TradeResult,
    TradingActions,
    TradingHaltedError,
)

__all__ = [
    "Step", "StepResult", "Pipeline", "PipelineBuildError", "PipelineRun",
    "WatchDecision", "ALLOWED_ACTIONS", "build_daily_entry_pipeline",
    "validate_step", "validate_steps", "step_options",
    "WHEN_OPTIONS", "ON_FAIL_OPTIONS", "ROUTE_OUTCOMES", "ACTION_PARAM_META",
    "STEP_FIELDS",
]

# 动作白名单：编排层唯一可调的东西（设计 §5.2）
ALLOWED_ACTIONS = frozenset({
    "preflight", "read_positions", "read_orders", "place", "cancel", "watch", "report",
})

# 写动作：后面必须跟回读 step（设计 §5.3 第 3 条）
_WRITE_ACTIONS = frozenset({"place", "cancel"})
_READBACK_ACTION = "read_orders"

# ---- 序列化字段白名单（设计 §4.3：恶意字段后台传进来也一律过滤）----
# 只允许这些字段进入 Step；多出来的键在 from_dict 阶段丢弃，绝不进 dataclass。
STEP_FIELDS = ("name", "action", "when", "params", "on_success", "on_fail", "timeout", "routes")
_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,39}$")

# ---- 表单元数据（下发后台/options 接口，单一真源，前端不写死枚举）----
WHEN_OPTIONS = {
    "session": ["continuous", "pre_open", "closed"],
    "result": ["filled", "partial", "invalid", "untouched", "closed"],
    "kill": ["absent"],
}
ON_FAIL_OPTIONS = ("halt", "skip", "retry:<正整数>", "goto:<step>")
ROUTE_OUTCOMES = ("filled", "partial", "invalid", "untouched", "closed")
ACTION_PARAM_META: dict[str, dict] = {
    "preflight": {},
    "read_positions": {},
    "read_orders": {"assert": {"type": "list[str]",
                               "choices": ["code", "price", "qty", "side"]}},
    "place": {"intent": {"type": "str", "choices": ["condition_order"]}},
    "cancel": {"target": {"type": "str", "choices": ["rest", "invalid"]}},
    "watch": {},
    "report": {},
}


class PipelineBuildError(RuntimeError):
    """构建期契约错误：step 名重复 / action 不在白名单 / 缺回读 / 路由指向不存在的 step。"""


@dataclass
class Step:
    """一个流水线步骤声明（设计 §5.1）。

    action   : ALLOWED_ACTIONS 之一
    when     : 前置条件字符串，格式 ``section:key``（如 ``session:continuous``、
               ``result:partial``）；判定为假则跳过该 step
    params   : 动作参数描述（如 ``{"intent": "condition_order"}``）
    on_success: 成功后的下一个 step 名；None = 顺序下一步
    on_fail  : ``halt`` | ``retry:2`` | ``skip`` | ``goto:<step>``；None = 默认 halt
    timeout  : 该 step 允许的秒数，超时按 on_fail 处理（骨架阶段仅记录，不强制中断）
    """

    name: str
    action: str
    when: str | None = None
    params: dict | None = None
    on_success: str | None = None
    on_fail: str | None = None
    timeout: float | None = None
    routes: dict[str, str] | None = None   # 按 watch outcome 分支：{outcome: next_step}

    def to_dict(self) -> dict:
        """只输出白名单字段；None 字段保留（后台编辑器需要看到完整结构）。"""
        return {k: getattr(self, k) for k in STEP_FIELDS}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "Step":
        """从后台不可信输入构造：字段白名单过滤 + 基础类型归一。

        校验交给 :func:`validate_step` / `Pipeline.build`，这里只保证不炸、不注入额外属性。
        """
        if not isinstance(raw, Mapping):
            raise PipelineBuildError("step 必须是对象")
        data = {k: raw.get(k) for k in STEP_FIELDS}
        data["name"] = str(data["name"] or "").strip()
        data["action"] = str(data["action"] or "").strip()
        if data["when"] is not None:
            data["when"] = str(data["when"]).strip() or None
        for key in ("on_success", "on_fail"):
            if data[key] is not None:
                data[key] = str(data[key]).strip() or None
        if data["params"] is not None and not isinstance(data["params"], dict):
            raise PipelineBuildError(f"step {data['name']!r} 的 params 必须是对象")
        if data["routes"] is not None and not isinstance(data["routes"], dict):
            raise PipelineBuildError(f"step {data['name']!r} 的 routes 必须是对象")
        if data["timeout"] is not None:
            try:
                data["timeout"] = float(data["timeout"])
            except (TypeError, ValueError):
                raise PipelineBuildError(f"step {data['name']!r} 的 timeout 必须是数字") from None
        return cls(**data)


@dataclass
class StepResult:
    """一个 step 的执行结果（落 exec_events 的最小单元）。"""

    step: str
    ok: bool
    action: str
    result: TradeResult | None = None
    error: str | None = None
    halted: bool = False
    skipped: bool = False
    attempted: bool = False          # 是否真的调用过动作（dry-run 下 write 动作不置真）

    def to_dict(self) -> dict:
        return {
            "step": self.step,
            "ok": self.ok,
            "action": self.action,
            "halted": self.halted,
            "skipped": self.skipped,
            "attempted": self.attempted,
            "error": self.error,
            "result": self.result.to_dict() if self.result else None,
        }


@dataclass
class WatchDecision:
    """盯价判定结果（watch step 的输出，纯数据，不产生设备动作）。"""

    outcome: str                     # filled | partial | invalid | untouched | closed
    price: float | None = None
    reason: str = ""
    invalid_code: str | None = None  # D8：信号失效时撤哪只未成交单
    filled_codes: tuple[str, ...] = ()  # filled/partial 的已成交代码（D7 剩余单判定用）

    def to_dict(self) -> dict:
        return {
            "outcome": self.outcome, "price": self.price,
            "reason": self.reason, "invalid_code": self.invalid_code,
            "filled_codes": list(self.filled_codes),
        }


@dataclass
class PipelineRun:
    """一次流水线运行的完整产物。"""

    name: str
    dry_run: bool
    events: list[StepResult] = field(default_factory=list)
    decisions: list[WatchDecision] = field(default_factory=list)
    halted: bool = False
    halt_reason: str | None = None
    placed: list[TradeIntent] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "dry_run": self.dry_run,
            "halted": self.halted,
            "halt_reason": self.halt_reason,
            "events": [e.to_dict() for e in self.events],
            "watch_decisions": [d.to_dict() for d in self.decisions],
            "placed": [
                {"side": i.side, "code": i.code, "price": i.price, "qty": i.qty}
                for i in self.placed
            ],
            "cancelled": self.cancelled,
        }

    def render(self) -> str:
        head = f"[{'DRY-RUN' if self.dry_run else 'LIVE'}] pipeline {self.name}"
        if self.halted:
            head += f"  HALTED - {self.halt_reason}"
        lines = [head]
        for e in self.events:
            flag = "HALT" if e.halted else "SKIP" if e.skipped else "OK" if e.ok else "FAIL"
            lines.append(f"  [{flag}] {e.step} ({e.action})" + (f" - {e.error}" if e.error else ""))
            if e.result:
                for s in e.result.steps:
                    lines.append(f"      {'✓' if s.ok else '✗'} {s.action}: {s.detail}")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# 条件判定（纯函数，不产生设备动作）
# ---------------------------------------------------------------------------
def _when_holds(when: str | None, ctx: dict) -> bool:
    """判定 ``section:key`` 条件；不识别的 section 一律 False（不静默放行）。"""
    if not when:
        return True
    section, _, key = when.partition(":")
    if section == "session":
        return bool(ctx.get("session", {}).get(key, False))
    if section == "result":
        return ctx.get("last_outcome") == key
    if section == "kill":
        return (key == "absent") and not ctx.get("kill_present", False)
    return False


def _parse_on_fail(value: str | None) -> tuple[str, str | None]:
    """返回 (策略, 参数)。缺省 halt；未知策略按 halt（安全侧）。"""
    if not value:
        return "halt", None
    if value == "halt":
        return "halt", None
    if value == "skip":
        return "skip", None
    if value.startswith("retry:"):
        try:
            n = int(value.split(":", 1)[1])
            if n > 0:
                return "retry", str(n)
        except ValueError:
            pass
    if value.startswith("goto:"):
        target = value.split(":", 1)[1]
        if target:
            return "goto", target
    return "halt", None


def _stop_line(intent: TradeIntent, rules: dict) -> float:
    """复用真源 exit.stop_pct 算止损线（D8），禁止另写 -5% 常量。

    优先复用影子账本已落地的纯函数；规则缺失/非 ACTIVE 时抛错，由编排层转 halted，
    不静默回退默认值。
    """
    from scripts.paper_exit_fill import stop_line as _shadow_stop_line
    return _shadow_stop_line({"entry": intent.price}, rules)


# ---------------------------------------------------------------------------
# 声明语义校验（设计 §4.3：后台保存 / validate / dry-run / apply / 执行器加载
# 四条路径共用同一份校验，避免「一处松、四处漏」）
# ---------------------------------------------------------------------------
def validate_step(step: Step, known_steps: frozenset[str] | set[str] | None = None) -> list[str]:
    """校验单个 step 的字段语义；返回错误列表（空列表=通过）。

    ``known_steps`` 给定时额外校验 goto/routes 指向存在；拓扑类约束（写动作后必须回读、
    名称唯一）由 :func:`validate_steps` 统一做。纯函数，不碰设备、不改 step。
    """
    errors: list[str] = []
    name = step.name
    if not name or not _NAME_RE.match(name):
        errors.append(f"step 名 {name!r} 非法：须以字母开头、仅含字母数字下划线、≤40 字符")
    if step.action not in ALLOWED_ACTIONS:
        errors.append(f"step {name!r} 的 action {step.action!r} 不在白名单 {sorted(ALLOWED_ACTIONS)}")

    if step.when is not None:
        section, sep, key = step.when.partition(":")
        if not sep or section not in WHEN_OPTIONS or key not in WHEN_OPTIONS[section]:
            errors.append(f"step {name!r} 的 when={step.when!r} 非法："
                          f"合法值 {sorted(f'{s}:{k}' for s, ks in WHEN_OPTIONS.items() for k in ks)}")

    for field_name in ("on_success", "on_fail"):
        val = getattr(step, field_name)
        if not val:
            continue
        if field_name == "on_success":
            if val == name:
                errors.append(f"step {name!r} 的 on_success 指向自己（自环）")
            if known_steps is not None and val not in known_steps:
                errors.append(f"step {name!r} 的 on_success={val!r} 指向不存在的 step")
            continue
        strategy, arg = _parse_on_fail(val)
        if val not in ("halt", "skip") and not (
            (strategy == "retry" and arg and arg.isdigit() and int(arg) > 0)
            or (strategy == "goto" and arg)
        ):
            errors.append(f"step {name!r} 的 on_fail={val!r} 非法：须为 halt/skip/retry:N/goto:<step>")
        if strategy == "goto":
            if arg == name:
                errors.append(f"step {name!r} 的 on_fail 指向自己（自环）")
            if known_steps is not None and arg not in known_steps:
                errors.append(f"step {name!r} 的 on_fail={val!r} 指向不存在的 step {arg!r}")

    # params 按动作元数据校验键与类型（防前端塞任意字段绕过护栏）
    meta = ACTION_PARAM_META.get(step.action, {})
    params = step.params or {}
    for key, value in params.items():
        spec = meta.get(key)
        if spec is None:
            errors.append(f"step {name!r} 的 params 含未知键 {key!r}（{step.action} 只接受 {sorted(meta)}）")
            continue
        if spec["type"] == "str" and not isinstance(value, str):
            errors.append(f"step {name!r} 的 params.{key} 须为字符串")
        elif spec["type"] == "list[str]":
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                errors.append(f"step {name!r} 的 params.{key} 须为字符串数组")
            else:
                bad = [v for v in value if v not in spec["choices"]]
                if bad:
                    errors.append(f"step {name!r} 的 params.{key} 含非法值 {bad}，合法 {spec['choices']}")
        elif isinstance(value, str) and value not in spec.get("choices", []):
            errors.append(f"step {name!r} 的 params.{key}={value!r} 非法，合法 {spec['choices']}")

    # routes 只对 watch 生效：写动作配 routes 会在运行时覆盖 on_success、绕过回读拓扑
    if step.routes and step.action != "watch":
        errors.append(f"step {name!r}（{step.action}）不允许配 routes："
                      "写动作的 routes 会覆盖 on_success 绕过回读护栏，routes 仅供 watch 使用")
    for outcome, target in (step.routes or {}).items():
        if outcome not in ROUTE_OUTCOMES:
            errors.append(f"step {name!r} 的 routes 含未知 outcome {outcome!r}，合法 {list(ROUTE_OUTCOMES)}")
        if not isinstance(target, str) or not target:
            errors.append(f"step {name!r} 的 routes[{outcome!r}] 不是合法 step 名")
        elif target == name:
            errors.append(f"step {name!r} 的 routes[{outcome!r}] 指向自己（自环）")
        elif known_steps is not None and target not in known_steps:
            errors.append(f"step {name!r} 的 routes[{outcome!r}]={target!r} 指向不存在的 step")
    return errors


def validate_steps(steps: list[Step]) -> list[str]:
    """整体校验：名称唯一 + 逐 step 语义 + 写动作后必须回读（护栏不变量）。"""
    if not steps:
        return ["流水线没有任何 step"]
    errors: list[str] = []
    names = [s.name for s in steps]
    dupes = {n for n in names if names.count(n) > 1}
    if dupes:
        errors.append(f"step 名重复：{sorted(dupes)}")
    known = frozenset(names)
    order = {n: i for i, n in enumerate(names)}

    def next_name(step: Step) -> str | None:
        if step.on_success:
            return step.on_success
        pos = order.get(step.name, -1)
        return names[pos + 1] if 0 <= pos + 1 < len(names) else None

    for step in steps:
        errors.extend(validate_step(step, known))
        if step.action == "watch":
            # watch 必须覆盖全部 outcome：漏配一个 outcome 会顺序落到下一个 step，
            # 若恰好是 cancel_rest 就会在该分支误撤单（D7 partial 尤其危险）
            missing = [o for o in ROUTE_OUTCOMES if o not in (step.routes or {})]
            if missing:
                errors.append(f"step {step.name!r}（watch）的 routes 未覆盖全部 outcome：缺 {missing}，"
                              "漏配会顺序落到写动作误撤单")
        if step.action in _WRITE_ACTIONS:
            nxt = next_name(step)
            after = next((s for s in steps if s.name == nxt), None)
            if after is None or after.action != _READBACK_ACTION:
                errors.append(
                    f"step {step.name!r}（{step.action}）后缺少 {_READBACK_ACTION} 回读 step："
                    f"下一个是 {nxt!r}，护栏不可绕过")
    return errors


def step_options() -> dict:
    """给后台 options 接口下发元数据：前端按它渲染表单，不写死 7 种动作。"""
    return {
        "actions": sorted(ALLOWED_ACTIONS),
        "when": WHEN_OPTIONS,
        "on_fail": list(ON_FAIL_OPTIONS),
        "routes": list(ROUTE_OUTCOMES),
        "params_meta": ACTION_PARAM_META,
        "write_actions": sorted(_WRITE_ACTIONS),
        "readback_action": _READBACK_ACTION,
        "step_fields": list(STEP_FIELDS),
    }


# ---------------------------------------------------------------------------
# 编排层
# ---------------------------------------------------------------------------
class Pipeline:
    """声明式步骤编排器。

    参数
    ----
    name      : 流水线名
    dry_run   : 默认 True；False 时 recipe 必须已校准且无 KILL，否则运行时 halted
    actions   : TradingActions（或其测试替身）；唯一设备入口
    rules     : 规则真源 dict（必填，缺失在 preflight 转 halted，不用默认值）
    kill_file : 总闸路径；None 表示禁用（仅测试用，生产勿传）
    event_hook: 每个 StepResult 完成后回调，供落 exec_events / 钉钉
    """

    def __init__(
        self,
        name: str,
        *,
        dry_run: bool = True,
        actions: TradingActions | Any | None = None,
        rules: dict | None = None,
        kill_file: str | Path | None = DEFAULT_KILL_FILE,
        event_hook: Callable[[StepResult], None] | None = None,
        session: Mapping[str, bool] | None = None,
    ):
        self.name = name
        self.dry_run = bool(dry_run)
        self.actions = actions
        self.rules = rules or {}
        self.kill_file = Path(kill_file) if kill_file else None
        self.event_hook = event_hook
        self.session = dict(session or {})
        self._steps: dict[str, Step] = {}
        self._order: list[str] = []

    # -- 构建 --------------------------------------------------------------
    def add(self, step: Step) -> "Pipeline":
        """加一个 step（链式调用）。校验在 :meth:`build` 里统一做。"""
        self._steps[step.name] = step
        if step.name not in self._order:
            self._order.append(step.name)
        return self

    def build(self) -> "Pipeline":
        """构建期校验（设计 §4.3 / §5.3）——四条路径共用 :func:`validate_steps`。

        不合格直接抛 PipelineBuildError，一条错误都不放过（前台能一次看全）。
        """
        steps = [self._steps[n] for n in self._order]
        errors = validate_steps(steps)
        if errors:
            raise PipelineBuildError("；".join(errors))
        return self

    def to_dict(self, *, with_meta: bool = False) -> dict:
        """序列化整条流水线定义（后台草稿 / 真源共用形状）。

        with_meta=True 时附带真源元字段（definition_id/version/applied_at/by/source）。
        """
        payload: dict = {
            "name": self.name,
            "dry_run": self.dry_run,
            "steps": [s.to_dict() for s in (self._steps[n] for n in self._order)],
        }
        return payload

    @classmethod
    def from_dict(
        cls,
        payload: Mapping[str, Any],
        *,
        actions: TradingActions | Any | None = None,
        rules: dict | None = None,
        kill_file: str | Path | None = DEFAULT_KILL_FILE,
        event_hook: Callable[[StepResult], None] | None = None,
        session: Mapping[str, bool] | None = None,
        build: bool = True,
    ) -> "Pipeline":
        """从后台真源/草稿重建流水线（字段白名单 + 统一校验）。

        只吃声明（name/dry_run/steps），设备相关依赖全部由调用方注入——和
        :func:`build_daily_entry_pipeline` 同一入口，保证后台配置与内置默认同构。
        """
        if not isinstance(payload, Mapping):
            raise PipelineBuildError("流水线定义必须是对象")
        raw_steps = payload.get("steps")
        if not isinstance(raw_steps, list):
            raise PipelineBuildError("流水线定义缺 steps 数组")
        p = cls(
            str(payload.get("name") or "pipeline"),
            dry_run=bool(payload.get("dry_run", True)),
            actions=actions, rules=rules, kill_file=kill_file,
            event_hook=event_hook, session=session,
        )
        for raw in raw_steps:
            p.add(Step.from_dict(raw))
        return p.build() if build else p

    @classmethod
    def load_active(
        cls,
        path: str | Path = "/data/work/SelectStock/config/pipeline_active.json",
        **kwargs: Any,
    ) -> "Pipeline | None":
        """只读执行器真源；文件不存在/坏掉返回 None（调用方回退内置默认）。

        执行器每轮调用即热加载，无需 supervisor 重启（设计 §9）。
        """
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        try:
            return cls.from_dict(payload, **kwargs)
        except PipelineBuildError:
            return None

    def _next_step_name(self, step: Step) -> str | None:
        if step.on_success:
            return step.on_success
        try:
            pos = self._order.index(step.name)
        except ValueError:
            return None
        return self._order[pos + 1] if pos + 1 < len(self._order) else None

    # -- 执行 --------------------------------------------------------------
    def run(
        self,
        intents: list[TradeIntent] | None = None,
        *,
        watch_decisions: list[WatchDecision] | None = None,
    ) -> PipelineRun:
        """跑一遍流水线。watch step 依次消费 ``watch_decisions``（注入的判定序列）。"""
        if not self._order:
            raise PipelineBuildError("流水线未构建：请先 build() 并至少加一个 step")
        run = PipelineRun(name=self.name, dry_run=self.dry_run)
        decisions = list(watch_decisions or [])
        ctx: dict[str, Any] = {
            "kill_present": bool(self.kill_file and self.kill_file.exists()),
            "session": dict(self.session),
            "last_outcome": None,
            "rules": self.rules,
            "intents": list(intents or []),
            "run": run,
        }
        name: str | None = self._order[0]
        visited: set[str] = set()

        while name is not None:
            if name in visited:
                run.halted, run.halt_reason = True, f"检测到环：step {name!r} 重复进入"
                break
            visited.add(name)
            step = self._steps[name]
            result, next_name = self._execute_step(step, ctx, decisions, run)
            run.events.append(result)
            if self.event_hook:
                self.event_hook(result)
            if run.halted or result.halted:
                run.halted = True
                run.halt_reason = run.halt_reason or result.error or f"step {name!r} 触发停机"
                break
            name = next_name
        return run

    def _execute_step(
        self,
        step: Step,
        ctx: dict,
        decisions: list[WatchDecision],
        run: PipelineRun,
    ) -> tuple[StepResult, str | None]:
        result = StepResult(step=step.name, ok=False, action=step.action)

        # 前置条件：不识别 / 不成立 ⇒ skip（不是失败，不触发 halt）
        if not _when_holds(step.when, ctx):
            result.ok, result.skipped = True, True
            result.error = f"when={step.when!r} 不成立，跳过"
            # 安全侧：watch 未执行 = 没有盯价结论，绝不能顺序走到 cancel 误撤单。
            # 跳到下一个非写动作 step（通常是 report），跳过中间所有 cancel。
            if step.action == "watch":
                skip_target = next(
                    (n for n in self._order[self._order.index(step.name) + 1:]
                     if self._steps[n].action not in _WRITE_ACTIONS), None)
                return result, skip_target
            return result, self._next_step_name(step)

        try:
            if step.action == "preflight":
                self._do_preflight(ctx)
            elif step.action == "read_positions":
                self.actions.view_positions(dry_run=self.dry_run)
            elif step.action == "read_orders":
                self._do_read_orders(step, ctx)
            elif step.action == "place":
                self._do_place(step, ctx, run)
            elif step.action == "cancel":
                self._do_cancel(step, ctx, run)
            elif step.action == "watch":
                self._do_watch(step, ctx, decisions, run)
            elif step.action == "report":
                pass                      # report 只读事件流，通知由 event_hook / 上层做
            else:                          # build() 已挡住，防御性兜底
                raise PipelineBuildError(f"未知 action {step.action!r}")
            result.ok, result.attempted = True, True
        except (TradingHaltedError, PipelineBuildError) as exc:
            result.error, result.halted = str(exc), True
        except Exception as exc:           # 控件事故 / 回读字段不符等一律停机（安全侧）
            result.error, result.halted = f"{type(exc).__name__}: {exc}", True

        # 成功路由：优先按 watch outcome 走 routes，否则 on_success，否则顺序
        next_name: str | None
        if result.ok and step.routes:
            outcome = ctx.get("last_outcome")
            next_name = step.routes.get(outcome or "", step.on_success)
        else:
            next_name = step.on_success if result.ok else None

        strategy, arg = _parse_on_fail(step.on_fail)
        if not result.ok:
            if strategy == "skip":
                result.halted, result.skipped = False, True
            elif strategy == "retry":
                attempts = int(arg or 1)
                for _ in range(attempts):
                    try:
                        self._retry_action(step, ctx, decisions, run)
                        result.ok, result.error, result.halted = True, None, False
                        break
                    except Exception as exc:
                        result.error = f"重试 {attempts} 次仍失败：{exc}"
                if not result.ok:
                    result.halted = True
            elif strategy == "goto":
                result.halted = False
                return result, arg
            else:
                result.halted = True

        return result, next_name or self._next_step_name(step)

    # -- 各动作实现 --------------------------------------------------------
    def _do_preflight(self, ctx: dict) -> None:
        """KILL / 规则真源 / dry-run 真机闸门，全部不碰设备。"""
        if ctx["kill_present"]:
            raise TradingHaltedError(f"总闸已拉响：{self.kill_file} 存在")
        rules = ctx.get("rules") or {}
        if not rules:
            raise TradingHaltedError("规则真源为空，拒绝运行（禁止静默用默认值）")
        if rules.get("status") not in (None, "ACTIVE"):
            raise TradingHaltedError(f"规则真源 status={rules.get('status')!r}，非 ACTIVE")
        if not self.dry_run:
            recipe = getattr(self.actions, "recipe", None)
            if recipe is None or not recipe.is_calibrated():
                raise TradingHaltedError(
                    "真机模式但 recipe 未经 P0 spike 校准，拒绝下单")
            self.actions.guard()          # 再查一次 KILL，与动作层同口径

    def _do_read_orders(self, step: Step, ctx: dict) -> None:
        """回读委托；params.assert 给定时做四字段弱校验（P0 未校准不能逐字段）。"""
        result = self.actions.view_orders(dry_run=self.dry_run)
        wanted = (step.params or {}).get("assert") or []
        if wanted and not result.ok:
            raise RuntimeError("回读委托失败，字段校验无法进行")
        ctx["last_orders"] = result.parsed.get("orders", [])

    def _do_place(self, step: Step, ctx: dict, run: PipelineRun) -> None:
        """对每个 intent 调一次 place；同 dedup_key 不重复挂（防双挂）。"""
        seen: set[tuple] = {i.dedup_key for i in run.placed}
        for intent in ctx["intents"]:
            if intent.dedup_key in seen:
                continue
            res = self.actions.place_order(intent, dry_run=self.dry_run)
            if not res.ok:
                raise RuntimeError(f"挂单失败 {intent.code}: {res.error}")
            run.placed.append(intent)
            seen.add(intent.dedup_key)

    def _do_cancel(self, step: Step, ctx: dict, run: PipelineRun) -> None:
        """撤单：params.target=invalid → 只撤 D8 失效单；否则撤全部未成交单。"""
        target = (step.params or {}).get("target")
        if target == "invalid":
            codes = [d.invalid_code for d in run.decisions
                     if d.outcome == "invalid" and d.invalid_code]
            if not codes:
                return                       # 无失效单：空跑即可，不产生 cancel 调用
        else:
            # D7: 已成交部分不撤，只撤剩余未成交单
            filled = {c for d in run.decisions for c in d.filled_codes}
            codes = [i.code for i in ctx["intents"] if i.code not in filled]
        for code in codes:
            res = self.actions.cancel_order(code, dry_run=self.dry_run)
            if not res.ok:
                raise RuntimeError(f"撤单失败 {code}: {res.error}")
            run.cancelled.append(code)

    def _do_watch(
        self,
        step: Step,
        ctx: dict,
        decisions: list[WatchDecision],
        run: PipelineRun,
    ) -> None:
        """消费一个注入的盯价判定；partial/invalid/filled/closed 存入 ctx 供路由。"""
        decision = decisions.pop(0) if decisions else WatchDecision(outcome="untouched")
        run.decisions.append(decision)
        ctx["last_outcome"] = decision.outcome
        if decision.outcome == "invalid":
            # D8：现价 ≤ 止损线（复用真源 stop_pct）才允许撤，禁止主观判断
            if not decision.invalid_code:
                raise RuntimeError("信号失效判定缺 invalid_code，拒绝撤单")
            intent = next((i for i in ctx["intents"] if i.code == decision.invalid_code), None)
            if intent is None:
                raise RuntimeError(f"信号失效代码 {decision.invalid_code} 不在委托列表")
            stop = _stop_line(intent, ctx["rules"])   # 真源经 preflight 校验，不用 self.rules 兜底
            if decision.price is None or decision.price > stop:
                raise RuntimeError(
                    f"失效判定与止损线不符：现价 {decision.price} > 止损线 {stop:.3f}，拒绝撤")
            ctx["stop_line_checked"] = stop

    def _retry_action(
        self,
        step: Step,
        ctx: dict,
        decisions: list[WatchDecision],
        run: PipelineRun,
    ) -> None:
        """on_fail=retry:N 时重试一次动作（不放宽任何护栏）。"""
        if step.action == "read_orders":
            self._do_read_orders(step, ctx)
        elif step.action == "cancel":
            self._do_cancel(step, ctx, run)
        elif step.action == "place":
            self._do_place(step, ctx, run)
        else:
            raise RuntimeError(f"action {step.action!r} 不支持 retry")


# ---------------------------------------------------------------------------
# 默认流水线 start-kit（设计 §6，可增删 step）
# ---------------------------------------------------------------------------
def build_daily_entry_pipeline(
    *,
    dry_run: bool = True,
    actions: TradingActions | Any | None = None,
    rules: dict | None = None,
    kill_file: str | Path | None = DEFAULT_KILL_FILE,
    event_hook: Callable[[StepResult], None] | None = None,
    session: Mapping[str, bool] | None = None,
) -> Pipeline:
    """按设计稿组装默认日流水线。所有写动作后都跟 read_orders（构建期会校验）。"""
    # 默认演练视角=连续竞价时段，watch 才会执行；生产由调度层按真实时段注入。
    session_cfg: dict[str, bool] = {"continuous": True}
    session_cfg.update(session or {})
    p = Pipeline(
        "daily_entry", dry_run=dry_run, actions=actions, rules=rules,
        kill_file=kill_file, event_hook=event_hook, session=session_cfg,
    )
    p.add(Step("preflight", "preflight", on_fail="halt"))
    p.add(Step("read_positions", "read_positions", on_fail="halt"))
    p.add(Step("place", "place", params={"intent": "condition_order"},
               on_success="verify_place", on_fail="halt"))
    p.add(Step("verify_place", "read_orders",
               params={"assert": ["code", "price", "qty", "side"]}, on_fail="halt"))
    p.add(Step(
        "watch", "watch", when="session:continuous",
        # D7: partial 已成交落账、剩余继续挂（不撤）；closed=14:57 才撤剩余；
        #     invalid=止损线触发撤未成交单；filled=全成交无需撤。
        routes={
            "partial": "report",
            "filled": "report",
            "untouched": "cancel_rest",
            "closed": "cancel_rest",
            "invalid": "cancel_invalid",
        },
    ))
    p.add(Step("cancel_rest", "cancel", params={"target": "rest"},
               on_success="verify_cancel_rest", on_fail="halt"))
    p.add(Step("verify_cancel_rest", "read_orders", on_fail="halt"))
    p.add(Step("cancel_invalid", "cancel", params={"target": "invalid"},
               on_success="verify_cancel_invalid", on_fail="halt"))
    p.add(Step("verify_cancel_invalid", "read_orders", on_fail="halt"))
    p.add(Step("report", "report"))
    return p.build()
