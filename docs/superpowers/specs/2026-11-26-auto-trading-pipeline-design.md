# 自动交易流水线设计 —— 声明式步骤编排层（pipeline / step DSL）

日期：2026-11-26 ｜ 状态：设计稿（待用户批准）｜ 前置文档：`2026-11-02-tablet-auto-trading-executor-design.md`、`2026-11-02-p0-spike-checklist.md`

---

## 0. 一句话

在已有的「决策层 → 动作层 → 驱动层」之上补一层**编排层**：把挂单 / 撤单 / 回读 / 盯价等原子动作声明成一串 step，像搭积木一样组合成后台流水线；护栏（KILL、防双挂、回读确认、失败即停、真金闸门）焊在骨架里，**不随 step 组合被绕过**。本文只定契约，不写实现，且**默认 dry-run**。

## 1. 缘起与定位

用户 2026-11-26 的两句话定了本文范围：

- 「自动交易考虑很多：挂多少、一直不成交怎么办、什么情况撤单」→ 已挖出真源口径（§4），这些是流水线里各 step 的判定依据。
- 「后台做个自动化交易流水线，每个动作都能像写代码一样自动组合」→ 缺的就是编排层。

四层架构与本文边界：

```
① 决策层   select_results / 条件单 smart_condition_orders_real.json
           → 只出参数（price/qty），不碰设备            [已有]
② 编排层   Pipeline + Step DSL                          [本文新增，未实现]
           → 组合动作、定路由、落事件；护栏焊在骨架里
③ 动作层   stock_selector/broker/trading.py             [已有]
           → place_order / cancel_order / view_orders / view_positions
             每个动作自带 KILL、防双挂、回读、失败即停
④ 驱动层   stock_selector/broker/uia_driver.py + recipe [已有，recipe 待 spike]
           → uiautomator2 真机操作 → 东方财富 App
```

**编排层不是新权限层**：它不重新实现任何护栏、不直接调用 `UIDriver`、不计算价量。它只做三件事——按声明顺序调动作层的公开方法、按 `on_success/on_fail` 决定下一步、把每个 `TradeResult` 落成事件。

## 2. 目标 / 非目标 / 反目标

**目标**

- G1 用声明式 step 串出一条完整日流水线：预检 → 回读持仓 → 挂单 → 挂后回读 → 盯价（部分成交 / 信号失效分支）→ 收盘撤剩余 → 撤后回读 → 日报。
- G2 增删一个 step、换一个动作、改一条失败路由，就能改变流水线行为，不动动作层代码。
- G3 全链路参数仍由决策层给，编排层与动作层**只搬运不计算**（继承原设计 G3）。
- G4 任何 step 组合都绕不过护栏；单测可在无设备、无 u2 环境下跑通整条流水线（注入假动作）。

**非目标**

- 不写调度常驻进程（supervisor 配置、09:00 建计划）— 沿用原设计 §5.1，后续单独落。
- 不做盘中实时追价 / 改价（方案 A 范畴），v1 一次机会。
- 不碰影子账本 `paper_book`，真实成交真相源仍是 app.db `trade_records`。
- 本文阶段不写任何实现代码，只产出契约与单测设计。

**反目标（哪怕功能正常也算失败）**

- step 组合能绕过 KILL / 防双挂 / 回读确认 / 真金闸门。
- 编排层自算价格或股数（G3 缺陷）。
- 编排层直接调 `UIDriver` 绕过 `TradingActions` 的护栏。
- 失败静默：step 失败却没有落事件、没有推通知。

## 3. 已拍决策（2026-11-26，实现必须遵守）

| # | 决策 | 落点 |
|---|---|---|
| D1 | 同信号双执行、账本独立 | 参数读条件单；不 import paper_book、不写 book.jsonl |
| D2 | 参数读真实条件单（只搬运不计算） | `ConditionOrderFeed` → `TradeIntent`，整手校验；执行层自算即报错 |
| D3 | 真实成交不回写影子账 | 持仓解析标 `UNAUTHENTICATED`；真相源 app.db trade_records |
| D4 | P0 未过先做骨架 + dry-run | recipe `unverified`，真机下单硬拒 |
| D5 | **挂单 -2% 照搬** | 决策层条件单 `order.price` 已是 `signal_close×0.98`（5.34×0.98=5.23），编排层只搬运 |
| D6 | **撤单必去 App 回读确认** | `cancel_order` 后强制跟 `view_orders` 回读；不符重试 2 次，仍失败告警 + KILL |
| D7 | **部分成交 → 留剩余继续挂** | 已成交落账、剩余委托有效到 14:57 一起撤；不重挂、不追价（与影子口径一致） |
| D8 | **信号失效撤单，判据复用止损线 -5%** | 盘中盯价 step 增加失效分支：现价 ≤ 成本×(1−5%) → 撤未成交单（见 §6.3 冲突说明） |

## 4. 挂单生命周期（真源口径，各 step 的判定依据）

来源：`config/paper_book_rules.json` 的 `entry` / `execution` 段，实现在 `scripts/paper_order_pricing.py`、`scripts/paper_execution.py`、`scripts/paper_watcher.py`。**编排层不得另写一份时段常量或默认阈值**。

### 4.1 挂多少

- 铁律：`limit_price = 信号日收盘 × (1 + buy_dip)`，`buy_dip = -0.02`；基准必须是**信号日收盘**（= 盯盘日昨收），不是信号日前收。
- 两道硬闸：① 比例闸 `limit/信号日收盘 ≈ 0.98`（容差 0.6%）；② 跌停闸 `limit ≥ 信号日收盘×(1−10%)`。
- 事故依据：601188 曾错挂 4.11（< 跌停 4.15）、605577 曾错挂 14.01（应 15.42），两道闸为此而设。

### 4.2 一直不成交怎么办

「不成交」是设计内正常分支，不追高：

| 情形 | 处置 |
|---|---|
| 9:15–9:25 集合竞价 | 登记委托，不判成交、不废单、不用瞬时虚拟价 |
| 开盘价 > 限价 | 委托继续有效，盘中回落到限价才成交 |
| 停牌 / 无量 / 价格越界 / 快照过期 | 无效报价，继续等有效快照，不写账本、不推假信号 |
| 14:57 仍未触及 | 撤单，记「未触及」，收盘复盘 |

### 4.3 什么情况撤单

真源原有三条机械条件：14:57 时间到、涨停封板 give up、KILL 总闸。**D8 新增第四条**：现价 ≤ 成本×(1−5%) 的信号失效撤单。

## 5. Step 契约（核心）

### 5.1 数据结构（建议，实现时定稿）

```python
@dataclass
class Step:
    name: str                       # 流水线内唯一
    action: str                     # 动作白名单名，见 §5.2
    when: str | None = None         # 前置条件表达式（时段 / KILL / 上一步结果），可选
    params: dict | None = None      # 参数来源描述（如 from="intent@place"），不写死价量
    on_success: str | None = None   # 下一个 step 名；None = 顺序下一步
    on_fail: str | None = None      # halt | retry:2 | skip | goto:<step>
    timeout: float | None = None    # 该 step 允许耗时，超时按 on_fail 处理
    routes: dict | None = None      # 按 watch outcome 分支：{outcome: next_step}
                                    # watch 专用；filled/partial/invalid/closed/untouched
```

```python
@dataclass
class StepResult:
    step: str
    ok: bool
    result: TradeResult | None      # 动作层原始返回，原样保留
    error: str | None
    halted: bool                    # 任一动作 halted=True → 全局停机
    skipped: bool = False
```

### 5.2 动作白名单（编排层唯一可调的东西）

| action | 对应动作层方法 | 备注 |
|---|---|---|
| `preflight` | 内置：查 KILL / recipe 校准 / 数据新鲜 | 不碰设备 |
| `read_positions` | `TradingActions.view_positions()` | 只读 |
| `read_orders` | `TradingActions.view_orders()` | 只读，回读用 |
| `place` | `TradingActions.place_order(intent)` | 写动作 |
| `cancel` | `TradingActions.cancel_order(intent)` | 写动作，自带 2 次重试 |
| `watch` | 盯价判定（纯函数 + read_orders），输出 partial / invalid / filled | 不直接操作设备 |
| `report` | 通知钩子（钉钉日报） | 读事件流 |

编排器启动时校验：所有 step 的 `action` 必须在白名单内，否则拒绝构建流水线（防止写 step 时手滑拼错动作名导致静默跳过）。**编排层不暴露 `UIDriver` 的任何方法给 step** —— 想加新设备动作，先在动作层加带护栏的方法并进白名单。

### 5.3 护栏焊死点（不可绕过）

1. **KILL 总闸**：`preflight` 每轮检查；动作层 `guard()` 每个写动作再查一次。step 里写 `on_fail=skip` 也跳不过 KILL。
2. **防双挂**：沿用动作层 `_sent` 未终态集合；编排层不得为同一 `dedup_key` 连发两次 `place`。
3. **回读确认**：`place` 后必须存在 `read_orders`（校验四字段）；`cancel` 后必须存在 `read_orders`。编排器在构建时校验这条拓扑约束——缺回读 step 直接拒绝构建，不是运行时才报错。
4. **失败即停**：任何 step 返回 `halted=True` 或 `ok=False` 且 `on_fail` 未显式给 `skip/retry/goto` → 全局 `halted`，后续 step 全停。
5. **真金闸门**：`Pipeline(dry_run=True)` 默认；`dry_run=False` 时仍要过 recipe 校准 + 无 KILL + 闸门版本（P0–P3）三关，任一不过按 `halted` 处理。
6. **权限隔离**：编排层唯一设备入口是 `TradingActions` 的公开方法；import 检查可在单测里断言编排模块不 import `UIDriver` 的写方法。

## 6. 默认流水线（start-kit，可增删 step）

```python
pipeline = Pipeline("daily_entry", dry_run=True)   # 默认演练

pipeline.add(Step("preflight",      "preflight",   on_fail="halt"))
pipeline.add(Step("read_positions", "read_positions", on_fail="halt"))
pipeline.add(Step("place",          "place",       params={"intent": "condition_order"},
                  on_success="verify_place", on_fail="halt"))
pipeline.add(Step("verify_place",   "read_orders",  params={"assert": ["code","price","qty","side"]},
                  on_fail="halt"))
pipeline.add(Step("watch", "watch", when="session:continuous", routes={
    "partial": "report",      # D7: 已成交落账，剩余继续挂，不撤
    "filled":  "report",      # 全成交无需撤
    "untouched": "cancel_rest",  # 14:57 未触及 → 撤剩余
    "closed":  "cancel_rest",
    "invalid": "cancel_invalid", # D8: 止损线触发 → 撤未成交单
}))
pipeline.add(Step("cancel_rest", "cancel", params={"target": "rest"},
                  on_success="verify_cancel_rest", on_fail="halt"))
pipeline.add(Step("verify_cancel_rest", "read_orders", on_fail="halt"))   # D6
pipeline.add(Step("cancel_invalid", "cancel", params={"target": "invalid"},
                  on_success="verify_cancel_invalid", on_fail="halt"))
pipeline.add(Step("verify_cancel_invalid", "read_orders", on_fail="halt"))
pipeline.add(Step("report", "report"))
```

> 实现说明：`build_daily_entry_pipeline()` 默认 `session={"continuous": True}`（演练视角），
> 生产由调度层按真实时段注入；`watch` 被跳过时直接跳到下一个非写动作 step，
> 绝不因跳过而顺序走到 `cancel` 误撤单。

### 6.1 路由语义

- `on_success` 缺省 = 顺序执行下一步；显式给名字 = 跳转（用于分支）。
- `when` 是**纯函数判定**，不产生设备动作：`session:*` 读真源时段，`result:*` 读上一步 `StepResult`。
- `watch` 是长驻判定 step：按轮询间隔（原设计 ≥60s）重复调用，只在 `filled / partial / invalid / 14:57` 四种结果之一出现时退出并返回路由。

### 6.2 部分成交（D7）

`watch` 输出 `partial` → 已成交部分落账（真相源 app.db），剩余委托**保持原单继续有效**，不做撤单重挂；到 14:57 由 `cancel_rest` 统一撤。这样与影子账本「委托继续有效、收盘未触及撤单」一致，也不引入追价 / 双挂风险。

### 6.3 信号失效撤单（D8）—— 冲突说明

这是对用户原设计 §7「盘中只看不动、除收盘外不主动撤单」的**明确扩展**，用户 2026-11-26 拍板要，判据复用已有止损线：

- 触发：盯价轮次读到有效快照（`quote_validity` 闸全部通过），且 `现价 ≤ 买入成本 × (1 + exit.stop_pct)`（stop_pct = -0.05）。
- 动作：撤掉该票**未成交**的委托（已成交部分不动），状态记 `invalidated_by_stop`，推通知说明触发价与现价。
- 与止损出场的边界：本分支只撤「未成交买单」，不是卖出持仓；持仓的止损卖出仍由影子账本体系负责，两套不混。
- 实现注意：复用 `paper_exit_fill.stop_line()` 的计算口径，禁止另写一份 -5% 常量；若真源缺失或非 ACTIVE，按 `halted` 处理而非静默用默认值。

### 6.4 撤单回读（D6）

`cancel` 动作层已内置「撤单后回读委托列表、字段不符重试 2 次」。编排层强制在每次 `cancel` 后接一个 `read_orders` step 做二次确认（动作层回读 + 编排层回读，双保险）；二次仍见该单 → `halt` + 告警。dry-run 时回读 step 只读不写、不产生真实撤单。

## 7. 状态机与幂等（继承原设计 §5.3）

`exec_orders` 状态（表结构沿用原设计，不由编排层新建表）：
`planned → sent → (ack | noack) → (filled | partial | cancelled_at_close | invalidated_by_stop | expired | failed_stop)`。

- 幂等键 `(plan_id, code, side, price, qty)`，与动作层 `TradeIntent.dedup_key` 对齐。
- 重启恢复：流水线启动第一步 `preflight` 必须回读 App 委托列表与本地状态合并后，才允许任何写 step；本地状态从属于实盘事实。
- 事件流：每个 `StepResult` 落一条 `exec_events`（step 名、动作、ok/halted/skipped、TradeResult 原文、截图目录、时间戳），日报直接读事件流生成，不另建一套账。

## 8. 无设备可测（实现验收线）

实现阶段单测必须在无 u2、无平板环境跑通，注入假 `TradingActions`：

1. 默认 dry-run：整条流水线跑完不产生任何真实写动作。
2. step 组合：删掉一个 step / 换一个动作 / 改一条 `on_fail` 路由，行为随之改变（证明「像写代码一样组合」）。
3. 缺回读 step → 构建期拒绝（§5.3 第 3 条）。
4. KILL 存在 → 任何 step 组合都 `halted`。
5. `halted` 后所有后续 step 不执行。
6. `partial` → 剩余保持挂单，无 `cancel` 写动作，14:57 才撤。
7. `invalid`（现价 ≤ 止损线）→ 撤未成交单，已成交部分不动。
8. 撤单二次回读仍见单 → `halt` + 告警事件。
9. 编排模块不 import `UIDriver` 写方法（权限隔离）。
10. 用真实条件单 3 笔（卖 002164/588780、买 002419）跑 dry-run，事件流完整、价量原样搬运。

## 9. 真金闸门与回滚

- 闸门完全继承原设计 §6：P0 spike → P1 影子 20 日 → P2 最小真金 → P3 扩量。编排层不提供任何跳过闸门的开关。
- P0 未过前：`recipe.calibration=unverified`，`place` 真机模式硬拒；流水线只能在 dry-run / 假动作下运行。
- 回滚：编排层是纯新增包（`stock_selector/exec/` 或 `broker/pipeline.py`，实现时定），删除即净；不动 uia_driver / trading / recipe / 影子账任何既有文件。

## 10. 待用户批准后进入实现

本文批准后才写码，实现顺序：先写 `Step/Pipeline` 契约 + 白名单 + 构建期护栏校验 + 上述 10 条单测 → 假动作跑通默认流水线 → 再考虑接调度常驻进程。P0 spike 完成前不接真机。
