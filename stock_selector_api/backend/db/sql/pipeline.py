# db/sql/pipeline.py
"""自动化交易流水线定义表（后台编辑态 / 历史版本，非运行时真源）。

真源是 config/pipeline_active.json（由 services/pipeline_service 应用时原子写），
本表只存草稿、版本历史、校验状态与审计字段——和 rule_sets 同构。
"""
from sqlalchemy import Boolean, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from db.sql.base import Base, IdMixin, TimestampMixin


class PipelineDefinition(Base, IdMixin, TimestampMixin):
    """一套流水线的编辑态定义。

    - steps_json 存 step 声明数组的 JSON 串；校验在写盘与加载时都走
      stock_selector.broker.pipeline 的统一 build，后台不另写一套规则。
    - 每次 update 先复制旧行为历史行（version_of 指向被复制的原 id，is_active=False），
      实现「保存≠生效」与一键回滚，不另建审计表。
    """

    __tablename__ = "pipeline_definitions"

    name: Mapped[str] = mapped_column(String(64), nullable=False)
    remark: Mapped[str] = mapped_column(String(200), default="")
    steps_json: Mapped[str] = mapped_column(Text, default="[]")
    dry_run: Mapped[bool] = mapped_column(Boolean, default=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    validate_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    validate_err: Mapped[str] = mapped_column(String(512), default="")
    version_of: Mapped[str] = mapped_column(String(36), default="", index=True)  # 历史行指向原定义 id
    created_by: Mapped[str] = mapped_column(String(64), default="")
    updated_by: Mapped[str] = mapped_column(String(64), default="")
    applied_at: Mapped[DateTime | None] = mapped_column(DateTime, nullable=True)
    applied_by: Mapped[str] = mapped_column(String(64), default="")
    last_dry_run_ok: Mapped[bool] = mapped_column(Boolean, default=False)  # apply 门槛：必须试运行过
    last_dry_run_at: Mapped[DateTime | None] = mapped_column(DateTime, nullable=True)
