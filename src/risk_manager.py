"""
风控模块 — 仓位计算、风险控制
- 基于账户风险比例反推仓位大小
- 杠杆计算
- 最大回撤监控
"""
import math
from dataclasses import dataclass
from loguru import logger

from .config import app_config, cfg_helper
from .strategy_entry import TradeSignal, SignalType


@dataclass
class PositionSize:
    """仓位计算结果"""
    quantity: float          # 合约数量（张）
    notional_value: float    # 名义价值 (USDT)
    leverage: int            # 杠杆倍数
    max_loss: float          # 最大亏损 (USDT)
    risk_pct: float          # 风险比例


class RiskManager:
    """
    风险管理器
    核心原则：单次亏损 = 账户总资金 × 固定风险比例
    杠杆和仓位由此反推
    """

    def __init__(self):
        self.account_capital = app_config.account_capital
        self.single_trade_risk = cfg_helper.single_trade_risk
        self.min_risk_reward = app_config.strategy.risk.min_risk_reward_ratio

        # 风控状态
        self.daily_loss: float = 0.0
        self.daily_trades: int = 0
        self.max_daily_loss_pct: float = 5.0       # 日内最大亏损 5% 暂停
        self.max_daily_trades: int = 10             # 日内最多 10 笔
        self.max_leverage: int = 10                 # 最大杠杆

    def calculate_position_size(
        self, signal: TradeSignal, current_price: float
    ) -> PositionSize:
        """
        根据信号计算应开仓数量
        逻辑: 仓位数量 = (账户资金 × 风险比例) / (入场价与止损价之差)
        """
        # 计算每单位风险
        if signal.signal_type == SignalType.OPEN_LONG:
            risk_per_unit = abs(signal.entry_price - signal.stop_loss)
        else:
            risk_per_unit = abs(signal.stop_loss - signal.entry_price)

        if risk_per_unit <= 0:
            logger.error("风险距离为0，无法计算仓位")
            return PositionSize(0, 0, 1, 0, 0)

        # 最大亏损金额
        max_loss_usdt = self.account_capital * self.single_trade_risk

        # 所需合约数量 = 最大亏损 / 每单位风险
        raw_quantity = max_loss_usdt / risk_per_unit

        # 名义价值
        notional = raw_quantity * current_price

        # 选择合适的杠杆（保守起见，杠杆不超过名义价值的适当倍数）
        if notional > self.account_capital * self.max_leverage:
            # 降杠杆
            raw_quantity = (self.account_capital * self.max_leverage) / current_price
            notional = raw_quantity * current_price
            leverage = self.max_leverage
        else:
            leverage = max(1, min(
                self.max_leverage,
                int(notional / self.account_capital) + 1
            ))

        # 精度处理（BTC合约通常最小0.001张）
        quantity = math.floor(raw_quantity * 1000) / 1000

        if quantity <= 0:
            logger.warning("计算仓位为0，资金不足")
            return PositionSize(0, 0, 1, 0, 0)

        return PositionSize(
            quantity=quantity,
            notional_value=quantity * current_price,
            leverage=leverage,
            max_loss=max_loss_usdt,
            risk_pct=self.single_trade_risk * 100,
        )

    def can_open_position(self) -> tuple[bool, str]:
        """检查是否可以开新仓"""
        # 日亏损限制
        daily_loss_pct = (self.daily_loss / self.account_capital) * 100
        if daily_loss_pct >= self.max_daily_loss_pct:
            return False, (
                f"日内亏损 {daily_loss_pct:.2f}% 超过上限 "
                f"{self.max_daily_loss_pct}%，暂停交易"
            )

        # 日交易次数限制
        if self.daily_trades >= self.max_daily_trades:
            return False, f"日内交易 {self.daily_trades} 次达上限，暂停交易"

        return True, "允许开仓"

    def record_trade(self, pnl: float):
        """记录交易结果"""
        self.daily_loss -= min(pnl, 0)  # 仅累加亏损
        self.daily_trades += 1

    def reset_daily(self):
        """每日重置"""
        self.daily_loss = 0.0
        self.daily_trades = 0
        logger.info("风控日统计数据已重置")

    def update_capital(self, new_capital: float):
        """更新账户资金（例如从交易所查询后）"""
        self.account_capital = new_capital


# 全局实例
risk_manager = RiskManager()
