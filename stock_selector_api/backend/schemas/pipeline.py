"""schemas/pipeline.py — 流水线定义写白名单（repository 的 mass-assignment 防线）。

真源校验在 services/pipeline_service.py 里走 stock_selector.broker.pipeline 的统一
build；本 schema 只挡「页面塞 DB 列以外的字段」，不重复业务规则。
"""
from datetime import datetime

from pydantic import BaseModel, Field


class PipelineDefinitionCreate(BaseModel):
    """一行流水线定义。`steps_json` 由服务层从结构化 steps 序列化后写入。"""

    name: str = Field(min_length=1, max_length=64)
    remark: str = Field(default="", max_length=200)
    steps_json: str = Field(default="[]", max_length=200000)
    dry_run: bool = True
    is_active: bool = False
    validate_ok: bool = False
    validate_err: str = Field(default="", max_length=512)
    version_of: str = Field(default="", max_length=36)
    created_by: str = Field(default="", max_length=64)
    updated_by: str = Field(default="", max_length=64)
    applied_at: datetime | None = None
    applied_by: str = Field(default="", max_length=64)
    last_dry_run_ok: bool = False
    last_dry_run_at: datetime | None = None
