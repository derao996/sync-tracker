"""
交易执行模块
- 信号→订单执行
- 止损止盈挂单管理
- 持仓监控与平仓
"""
import asyncio
import time
from typing import Optional
from loguru import logger

from .exchange import exchange, BinanceFuturesClient
from .config import app_config
from .strategy_entry import TradeSignal, SignalType
from .strategy_position import (
    PositionManager, PositionState, PositionStatus, CloseReason
)
from .risk_manager import RiskManager, PositionSize


class TradeExecutor:
    """
    交易执行器
    负责将策略信号转化为实际订单，管理持仓全生命周期
    """

    def __init__(
        self,
        position_mgr: PositionManager,
        risk_mgr: RiskManager,
    ):
        self.pm = position_mgr
        self.rm = risk_mgr
        self.exchange: BinanceFuturesClient = exchange
        self.symbol = app_config.symbol

        # 执行状态
        self._stop_order_id: Optional[int] = None
        self._tp_order_id: Optional[int] = None
        self._last_trade_pnl: float = 0.0

    # ============================================================
    # 开仓执行
    # ============================================================

    async def execute_entry(self, signal: TradeSignal) -> bool:
        """
        执行入场信号
        1. 风控检查
        2. 计算仓位
        3. 设置杠杆
        4. 市价下单
        5. 初始化持仓管理
        6. 挂止损止盈单
        """
        # ---- 前置检查 ----
        can_open, reason = self.rm.can_open_position()
        if not can_open:
            logger.warning(f"风控拒绝开仓: {reason}")
            return False

        if self.pm.has_position:
            logger.warning("已有持仓，不重复开仓")
            return False

        # ---- 计算仓位 ----
        pos_size = self.rm.calculate_position_size(signal, signal.entry_price)
        if pos_size.quantity <= 0:
            logger.error("仓位计算为0，放弃开仓")
            return False

        # ---- 设置杠杆 ----
        await self.exchange.set_leverage(pos_size.leverage, self.symbol)
        await self.exchange.set_margin_type("ISOLATED", self.symbol)

        # ---- 执行开仓 ----
        side = "BUY" if signal.signal_type == SignalType.OPEN_LONG else "SELL"
        order = await self.exchange.place_market_order(
            side=side,
            quantity=pos_size.quantity,
            symbol=self.symbol,
        )

        if not order or order.status not in ("NEW", "FILLED", "PARTIALLY_FILLED"):
            logger.error(f"开仓失败: {order}")
            return False

        # 获取实际成交价
        actual_entry = order.avg_price if order.avg_price > 0 else signal.entry_price

        # ---- 初始化持仓管理 ----
        if signal.signal_type == SignalType.OPEN_LONG:
            self.pm.open_long(actual_entry, signal.signal_kline.low)
        else:
            self.pm.open_short(actual_entry, signal.signal_kline.high)

        # ---- 挂止损止盈单 ----
        await self._place_stop_orders(signal, pos_size)

        logger.info(
            f"✅ 开仓成功 | {signal.signal_type.value} "
            f"数量:{pos_size.quantity} 价格:{actual_entry:.2f} "
            f"杠杆:{pos_size.leverage}x 最大亏损:{pos_size.max_loss:.2f}USDT"
        )

        return True

    async def _place_stop_orders(self, signal: TradeSignal, pos_size: PositionSize):
        """挂止损和止盈单"""
        # 先撤销旧挂单
        await self.exchange.cancel_all_orders(self.symbol)

        if signal.signal_type == SignalType.OPEN_LONG:
            # 做多：止损卖单（价格下方），止盈卖单（价格上方）
            stop_side = "SELL"
            tp_side = "SELL"
        else:
            # 做空：止损买单（价格上方），止盈买单（价格下方）
            stop_side = "BUY"
            tp_side = "BUY"

        # 止损单
        stop_price = round(signal.stop_loss, 2)
        tp_price = round(signal.take_profit, 2)

        qty = pos_size.quantity

        stop_order = await self.exchange.place_stop_loss(
            side=stop_side,
            quantity=qty,
            stop_price=stop_price,
            symbol=self.symbol,
        )
        if stop_order:
            self._stop_order_id = stop_order.order_id
            logger.info(f"止损单已挂: {stop_side} @ {stop_price}")

        tp_order = await self.exchange.place_take_profit(
            side=tp_side,
            quantity=qty,
            tp_price=tp_price,
            symbol=self.symbol,
        )
        if tp_order:
            self._tp_order_id = tp_order.order_id
            logger.info(f"止盈单已挂: {tp_side} @ {tp_price}")

    # ============================================================
    # 持仓监控与平仓
    # ============================================================

    async def monitor_position(self, current_price: float) -> Optional[CloseReason]:
        """
        监控持仓状态，必要时平仓
        返回: CloseReason 或 None（持仓正常）
        """
        if not self.pm.has_position:
            return None

        state = self.pm.update(current_price)

        if state.status == PositionStatus.CLOSED:
            await self._execute_close(state)
            return state.close_reason

        # 动态更新止损位（追踪止损上移时更新挂单）
        if state.is_activated:
            await self._update_trail_stop_order(state)

        return None

    async def _execute_close(self, state: PositionState):
        """执行平仓"""
        logger.info(
            f"📤 平仓触发: {state.close_reason.value} | "
            f"浮盈:{state.float_pnl_pct:.2f}% | 价格:{state.current_price:.2f}"
        )

        # 市价全平
        if self.pm.is_long:
            side = "SELL"
        else:
            side = "BUY"

        # 取消所有挂单
        await self.exchange.cancel_all_orders(self.symbol)

        # 获取持仓数量
        positions = await self.exchange.get_positions(self.symbol)
        qty = 0.0
        for p in positions:
            qty += p.quantity

        if qty > 0:
            order = await self.exchange.place_market_order(
                side=side,
                quantity=qty,
                reduce_only=True,
                symbol=self.symbol,
            )
            if order:
                pnl = (state.current_price - state.entry_price) * qty
                if not self.pm.is_long:
                    pnl = -pnl
                self._last_trade_pnl = pnl
                self.rm.record_trade(pnl)
                logger.info(
                    f"✅ 平仓完成: {side} {qty}张 @ {state.current_price:.2f} "
                    f"盈亏:{pnl:.2f}USDT"
                )

        self.pm.close()

    async def _update_trail_stop_order(self, state: PositionState):
        """更新追踪止损挂单价"""
        current_stop = self.pm.stop_loss_price

        # 如果止损位变化 > 0.1%，重新挂单
        open_orders = await self.exchange.get_open_orders(self.symbol)
        for o in open_orders:
            if o.get("type") == "STOP_MARKET":
                existing_price = float(o.get("stopPrice", 0))
                if abs(existing_price - current_stop) / current_stop > 0.001:
                    # 取消旧止损单并重建
                    await self.exchange.cancel_all_orders(self.symbol)
                    side = "SELL" if self.pm.is_long else "BUY"
                    await self.exchange.place_stop_loss(
                        side=side,
                        quantity=float(o.get("origQty", 0)),
                        stop_price=round(current_stop, 2),
                        symbol=self.symbol,
                    )
                    logger.debug(f"追踪止损更新至: {current_stop:.2f}")
                break

    # ============================================================
    # 紧急平仓
    # ============================================================

    async def emergency_close(self, reason: str = "紧急平仓"):
        """紧急全部平仓（系统异常时调用）"""
        logger.critical(f"🚨 紧急平仓: {reason}")
        await self.exchange.cancel_all_orders(self.symbol)

        positions = await self.exchange.get_positions(self.symbol)
        for p in positions:
            if p.quantity > 0:
                side = "SELL" if p.position_side == "LONG" else "BUY"
                await self.exchange.place_market_order(
                    side=side,
                    quantity=p.quantity,
                    reduce_only=True,
                    symbol=self.symbol,
                )
                logger.warning(f"紧急平仓: {side} {p.quantity}张")

        self.pm.close()

    @property
    def last_trade_pnl(self) -> float:
        return self._last_trade_pnl


def create_executor(position_mgr: PositionManager, risk_mgr: RiskManager) -> TradeExecutor:
    """工厂函数：创建交易执行器"""
    return TradeExecutor(position_mgr, risk_mgr)
