"""services/pipeline_service.py — 自动化交易流水线的草稿/校验/试运行/应用。

与 ruleset_service 同构：后台编辑存 DB（草稿+历史），点「应用」才原子写真源
config/pipeline_active.json；执行器每轮只读该文件热加载，不进 API 进程。

四条路径（保存 / validate / dry-run / apply）与执行器 load_active 共用
:func:`_build` → `Pipeline.from_dict`（内部 build）这一份校验，杜绝「一处松四处漏」。

真源纪律：
- config/pipeline_active.json 唯一运行时真源；DB 只是编辑态/历史。
- 与 paper_book_rules.json（影子账真源）零交叉；本模块只读它的规则做演练校验，
  绝不写它，真实成交也不回写任何影子账本。
"""
from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from config import REPO_ROOT, settings
from core import security
from core.exceptions import BizError, NotFoundError
from repositories import pipeline_defs_repo

logger = logging.getLogger("pipeline_service")

# 后端进程以 backend/ 为 cwd，sys.path 里没有仓库根；显式加一次才能 import broker 包。
# 必须 append 不能 insert(0)：仓库根也有一个同名 `scheduler` 包（只有 scheduler.py），
# 抢在 backend/scheduler 前面会让 main.py 的 `from scheduler.scheduler_ import ...` 启动失败，
# 连带 APScheduler 里的 23:30 消息面推送一起没了（2026-11-28 实测）。
if str(REPO_ROOT) not in sys.path:
    sys.path.append(str(REPO_ROOT))


def _broker():
    """延迟导入 broker 包（含 pip dependencies），避免无关接口启动即加载执行层。"""
    from stock_selector.broker import pipeline as p
    return p


def active_path() -> Path:
    return Path(settings.pipeline_active_file)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _loads(text: str, default):
    try:
        return json.loads(text or "")
    except (TypeError, ValueError):
        return default


def _build(steps: list[dict], dry_run: bool = True, *, name: str = "pipeline"):
    """唯一的构建入口：四条路径与执行器加载都走这里，校验只有一份真源。"""
    p = _broker()
    return p.Pipeline.from_dict({"name": name, "dry_run": bool(dry_run), "steps": steps})


def validate_payload(steps: list[dict], dry_run: bool = True) -> list[str]:
    """只跑强校验，返回错误列表（不抛异常），给保存/validate 接口用。"""
    try:
        _build(steps, dry_run=dry_run)
        return []
    except Exception as exc:  # PipelineBuildError / 字段异常统一转成可读错误
        return [str(exc)]


def validate_draft(body: dict) -> dict:
    """不落库的即时校验（编辑器未保存时点「校验」走这里，四条路径同一份 build）。"""
    steps = body.get("steps") if isinstance(body.get("steps"), list) else []
    errors = validate_payload(steps, bool(body.get("dry_run", True)))
    return {"ok": not errors, "errors": errors}


def options() -> dict:
    """元数据驱动表单：动作白名单 + 每动作 params 字段 + 枚举 + 真源状态。"""
    p = _broker()
    path = active_path()
    return {
        **p.step_options(),
        "active_file": {"exists": path.is_file(), "path": str(path)},
        "true_source_note": "保存≠生效：草稿存库，点「应用」才写 config/pipeline_active.json",
        "live_gate": "dry_run=false 需 P0 spike 校准 recipe 且总闸未拉响，否则禁止应用",
    }


def _decorate(row: dict, full: bool = True) -> dict:
    out = dict(row)
    out["steps"] = _loads(row.get("steps_json"), [])
    if not full:
        for key in ("steps_json", "validate_err"):
            out.pop(key, None)
    return out


# ------------------------------------------------------------------ CRUD
async def list_definitions(page: int = 1, size: int = 20) -> dict:
    rows, total = await pipeline_defs_repo.list(page=page, size=size)
    return {"items": [_decorate(r, full=False) for r in rows], "total": total}


async def get_definition(definition_id: str) -> dict:
    row = await pipeline_defs_repo.get(definition_id)
    if not row:
        raise NotFoundError("流水线定义不存在")
    out = _decorate(row, full=True)
    out["history"] = [_decorate(h, full=False)
                      for h in await pipeline_defs_repo.find_history(definition_id)]
    return out


def _prepare(body: dict, *, username: str) -> dict:
    """结构化 steps → 校验 → 存储行；校验不过直接 422，不进库。"""
    name = str(body.get("name") or "").strip()
    if not name:
        raise BizError("流水线名称不能为空", code=422, status_code=422)
    steps = body.get("steps")
    if not isinstance(steps, list):
        raise BizError("steps 必须是数组", code=422, status_code=422)
    dry_run = bool(body.get("dry_run", True))
    errors = validate_payload(steps, dry_run)
    if errors:
        raise BizError("流水线校验不通过：" + "；".join(errors[:5]),
                       code=422, status_code=422)
    return {
        "name": name[:64],
        "remark": str(body.get("remark") or "")[:200],
        "steps_json": json.dumps(steps, ensure_ascii=False),
        "dry_run": dry_run,
        "validate_ok": True,
        "validate_err": "",
        "created_by": username,
        "updated_by": username,
        # 改了步骤就作废旧的试运行记录：必须重新试运行才能应用
        "last_dry_run_ok": False,
        "last_dry_run_at": None,
    }


async def create_definition(body: dict, username: str) -> dict:
    data = _prepare(body, username=username)
    row = await pipeline_defs_repo.create(data)
    return _decorate(row)


async def update_definition(definition_id: str, body: dict, username: str) -> dict:
    old = await pipeline_defs_repo.get(definition_id)
    if not old:
        raise NotFoundError("流水线定义不存在")
    if old.get("is_active"):
        raise BizError("正在生效的流水线不能修改：请先应用另一套或删除本条撤销生效",
                       code=409, status_code=409)
    data = _prepare(body, username=username)
    # 保存前先复制旧版本为历史行，实现一键回滚（不另建审计表）
    history = {k: old[k] for k in old if k not in ("id", "created_at", "updated_at")}
    history.update({"name": old["name"], "version_of": definition_id,
                    "is_active": False, "created_by": old.get("created_by", ""),
                    "updated_by": username})
    await pipeline_defs_repo.create(history)
    saved = await pipeline_defs_repo.update(definition_id, data)
    return _decorate(saved)


async def delete_definition(definition_id: str) -> dict:
    row = await pipeline_defs_repo.get(definition_id)
    if not row:
        raise NotFoundError("流水线定义不存在")
    if row.get("is_active"):
        raise BizError("正在生效的流水线不能删除：请先应用另一套，或调接口撤销生效",
                       code=409, status_code=409)
    await pipeline_defs_repo.delete(definition_id)
    return {"deleted": definition_id}


# ------------------------------------------------------------------ 校验/试运行
async def validate_definition(definition_id: str) -> dict:
    row = await pipeline_defs_repo.get(definition_id)
    if not row:
        raise NotFoundError("流水线定义不存在")
    steps = _loads(row.get("steps_json"), [])
    errors = validate_payload(steps, row.get("dry_run", True))
    await pipeline_defs_repo.update(definition_id, {
        "validate_ok": not errors, "validate_err": "；".join(errors[:6])[:512]})
    return {"ok": not errors, "errors": errors}


def _load_rules() -> dict:
    """只读影子账真源做演练校验（preflight 要求规则非空且 ACTIVE），绝不回写。"""
    path = REPO_ROOT / "config" / "paper_book_rules.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


async def dry_run_definition(definition_id: str) -> dict:
    """用草稿跑一遍（真源无关）；永远 dry_run=True，不接受 body 覆盖。"""
    row = await pipeline_defs_repo.get(definition_id)
    if not row:
        raise NotFoundError("流水线定义不存在")
    steps = _loads(row.get("steps_json"), [])
    p = _broker()
    errors = validate_payload(steps, dry_run=True)
    if errors:
        raise BizError("流水线校验不通过：" + "；".join(errors[:5]),
                       code=422, status_code=422)
    from stock_selector.broker import EASTMONEY_RECIPE, TradingActions, UIDriver, WatchDecision

    actions = TradingActions(UIDriver(), EASTMONEY_RECIPE, dry_run=True)
    pipeline = _build(steps, dry_run=True, name=row["name"])
    # 依赖与校验分离：_build 只校验声明；运行时依赖在这里注入（同内置默认流水线）
    pipeline.actions = actions
    pipeline.rules = _load_rules()
    pipeline.kill_file = None       # 演练不查总闸：dry-run 不碰设备，闸门在 apply 检查
    pipeline.session = {"continuous": True}
    run = pipeline.run(watch_decisions=[WatchDecision("closed")])
    await pipeline_defs_repo.update(definition_id, {
        "validate_ok": True, "validate_err": "",
        "last_dry_run_ok": not run.halted,
        "last_dry_run_at": _now(),
    })
    payload = run.to_dict()
    payload["hint"] = ("试运行通过；点「应用」才会写生效真源。"
                       if not run.halted else "试运行停机：请修好步骤再试")
    return payload


# ------------------------------------------------------------------ 应用
def _gate_live(steps: list[dict]) -> None:
    """真机闸门：dry_run=False 必须 recipe 校准 + 总闸未拉响（P0 未过一律拒）。"""
    from stock_selector.broker import DEFAULT_KILL_FILE, EASTMONEY_RECIPE

    if Path(DEFAULT_KILL_FILE).exists():
        raise BizError("总闸已拉响（data/exec/KILL 存在），禁止应用真机配置",
                       code=422, status_code=422)
    if not EASTMONEY_RECIPE.is_calibrated():
        raise BizError("recipe 未经 P0 spike 校准，禁止应用真机配置（草稿可存不可应用）",
                       code=422, status_code=422)


def _backup_active(path: Path) -> bool:
    if not path.is_file():
        return False
    backup_dir = path.parent / "backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    (backup_dir / f"pipeline_active_{stamp}.json").write_bytes(path.read_bytes())
    return True


def _write_active(payload: dict) -> Path:
    """tmp + os.replace 原子写：半截 JSON 会让执行器退回默认，必须原子替换。"""
    path = active_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return path


def _notify_applied(row: dict, user: str, dry_run: bool) -> None:
    """配置变更推钉钉：复用 paper_notify 同款口径（alert_pusher），失败绝不阻塞 apply。"""
    try:
        from scripts import alert_pusher as ap

        channel, key = "dingtalk", "ding_ops"
        try:
            rules = _load_rules()
            cfg = (rules.get("notification") or {})
            channel, key = cfg.get("channel", channel), cfg.get("channel_key", key)
        except Exception:
            pass
        _name, url, secret = ap.resolve_webhook(channel, key)
        title = "流水线配置已应用"
        text = (f"定义：{row['name']}\n操作人：{user}\n"
                f"模式：{'演练(dry-run)' if dry_run else '真机(LIVE)'}\n"
                f"版本：{row['id'][:8]} / {row.get('validate_err') or 'ok'}\n"
                f"真源：{active_path()}")
        ap.send(channel, url, secret, title, text)
    except Exception as exc:  # noqa: BLE001 通知是锦上添花，失败只留日志
        logger.warning("流水线应用通知失败（不影响生效）：%s", exc)


async def apply_definition(definition_id: str, *, confirm: bool,
                           password_current: str, user: dict) -> dict:
    """应用八步（设计 §6）：确认→强校验→闸门→试运行门槛→排他→备份→原子写→通知。

    任何一步失败即中止、不写真源。body 的 password_current 用当前用户哈希校验，
    叠加 router 级 428 改密网关，落实「超管 + 改密二次确认」。
    """
    if not confirm:
        raise BizError("应用流水线需显式 confirm=true", code=422, status_code=422)
    # CurrentUser.raw 已被 _clean_user_payload 洗掉密码哈希，必须按 user id 现查库。
    # 叠加 router 级 428 改密网关：这里再验一次当前密码，落实「二次确认」。
    from repositories import users

    account = await users.get(user.get("id", "")) if user.get("id") else None
    hashed = (account or user).get("password_hash") or ""
    if not password_current or not hashed or not security.verify_password(password_current, hashed):
        raise BizError("当前密码校验失败，拒绝应用", code=403, status_code=403)

    row = await pipeline_defs_repo.get(definition_id)
    if not row:
        raise NotFoundError("流水线定义不存在")

    # 2. 强校验（第三条路径：apply 重新 build，不信任保存时的结果）
    steps = _loads(row.get("steps_json"), [])
    errors = validate_payload(steps, row.get("dry_run", True))
    if errors:
        raise BizError("流水线校验不通过：" + "；".join(errors[:5]),
                       code=422, status_code=422)
    _build(steps, dry_run=row.get("dry_run", True), name=row["name"])

    # 3. 闸门：真机配置必须 recipe 校准 + 无 KILL
    if not row.get("dry_run", True):
        _gate_live(steps)

    # 4. 试运行门槛：必须先成功试运行过
    if not row.get("last_dry_run_ok"):
        raise BizError("请先试运行成功再应用（保存≠生效）", code=422, status_code=422)

    # 5. 排他切换
    await pipeline_defs_repo.deactivate_all(except_id=definition_id)
    applied_at = _now()
    saved = await pipeline_defs_repo.update(definition_id, {
        "is_active": True, "applied_at": applied_at,
        "applied_by": user.get("username", ""), "validate_ok": True, "validate_err": "",
    })

    # 6. 备份旧真源
    backed_up = _backup_active(active_path())

    # 7. 原子写真源（字段与 data/rules/active.json 同构）
    # version = 历史版本行数 + 1：每次 update 留一行历史，应用次数即可追溯，无需额外列
    version = len(await pipeline_defs_repo.find_history(definition_id)) + 1
    payload = {
        "definition_id": definition_id,
        "name": row["name"],
        "version": version,
        "source": "admin",
        "applied_at": applied_at.strftime("%Y-%m-%d %H:%M:%S"),
        "applied_by": user.get("username", ""),
        "dry_run": bool(row.get("dry_run", True)),
        "steps": steps,
    }
    _write_active(payload)

    # 8. 通知（失败不影响已生效的真源）
    _notify_applied(row, user.get("username", ""), bool(row.get("dry_run", True)))
    logger.info("流水线 %s（%s）已应用，真源=%s", row["name"], definition_id, active_path())
    return {"applied": definition_id, "name": row["name"],
            "dry_run": bool(row.get("dry_run", True)), "backed_up": backed_up,
            "active_path": str(active_path()), "applied_at": payload["applied_at"]}


# ------------------------------------------------------------------ 生效快照
def active_snapshot() -> dict | None:
    """当前真源快照（只读），没有就是 None——执行器据此回退内置默认。"""
    path = active_path()
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    # 加载即校验（第五条路径）：坏配置不能冒充生效
    try:
        _build(payload.get("steps") or [], bool(payload.get("dry_run", True)),
               name=payload.get("name") or "active")
    except Exception as exc:  # noqa: BLE001
        logger.warning("生效真源校验失败：%s", exc)
        return None
    return payload
