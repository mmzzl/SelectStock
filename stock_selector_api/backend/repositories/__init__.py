"""Repository 出口：业务层只从这里 import，感知不到底层 DB。

用法：
    from repositories import users, rbac
    user = await users.get_by_username("admin")
"""

from repositories.user import UserRepo
from repositories.role import RoleRepo
from repositories.permission import PermissionRepo
from repositories.menu import MenuRepo
from repositories.device import DeviceRepo
from repositories.session import SessionRepo
from repositories.captcha import CaptchaRepo
from repositories.login_lock import LoginLockRepo
from repositories.password_history import PasswordHistoryRepo
from repositories.rbac import RbacRepo
from repositories.portfolio import PortfolioDiagResultRepo, PortfolioDiagRunRepo
from repositories.holdings import HoldingRepo, holdings_repo
from repositories.trades import TradeRepo, trades_repo
from repositories.inbox import InboxRepo, inbox_repo
from repositories.selection import SelectJobRepo, SelectResultRepo
from repositories.backtest import BacktestJobRepo
from repositories.ruleset import RuleSetRepo
from repositories.pipeline import PipelineDefinitionRepo
from repositories.upgrade import UpgradeRepo

# 单例（各自持有无状态方法，可安全复用）
users = UserRepo()
roles = RoleRepo()
permissions = PermissionRepo()
menus = MenuRepo()
devices = DeviceRepo()
sessions = SessionRepo()
captchas = CaptchaRepo()
login_locks = LoginLockRepo()
password_history = PasswordHistoryRepo()
rbac = RbacRepo()
portfolio_runs = PortfolioDiagRunRepo()
portfolio_results = PortfolioDiagResultRepo()
holdings_repo = HoldingRepo()
trades_repo = TradeRepo()
select_jobs_repo = SelectJobRepo()
select_results_repo = SelectResultRepo()
backtest_jobs_repo = BacktestJobRepo()
rule_sets_repo = RuleSetRepo()
pipeline_defs_repo = PipelineDefinitionRepo()
upgrade_repo = UpgradeRepo()

__all__ = [
    "UserRepo", "RoleRepo", "PermissionRepo", "MenuRepo", "DeviceRepo", "SessionRepo",
    "CaptchaRepo", "LoginLockRepo", "PasswordHistoryRepo", "RbacRepo",
    "PortfolioDiagRunRepo", "PortfolioDiagResultRepo", "HoldingRepo", "TradeRepo",
    "InboxRepo", "SelectJobRepo", "SelectResultRepo", "BacktestJobRepo", "RuleSetRepo",
    "PipelineDefinitionRepo", "UpgradeRepo",
    "users", "roles", "permissions", "menus", "devices", "sessions", "captchas",
    "login_locks", "password_history", "rbac", "portfolio_runs", "portfolio_results",
    "holdings_repo", "trades_repo", "inbox_repo", "select_jobs_repo", "select_results_repo",
    "backtest_jobs_repo", "rule_sets_repo", "pipeline_defs_repo", "upgrade_repo",
]
