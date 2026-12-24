"""每 App 一份控件 recipe（设计文档 §9 / §5.1 的 recipes/<broker>.py）。

recipe 只回答「这个动作要点哪个控件」，不含任何交易规则、价格/股数计算。
所有 recipe 都带 ``calibration`` 状态：P0 spike 未实测前控件槽位不可用，
交易动作层据此拒绝真实设备操作，防止「以为点中了其实没点中」的静默失败。
"""
from .base import BrokerRecipe, RECIPE_UNVERIFIED
from .eastmoney import EASTMONEY_RECIPE

__all__ = ["BrokerRecipe", "RECIPE_UNVERIFIED", "EASTMONEY_RECIPE"]
