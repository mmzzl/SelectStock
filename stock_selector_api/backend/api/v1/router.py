"""v1 路由汇总：新增业务模块后，在这里挂上对应 router。"""

from fastapi import APIRouter, Depends

from api.v1 import (
    auth,
    sys_users,
    sys_roles,
    sys_menus,
    sys_permissions,
    notify,
    devices,
    holdings,
    diag,
    trades,
    messages,
    selection,
    sector,
    fund,
    news,
    backtest,
    ruleset,
    pipelines,
    profit_scan,
    paper,
    system,
    upgrade,
)
from core.dependencies import ensure_password_current

api_router = APIRouter()

# —— 系统基础（认证路由豁免密码到期网关：登录/改密/登出/me/menus 常开）——
api_router.include_router(auth.router)

# —— 业务路由：统一挂密码到期网关（密码过期 → 428，改密后恢复）——
_password_gate = [Depends(ensure_password_current)]
api_router.include_router(sys_users.router, dependencies=_password_gate)
api_router.include_router(sys_roles.router, dependencies=_password_gate)
api_router.include_router(sys_menus.router, dependencies=_password_gate)
api_router.include_router(sys_permissions.router, dependencies=_password_gate)
api_router.include_router(notify.router, dependencies=_password_gate)

# —— 示例业务模块 ——
api_router.include_router(devices.router, dependencies=_password_gate)

# —— 持仓模块 ——
api_router.include_router(holdings.router, dependencies=_password_gate)

# —— 持仓诊断模块 ——
api_router.include_router(diag.router, dependencies=_password_gate)

# —— 交易记录 / 交割单导入模块 ——
api_router.include_router(trades.router, dependencies=_password_gate)

# —— 站内信模块 ——
api_router.include_router(messages.router, dependencies=_password_gate)

# —— 选股模块 ——
api_router.include_router(selection.router, dependencies=_password_gate)

# —— 板块热力图模块（预计算结果薄代理）——
api_router.include_router(sector.router, dependencies=_password_gate)

# —— 主力资金榜（3/7/30 交易日滚动榜，预计算薄代理）——
api_router.include_router(fund.router, dependencies=_password_gate)

# —— 消息面模块（新闻利空/风险薄代理 + 持仓相关标记）——
api_router.include_router(news.router, dependencies=_password_gate)

# —— 回测模块（Celery 投递）与系统监控 ——
api_router.include_router(backtest.router, dependencies=_password_gate)

# —— 规则集模块（自定义卖出/加仓判据 → 应用后判定与可信度都走它）——
api_router.include_router(ruleset.router, dependencies=_password_gate)
# —— 自动化交易流水线（超管专属，路由内再挂 require_roles；应用需当前密码二次确认）——
api_router.include_router(pipelines.router, dependencies=_password_gate)
api_router.include_router(system.router, dependencies=_password_gate)

# —— 逐笔盈亏扫描（预计算结果只读，判定口径见 scripts/profit_scan.py）——
api_router.include_router(profit_scan.router, dependencies=_password_gate)

# —— 影子账号（纸面交易账本，只读，数据由定时脚本落盘）——
api_router.include_router(paper.router, dependencies=_password_gate)

# —— 版本升级模块（超管） ——
api_router.include_router(upgrade.router, dependencies=_password_gate)

# 新增模块后追加：api_router.include_router(your_module_router)
