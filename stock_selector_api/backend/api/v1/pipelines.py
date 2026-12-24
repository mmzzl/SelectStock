# api/v1/pipelines.py
"""自动化交易流水线接口：草稿 CRUD + 强校验 + 试运行 + 应用（写真源）。

权限（C3）：全部 superadmin 专属 + router 级密码到期网关（428）。
应用时再验一次当前密码（body.password_current），落实「改密二次确认」。
前端 hasPerm 只控按钮显隐；所有权限与校验在服务端重复一遍。
"""
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from core.dependencies import CurrentUserDep, require_roles
from core.response import ok, paged
from services import pipeline_service

router = APIRouter(prefix="/pipelines", tags=["自动化交易流水线"])

# 超管专属（角色硬卡：非超管即便持有权限码也进不来）+ 权限码（审计/菜单显隐）
_ADMIN = [Depends(require_roles("superadmin"))]


class PipelineIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    remark: str = Field(default="", max_length=200)
    steps: list[dict] = Field(default_factory=list)
    dry_run: bool = True


class ApplyIn(BaseModel):
    confirm: bool = False
    password_current: str = Field(default="", max_length=256)


@router.get("/options", dependencies=_ADMIN, summary="表单元数据（动作白名单/params 字段/枚举）")
async def options(user: CurrentUserDep):
    return ok(pipeline_service.options())


@router.get("/active", dependencies=_ADMIN, summary="当前生效真源快照（只读）")
async def active(user: CurrentUserDep):
    return ok(pipeline_service.active_snapshot())


@router.get("", dependencies=_ADMIN, summary="流水线定义列表")
async def list_pipelines(user: CurrentUserDep, page: int = Query(1, ge=1),
                         size: int = Query(20, ge=1, le=100)):
    data = await pipeline_service.list_definitions(page, size)
    return ok(paged(data["items"], data["total"], page, size))


@router.get("/{definition_id}", dependencies=_ADMIN, summary="流水线详情（含历史版本）")
async def detail(user: CurrentUserDep, definition_id: str):
    return ok(await pipeline_service.get_definition(definition_id))


@router.post("", dependencies=_ADMIN, summary="新建草稿（保存即强校验，不生效）")
async def create(user: CurrentUserDep, body: PipelineIn):
    return ok(await pipeline_service.create_definition(body.model_dump(), user.username),
              message="草稿已保存；保存≠生效，点「应用」才写真源")


@router.put("/{definition_id}", dependencies=_ADMIN, summary="修改草稿（自动留历史版本行）")
async def update(user: CurrentUserDep, definition_id: str, body: PipelineIn):
    return ok(await pipeline_service.update_definition(definition_id, body.model_dump(), user.username),
              message="草稿已保存（旧版本已留档）")


@router.delete("/{definition_id}", dependencies=_ADMIN, summary="删除草稿（生效中的先撤销）")
async def delete(user: CurrentUserDep, definition_id: str):
    return ok(await pipeline_service.delete_definition(definition_id), message="已删除")


@router.post("/validate-draft", dependencies=_ADMIN, summary="不落库的即时校验（编辑器用）")
async def validate_draft(user: CurrentUserDep, body: PipelineIn):
    return ok(pipeline_service.validate_draft(body.model_dump()))


@router.post("/{definition_id}/validate", dependencies=_ADMIN, summary="只跑强校验")
async def validate(user: CurrentUserDep, definition_id: str):
    return ok(await pipeline_service.validate_definition(definition_id))


@router.post("/{definition_id}/dry-run", dependencies=_ADMIN,
             summary="用草稿试运行（永远 dry_run=True，返回事件流预览）")
async def dry_run(user: CurrentUserDep, definition_id: str):
    return ok(await pipeline_service.dry_run_definition(definition_id))


@router.post("/{definition_id}/apply", dependencies=_ADMIN,
             summary="应用（强校验→闸门→试运行门槛→原子写真源）")
async def apply(user: CurrentUserDep, definition_id: str, body: ApplyIn):
    data = await pipeline_service.apply_definition(
        definition_id, confirm=body.confirm, password_current=body.password_current,
        user=user.raw or {"username": user.username},
    )
    return ok(data, message="已应用；执行器下一轮读取真源即生效（无需重启）")
