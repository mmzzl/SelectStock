"""repositories/pipeline.py — 流水线定义仓储：列表/详情/当前生效行/应用切换/历史版本。

「当前生效」只有一行 is_active=True（与 rule_sets 同构）。本仓储只管行；
真源文件的写入由 services/pipeline_service 负责。
"""
from db.sql.pipeline import PipelineDefinition
from repositories._choose import pick
from schemas.pipeline import PipelineDefinitionCreate

RepoBase = pick()


class PipelineDefinitionRepo(RepoBase):
    model = PipelineDefinition
    table = "pipeline_definitions"
    schema = PipelineDefinitionCreate

    async def find_active(self) -> dict | None:
        return await self._find_one({"is_active": True})

    async def deactivate_all(self, except_id: str = "") -> int:
        """把除 except_id 外的所有行置为未生效；逐行 update 保持跨 DB 语义一致。"""
        rows = await self._find_all({"is_active": True})
        changed = 0
        for row in rows:
            if row["id"] == except_id:
                continue
            await self.update(row["id"], {"is_active": False})
            changed += 1
        return changed

    async def find_history(self, definition_id: str) -> list[dict]:
        """某条定义的历史版本行（version_of 指向它），按创建时间倒序。"""
        rows = await self._find_all({"version_of": definition_id})
        return sorted(rows, key=lambda r: str(r.get("created_at") or ""), reverse=True)
