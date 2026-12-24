# 流水线后台配置设计 —— 控制台可视化编排（DB 草稿 + JSON 真源）

日期：2026-11-26 ｜ 状态：设计稿（待用户批准）｜ 前置文档：`2026-11-26-auto-trading-pipeline-design.md`、`2026-11-02-tablet-auto-trading-executor-design.md`

---

## 0. 一句话

把 `stock_selector/broker/pipeline.py` 的 Step DSL 从 Python 代码里搬进 www.luro.uno 控制台：超管可视化编排 step → 服务端强校验 → 存 DB 草稿 → 先 dry-run 预览 → 点「应用」才原子写真源文件 → 执行器只读热加载。**本稿只定契约，不写码。**

## 1. 现状与范式复用

### 1.1 后台是哪一个

- 真正的管理后台 = `stock_selector_api/frontend/static/`（FastAPI `main.py:95-108` 自托管静态，nginx 只转发，www.luro.uno）。
- `uniapp/` 是手机 App，**没有任何配置/规则页面**，本设计不涉及。
- FastAPI 路由前缀 `/api/v1`（`config.py:24`），统一响应 `{success, code, message, data}`（`core/response.py:6-7`）。

### 1.2 最高价值范本：规则集（rulesets）

规则集已经跑通了和流水线几乎同构的链路，照抄而不是另起炉灶：

| 环节 | 规则集现有实现 | 流水线复用方式 |
|---|---|---|
| 结构化编辑 | `frontend/static/js/pages/rulesets.js:45-218` state→DOM→state | step 卡片编辑器照此模式 |
| 服务端编译校验 | `services/ruleset_service.py:49-93` build + validate | 换成 `Pipeline.build()` + Step 语义校验 |
| DB 版本行 | `db/sql/ruleset.py` `rule_sets` + `is_active` 排他 | 新建 `pipeline_definitions` 同构表 |
| 原子写真源 | `ruleset_service.py:118-135` tmp + `os.replace` | 原样复用，只换路径 |
| 应用即切换 | `apply_rule_set()` L274-294 `deactivate_all` → active → 写文件 | 同构 |
| 消费方热读 | `plugin/portfolio/rules.py:40,77-84` 按 mtime 读 | 执行器每轮读真源 |
| 「保存≠生效」提示 | `rulesets.js:273` 明确提示 | 同款提示 |

**另一个可复用范式**：通知渠道的元数据驱动表单——后端下发 `fields/secret_fields/required`（`services/notify/channels.py:18-47`），前端按元数据渲染控件。流水线用同一手法下发「动作白名单 + 每个动作的 params 字段定义 + when/on_fail/routes 枚举」，前端不用写死 7 种 step 的表单。

### 1.3 原子写工具（直接用）

`services/notify/channels.py:76-82`、`services/ruleset_service.py:131-135` 的 `mkstemp` / `*.json.tmp` + `os.replace`。半截 JSON 会让热读方退回默认，必须原子替换。

## 2. 已拍决策（2026-11-26，实现必须遵守）

| # | 决策 | 落点 |
|---|---|---|
| C1 | **DB 草稿 + 生成 JSON 真源** | 编辑存 `app.pipeline_definitions`；应用后原子写 `config/pipeline_active.json`；执行器只读该文件 |
| C2 | **全量可视化编辑** | step 增删改、排序、改动作、改路由、改参数全在界面完成 |
| C3 | **超管专属 + 改密二次确认** | 新权限 `pipeline:*` 仅挂 superadmin；复用现有 428 改密网关；应用时再确认一次 |
| C4 | **本轮只写设计文档** | 批准后再写码 |

## 3. 唯一真源与数据流

```
控制台编辑 ──保存──> app.pipeline_definitions(draft, 版本行)
                          │
                          ├──dry-run──> 服务端 build + 跑一遍 ──> PipelineRun JSON（事件流预览）
                          │
                          └──应用──> 校验 ──> deactivate_all ──> is_active=1
                                        ──> 原子写 config/pipeline_active.json
                                        ──> 时间戳备份旧文件
执行器每轮 ──只读──> config/pipeline_active.json ──> Pipeline.from_dict(...).run()
```

**真源纪律**（项目反复出过"第二份口径"事故，写死）：

1. `config/pipeline_active.json` 是流水线定义的**唯一真源**；`app.pipeline_definitions` 是编辑态/历史，**不是运行时真源**。
2. 执行器**只读**真源，永不回写；和 `paper_book_rules.json`（影子账真源）完全隔离，互不 import。
3. 真源文件带 `definition_id / version / applied_at / source=admin`，与 `data/rules/active.json` 同构。
4. 删除真源文件 = 执行器退回内置 `build_daily_entry_pipeline()`（明确的安全默认，不是静默空跑）。

## 4. 数据结构

### 4.1 新表 `pipeline_definitions`（照抄 `rule_sets` 风格）

```python
class PipelineDefinition(Base, IdMixin, TimestampMixin):
    __tablename__ = "pipeline_definitions"
    name:        Mapped[str]  = mapped_column(String(64), nullable=False)
    remark:      Mapped[str]  = mapped_column(String(200), default="")
    steps_json:  Mapped[str]  = mapped_column(Text, default="[]")  # [{name,action,when,params,on_success,on_fail,routes}]
    dry_run:     Mapped[bool] = mapped_column(Boolean, default=True)
    is_active:   Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    validate_ok: Mapped[bool] = mapped_column(Boolean, default=False)   # 最近一次校验通过
    validate_err:Mapped[str]  = mapped_column(String(512), default="")
    created_by:  Mapped[str]  = mapped_column(String(64), default="")  # 修改人审计（补 rule_sets 的缺口）
    updated_by:  Mapped[str]  = mapped_column(String(64), default="")
    applied_at:  Mapped[DateTime | None] = mapped_column(DateTime, nullable=True)
    applied_by:  Mapped[str]  = mapped_column(String(64), default="")
```

- 沿用 `IdMixin/TimestampMixin`（`db/sql/base.py`），迁移用项目现有 Alembic/建表流程。
- 版本历史：**每次 update 先复制一行旧版本**（`version_of` 字段指向原 id，`is_active=False`），实现一键回滚；不另建审计表。
- seed 加权限码 `pipeline:list/create/update/delete/dry_run/apply` 与菜单 `#/pipelines`，**只挂 superadmin 角色**（`db/seed.py:17-72` 是 create-if-missing，已有库要手动补行——实现时写一段幂等补行脚本）。

### 4.2 真源文件 `config/pipeline_active.json`

```json
{
  "definition_id": "<uuid>",
  "version": 7,
  "source": "admin",
  "applied_at": "2026-11-26 19:40:00",
  "applied_by": "admin",
  "dry_run": true,
  "steps": [
    {"name": "preflight", "action": "preflight", "on_fail": "halt"}
  ]
}
```

### 4.3 Step 序列化缺口要先补（前置任务）

`pipeline.py` 目前只有 dataclass，**没有 `from_dict` / JSON Schema**，且 `build()` 只校验拓扑。写后台前必须先补：

1. `Step.to_dict()` / `Step.from_dict()` / `Pipeline.to_dict(steps)` / `Pipeline.from_dict(payload)`（用 `dataclasses.asdict`，字段白名单过滤）。
2. `validate_step(step) -> list[str]` 语义校验（服务端强校验的核心）：
   - `action` ∈ `ALLOWED_ACTIONS`（已有）
   - `when` ∈ 已知 section/key 白名单：`session:{continuous,pre_open,closed}`、`result:{filled,partial,invalid,untouched,closed}`、`kill:absent`
   - `on_fail` ∈ `halt|skip|goto:<存在step>|retry:<正整数>`
   - `params` 按动作元数据校验键与类型（如 `cancel.target ∈ {rest,invalid}`，`read_orders.assert` 只能是四字段子集，`place.intent` 只能是 `condition_order`）
   - `routes` 的 key ∈ watch outcome 枚举 `{filled,partial,invalid,untouched,closed}`，value 指向存在的 step
   - step 名唯一、非空、合法字符集；不允许自环（goto 自己）
3. `Pipeline.build()` 内部调用上述校验，确保**后台保存 / dry-run / 应用 / 执行器加载四条路径共用同一份校验**（一处真源）。

## 5. API 契约（新建 `api/v1/pipelines.py`）

全部挂 `dependencies=[Depends(require_superuser), Depends(ensure_password_current)]`（超管 + 改密网关，落实 C3；`require_superuser` 可复用 `dependencies.py` 里 superuser 判断，没有就新加一个）。

| 方法 | 路径 | 权限 | 行为 |
|---|---|---|---|
| GET | `/pipelines/options` | `pipeline:list` | 下发动作白名单 + 每动作 params 字段元数据 + when/on_fail/routes 枚举（元数据驱动表单） |
| GET | `/pipelines` | `pipeline:list` | 列表（含 is_active / dry_run / validate_ok / applied_at） |
| GET | `/pipelines/{id}` | `pipeline:list` | 单条详情 + steps_json 解析后的结构 |
| POST | `/pipelines` | `pipeline:create` | 新建草稿；**保存时即调校验**，不通过则 422 + 具体错误 |
| PUT | `/pipelines/{id}` | `pipeline:update` | 改草稿；先复制旧版本为历史行；再校验 |
| DELETE | `/pipelines/{id}` | `pipeline:delete` | 删除草稿（活动版本禁止删除，先切换） |
| POST | `/pipelines/{id}/validate` | `pipeline:update` | 只跑 `Pipeline.build()` 返回 `{ok, errors}` |
| POST | `/pipelines/{id}/dry-run` | `pipeline:dry_run` | 用草稿跑一遍（真源无关），返回 `PipelineRun.to_dict()`；**永远 dry_run=True，不接受 body 覆盖** |
| POST | `/pipelines/{id}/apply` | `pipeline:apply` | 见 §6 应用流程 |

响应统一 `ok(data)`；错误用现有 `BizError/NotFoundError`（`core/exceptions.py`）。

## 6. 应用流程（`apply`）

严格顺序，任何一步失败即中止、不写真源：

1. **鉴权二次确认**：body 必须带 `confirm=True` 且 `password_current`（现密码）校验通过——这就是"改密二次确认"（428 网关保证近期改过密码，apply 再验一次当前密码）。
2. **强校验**：重新 `Pipeline.from_dict(steps).build()`，不通过 422。
3. **闸门检查**：真源 `dry_run=False` 时必须 `EASTMONEY_RECIPE.is_calibrated()` 且 KILL 文件不存在；不满足 ⇒ 422「recipe 未校准 / 总闸拉响，禁止应用真机配置」。**注意：草稿可以存，但应用不了**。
4. **dry-run 门槛**：该 definition 必须有过至少一次成功的 `dry-run` 记录（`last_dry_run_ok` 字段），否则 422「请先试运行」。
5. **排他切换**：`deactivate_all(except_id)` → `is_active=True`、`applied_at/by` 落库。
6. **备份旧真源**：存在则 `cp` 到 `config/backup/pipeline_active_<时间戳>.json`（复用影子账 backup_* 惯例）。
7. **原子写真源**：`tmp = path.with_suffix(".json.tmp")` → `write_text` → `os.replace(tmp, path)`。
8. 返回 `{applied, version, dry_run, backed_up}`，钉钉推一条配置变更通知（复用 `notify` 渠道，走 paper_book 的同款口径——注意不要走会静默丢的 `notify_service.emit()`，见 `paper_book_rules.json:257`）。

**与规则集的差异**：规则集 apply 后会投递回放；流水线 apply 后**不自动跑真机**，只写真源，由执行器下一轮自己读到。

## 7. 前端页面（无构建控制台）

新增 `frontend/static/js/pages/pipelines.js`，在 `index.html` 的 script 列表里加一行，`app.js` 的 `PAGES` 加 `#/pipelines` 映射，`db/seed.py` 加菜单。

### 7.1 页面结构（复用 `rulesets.js` 的 state→DOM→state 模式）

- **列表区**：`AppTable.renderTable`，列 = 名称 / 步数 / dry_run 徽标 / 校验状态 / 活动徽标 / 应用时间 / 操作（编辑/复制/试运行/应用/删除，按 `hasPerm('pipeline:*')` 显隐）。
- **编辑器区**：step 卡片纵向列表，每张卡片：
  - 拖拽手柄排序（简单实现：上移/下移按钮，避免引入拖拽库）
  - `name` 文本框、`action` 下拉（来自 `/pipelines/options`）
  - `when` 两段下拉（section / key，来自元数据）
  - `on_fail` 下拉 + `goto` 目标下拉
  - `params` 按元数据动态渲染（复用 `notify_channels.js:96-130` 的手法）
  - `routes` 五行 outcome→step 下拉（仅 watch 动作显示）
  - 删除按钮；底部「+ 添加 step」。
- **校验区**：右侧/底部红框列出 `validate` 返回的具体错误（"step place 后缺 read_orders"这类），点错误定位到卡片。
- **操作区**：保存草稿 / 试运行（弹出事件流时间线）/ 应用（密码二次确认弹窗）。

### 7.2 API 封装

`frontend/static/js/api.js` 加 `Pipelines` 段（照 L177-185 的 RuleSets 段写），复用 `request()` 的 Bearer/401 刷新/428 跳改密/统一 toast。

### 7.3 前端只是便利性，不是安全边界

`hasPerm()` 只控制按钮显隐（`app.js:178-182` 现有做法）。**所有权限与校验必须在服务端重复一遍**——前端传来的 steps 一律当不可信输入。

## 8. 三道护栏（不可被配置绕过）

1. **配置层动不了护栏**：KILL、防双挂、回读拓扑、失败即停全部焊在 `Pipeline.build()`/`run()` 里；后台只传 step 声明。前端即使伪造 JSON 把 `preflight` 删掉，服务端 `build()` 校验 + 动作层 `guard()` 双保险仍拦住。
2. **真机闸门**：`dry_run=false` 的配置能保存、能试运行，但 `apply` 被 recipe 校准 / KILL 两道闸拒；P0 spike 未过前真机配置永远应用不了。
3. **账本隔离**：流水线配置与 `paper_book_rules.json`（影子账）零交叉；流水线只驱动真实 App，真实成交走 app.db `trade_records`。

## 9. 执行器侧改动（后续轮次，本稿不实现）

- `pipeline.py` 加 `Pipeline.load_active(path)` 只读真源文件（复用 `from_dict` + `build()`）。
- 谁来调 `run()`：按原设计 §5.1 的 `tablet_executor.py` 常驻 supervisor 程序；**不放进 API 进程**（8010 是单进程 + APScheduler，塞进去会重复调度，见 `deploy/selectstock-api.conf:6`）。
- `exec_events` 落库表还是 jsonl、钉钉推哪些事件：另稿定；本稿只保证 `PipelineRun.events` 可 JSON 化（`pipeline.py:94-104,138-151` 已具备）。
- 真源改动生效：执行器每轮 `load_active()` 读文件，天然热加载，无需 supervisor 重启（与 `data/rules/active.json` 同款）。

## 10. 验收线（实现阶段单测）

1. `Step.from_dict/to_dict` round-trip 保真；恶意字段被白名单过滤。
2. `validate_step` 拒绝：非法 action / 非法 when section / 非法 on_fail / routes 指向不存在 step / 写动作后无回读 / 自环。
3. 四条路径（保存 / validate / dry-run / apply / 执行器 load）调用**同一个** build 校验（monkeypatch 计数）。
4. apply 顺序：未确认密码 / 未试运行 / recipe 未校准 / KILL 存在 ⇒ 不写真源且返回明确错误。
5. apply 成功：排他 is_active、旧真源备份、tmp+os.replace 原子写、真源字段完整。
6. 删真源文件 ⇒ 执行器回退内置默认流水线。
7. 权限：非 superadmin / 未改密 ⇒ 所有写接口 403/428。
8. 前端传伪造 steps（删 preflight / 加未知 action）⇒ 服务端 422，真源不变。
9. seed 幂等：已有库补权限/菜单不重复。
10. 审计：每次 update 留历史行，apply 记 applied_by/at。

## 11. 本轮范围边界

本稿批准后，实现顺序建议：
1. **前置**：`pipeline.py` 补序列化 + `validate_step`（§4.3）——这一步是后面所有的地基。
2. **后端**：表 + 迁移 + seed 补行 + `api/v1/pipelines.py` + service（apply 流程）。
3. **前端**：`pipelines.js` + `index.html`/`app.js` 接线 + 菜单。
4. **验证**：§10 的 10 条单测 + 控制台手工走一遍保存→试运行→应用。

执行器接真机（§9）与 `exec_events` 落盘**不在本轮**，等 P0 spike 过后另起。
