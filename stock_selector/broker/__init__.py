"""broker 包 —— 平板 / ADB 执行驱动层。

分层（见 docs/superpowers/specs/2026-11-02-...executor-design.md §5.1）：
  - ``uia_driver``：uiautomator2 通用动作封装（连接、点击、输入、等待、截图、dump…）
  - ``hierarchy`` ：控件树 XML 解析纯函数（定位、筛选、自绘层判定）
  - 每 App 的控件 recipe 后续放在 ``recipes/<broker>.py``，只引用本层的动作与选择器。

本包只做动作与解析，不含交易规则、不计算价格/股数、不自动下单。
``trading`` 是挂单/撤单/查持仓的动作编排层：参数读 smart_condition_orders_real.json
（只搬运不计算），默认 dry-run、KILL 总闸、未校准 recipe 拒绝真机下单，
真实成交不回写影子账本（账本各自独立）。
"""
from .uia_driver import (
    OpResult,
    Selector,
    UIAHaltError,
    UIDriver,
    by_cls,
    by_desc,
    by_rid,
    by_text,
    by_text_contains,
    by_xpath,
    connect,
    device_probe,
)
from .hierarchy import (
    UiNode,
    find_nodes,
    find_one,
    is_webview_or_compose,
    iter_nodes,
    parse_hierarchy,
    summarize,
)
from .trading import (
    ConditionOrderFeed,
    DEFAULT_CONDITION_ORDERS,
    DEFAULT_KILL_FILE,
    TradeIntent,
    TradeResult,
    TradingActions,
    TradingHaltedError,
)
from .recipes import BrokerRecipe, EASTMONEY_RECIPE, RECIPE_UNVERIFIED
from .pipeline import (
    ALLOWED_ACTIONS,
    Pipeline,
    PipelineBuildError,
    PipelineRun,
    Step,
    StepResult,
    WatchDecision,
    build_daily_entry_pipeline,
    validate_step,
    validate_steps,
    step_options,
    STEP_FIELDS,
)

__all__ = [
    "UIDriver", "Selector", "OpResult", "UIAHaltError", "connect", "device_probe",
    "by_text", "by_text_contains", "by_rid", "by_desc", "by_cls", "by_xpath",
    "UiNode", "parse_hierarchy", "iter_nodes", "find_nodes", "find_one",
    "is_webview_or_compose", "summarize",
    "TradeIntent", "TradeResult", "ConditionOrderFeed", "TradingActions",
    "TradingHaltedError", "DEFAULT_CONDITION_ORDERS", "DEFAULT_KILL_FILE",
    "BrokerRecipe", "EASTMONEY_RECIPE", "RECIPE_UNVERIFIED",
    "Step", "StepResult", "Pipeline", "PipelineBuildError", "PipelineRun",
    "WatchDecision", "ALLOWED_ACTIONS", "build_daily_entry_pipeline",
    "validate_step", "validate_steps", "step_options", "STEP_FIELDS",
]
