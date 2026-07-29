"""
两阶段 1:1 追踪 + 峰值回撤止盈持仓策略
适配场景：配合 4H 定趋势 + 5min 入场的纯趋势交易
核心铁则：止损仅能向盈利方向移动，绝不扩大亏损区间
"""
from enum import Enum
from dataclasses import dataclass, field
from loguru import logger

from .config import cfg_helper, app_config


# ============================================================
# 枚举与数据类
# ============================================================

class PositionStatus(str, Enum):
    OPEN = "OPEN"          # 持仓中
    CLOSED = "CLOSED"      # 已平仓


class CloseReason(str, Enum):
    INITIAL_STOP = "触及初始止损"
    TRAIL_STOP = "触及追踪止损"
    PEAK_DRAWDOWN = "峰值回撤止盈"
    MANUAL = "手动平仓"
    ERROR = "异常平仓"


@dataclass
class PositionState:
    """
    持仓状态追踪器
    每次价格更新后，外部读取此结构判断是否需要平仓
    """
    status: PositionStatus = PositionStatus.OPEN
    entry_price: float = 0.0
    current_price: float = 0.0
    peak_price: float = 0.0          # 多单持仓最高价 / 空单持仓最低价
    initial_stop: float = 0.0
    trail_stop: float = 0.0          # 当前追踪止损位
    is_activated: bool = False       # 追踪是否已激活
    float_pnl_pct: float = 0.0       # 浮动盈亏百分比
    close_reason: CloseReason = CloseReason.MANUAL
    signal_kline_low: float = 0.0    # 信号K线最低价(做多)/最高价(做空)
    bars_held: int = 0               # 持仓K线数


# ============================================================
# 多单持仓管理
# ============================================================

class LongPosition:
    """
    做多持仓管理器
    两阶段追踪: 初始止损 → 浮盈激活 → 追踪止损 + 峰值回撤止盈
    """

    def __init__(self, entry_price: float, signal_kline_low: float):
        cfg = app_config.strategy

        self.entry_price = entry_price
        self.stop_buffer = cfg_helper.stop_loss_buffer
        self.trail_activate = cfg_helper.trail_activate
        self.trail_ratio = cfg.position.trail_ratio
        self.drawdown_pct = cfg_helper.peak_drawdown

        # 初始止损 = 信号K线最低点 * (1 - buffer)
        self.initial_stop = signal_kline_low * (1 - self.stop_buffer)
        self.trail_stop = self.initial_stop

        # 状态变量
        self.peak_price = entry_price
        self.is_activated = False
        self.status = PositionStatus.OPEN
        self.close_reason: CloseReason = CloseReason.MANUAL

    def update(self, current_price: float) -> PositionState:
        """
        根据最新价格更新持仓状态
        返回: PositionState 供外部检查是否需平仓
        """
        state = PositionState(
            entry_price=self.entry_price,
            current_price=current_price,
            peak_price=self.peak_price,
            initial_stop=self.initial_stop,
            trail_stop=self.trail_stop,
            is_activated=self.is_activated,
        )

        if self.status == PositionStatus.CLOSED:
            state.status = PositionStatus.CLOSED
            state.close_reason = self.close_reason
            state.float_pnl_pct = (
                (current_price - self.entry_price) / self.entry_price * 100
            )
            return state

        # ---- 更新持仓峰值 ----
        if current_price > self.peak_price:
            old_peak = self.peak_price
            self.peak_price = current_price

            # 激活后：止损同步上移（1:1 跟随）
            if self.is_activated:
                new_gain = self.peak_price - old_peak
                self.trail_stop += new_gain * self.trail_ratio
                logger.debug(
                    f"追踪止损上移: {self.trail_stop - new_gain * self.trail_ratio:.2f} "
                    f"→ {self.trail_stop:.2f} (峰值↑{new_gain:.2f})"
                )

        # ---- 激活判断 ----
        if not self.is_activated:
            profit_pct = (current_price - self.entry_price) / self.entry_price
            if profit_pct >= self.trail_activate:
                total_gain = current_price - self.entry_price
                self.trail_stop = self.initial_stop + total_gain * self.trail_ratio
                # 🔒 强制保本约束：追踪止损不低于入场价
                if self.trail_stop < self.entry_price:
                    self.trail_stop = self.entry_price
                self.is_activated = True
                logger.info(
                    f"🔓 追踪激活 | 浮盈{profit_pct*100:.2f}% | "
                    f"止损移动至 {self.trail_stop:.2f}"
                )

        # ---- 计算回撤止盈价 ----
        drawdown_exit = self.peak_price * (1 - self.drawdown_pct)

        # ---- 平仓判断 ----
        # 条件1: 未激活 → 触及初始止损
        if not self.is_activated and current_price <= self.initial_stop:
            self.status = PositionStatus.CLOSED
            self.close_reason = CloseReason.INITIAL_STOP
            logger.warning(
                f"🔴 平多(初始止损): 价格{current_price:.2f} ≤ "
                f"止损{self.initial_stop:.2f}"
            )

        # 条件2: 激活后 → 触及追踪止损
        elif self.is_activated and current_price <= self.trail_stop:
            self.status = PositionStatus.CLOSED
            self.close_reason = CloseReason.TRAIL_STOP
            logger.info(
                f"🟡 平多(追踪止损): 价格{current_price:.2f} ≤ "
                f"追踪止损{self.trail_stop:.2f} | 峰值{self.peak_price:.2f}"
            )

        # 条件3: 激活后 → 峰值回撤止盈
        elif self.is_activated and current_price <= drawdown_exit:
            self.status = PositionStatus.CLOSED
            self.close_reason = CloseReason.PEAK_DRAWDOWN
            logger.info(
                f"🟢 平多(回撤止盈): 价格{current_price:.2f} ≤ "
                f"回撤价{drawdown_exit:.2f} | 峰值回撤{self.drawdown_pct*100:.2f}%"
            )

        state.status = self.status
        state.peak_price = self.peak_price
        state.trail_stop = self.trail_stop
        state.is_activated = self.is_activated
        state.float_pnl_pct = (
            (current_price - self.entry_price) / self.entry_price * 100
        )
        if self.status == PositionStatus.CLOSED:
            state.close_reason = self.close_reason

        return state


# ============================================================
# 空单持仓管理
# ============================================================

class ShortPosition:
    """
    做空持仓管理器（与多单完全对称，方向反向）
    两阶段追踪: 初始止损 → 浮盈激活 → 追踪止损 + 谷值反弹止盈
    """

    def __init__(self, entry_price: float, signal_kline_high: float):
        cfg = app_config.strategy

        self.entry_price = entry_price
        self.stop_buffer = cfg_helper.stop_loss_buffer
        self.trail_activate = cfg_helper.trail_activate
        self.trail_ratio = cfg.position.trail_ratio
        self.drawdown_pct = cfg_helper.peak_drawdown

        # 初始止损 = 信号K线最高点 * (1 + buffer)
        self.initial_stop = signal_kline_high * (1 + self.stop_buffer)
        self.trail_stop = self.initial_stop

        # 状态变量（空单追踪谷值而非峰值）
        self.trough_price = entry_price
        self.is_activated = False
        self.status = PositionStatus.OPEN
        self.close_reason: CloseReason = CloseReason.MANUAL

    def update(self, current_price: float) -> PositionState:
        """
        根据最新价格更新空单持仓状态
        """
        state = PositionState(
            entry_price=self.entry_price,
            current_price=current_price,
            peak_price=self.trough_price,   # 空单这里是谷值
            initial_stop=self.initial_stop,
            trail_stop=self.trail_stop,
            is_activated=self.is_activated,
        )

        if self.status == PositionStatus.CLOSED:
            state.status = PositionStatus.CLOSED
            state.close_reason = self.close_reason
            state.float_pnl_pct = (
                (self.entry_price - current_price) / self.entry_price * 100
            )
            return state

        # ---- 更新持仓谷值 ----
        if current_price < self.trough_price:
            old_trough = self.trough_price
            self.trough_price = current_price

            # 激活后：止损同步下移（1:1 跟随）
            if self.is_activated:
                new_drop = old_trough - self.trough_price
                self.trail_stop -= new_drop * self.trail_ratio
                logger.debug(
                    f"追踪止损下移: {self.trail_stop + new_drop * self.trail_ratio:.2f} "
                    f"→ {self.trail_stop:.2f} (谷值↓{new_drop:.2f})"
                )

        # ---- 激活判断 ----
        if not self.is_activated:
            profit_pct = (self.entry_price - current_price) / self.entry_price
            if profit_pct >= self.trail_activate:
                total_drop = self.entry_price - current_price
                self.trail_stop = self.initial_stop - total_drop * self.trail_ratio
                # 🔒 强制保本约束：追踪止损不高于入场价
                if self.trail_stop > self.entry_price:
                    self.trail_stop = self.entry_price
                self.is_activated = True
                logger.info(
                    f"🔓 追踪激活(空) | 浮盈{profit_pct*100:.2f}% | "
                    f"止损移动至 {self.trail_stop:.2f}"
                )

        # ---- 计算反弹止盈价 ----
        drawup_exit = self.trough_price * (1 + self.drawdown_pct)

        # ---- 平仓判断 ----
        if not self.is_activated and current_price >= self.initial_stop:
            self.status = PositionStatus.CLOSED
            self.close_reason = CloseReason.INITIAL_STOP
            logger.warning(
                f"🔴 平空(初始止损): 价格{current_price:.2f} ≥ "
                f"止损{self.initial_stop:.2f}"
            )

        elif self.is_activated and current_price >= self.trail_stop:
            self.status = PositionStatus.CLOSED
            self.close_reason = CloseReason.TRAIL_STOP
            logger.info(
                f"🟡 平空(追踪止损): 价格{current_price:.2f} ≥ "
                f"追踪止损{self.trail_stop:.2f} | 谷值{self.trough_price:.2f}"
            )

        elif self.is_activated and current_price >= drawup_exit:
            self.status = PositionStatus.CLOSED
            self.close_reason = CloseReason.PEAK_DRAWDOWN
            logger.info(
                f"🟢 平空(反弹止盈): 价格{current_price:.2f} ≥ "
                f"反弹价{drawup_exit:.2f} | 谷值反弹{self.drawdown_pct*100:.2f}%"
            )

        state.status = self.status
        state.peak_price = self.trough_price
        state.trail_stop = self.trail_stop
        state.is_activated = self.is_activated
        state.float_pnl_pct = (
            (self.entry_price - current_price) / self.entry_price * 100
        )
        if self.status == PositionStatus.CLOSED:
            state.close_reason = self.close_reason

        return state


# ============================================================
# 统一持仓管理接口
# ============================================================

class PositionManager:
    """
    统一持仓管理
    自动判断多/空方向，透明处理持仓更新
    """

    def __init__(self):
        self._long_pos: LongPosition = None
        self._short_pos: ShortPosition = None
        self._is_long: bool = False

    def open_long(self, entry_price: float, signal_kline_low: float):
        """开多仓"""
        self._long_pos = LongPosition(entry_price, signal_kline_low)
        self._short_pos = None
        self._is_long = True
        logger.info(f"📈 开多仓 | 入场:{entry_price:.2f} | "
                     f"止损:{self._long_pos.initial_stop:.2f}")

    def open_short(self, entry_price: float, signal_kline_high: float):
        """开空仓"""
        self._short_pos = ShortPosition(entry_price, signal_kline_high)
        self._long_pos = None
        self._is_long = False
        logger.info(f"📉 开空仓 | 入场:{entry_price:.2f} | "
                     f"止损:{self._short_pos.initial_stop:.2f}")

    @property
    def has_position(self) -> bool:
        return self._long_pos is not None or self._short_pos is not None

    @property
    def is_long(self) -> bool:
        return self._is_long

    def update(self, current_price: float) -> PositionState:
        """
        更新持仓状态
        返回: PositionState（含平仓信号）
        """
        if self._long_pos:
            return self._long_pos.update(current_price)
        elif self._short_pos:
            return self._short_pos.update(current_price)
        return PositionState(status=PositionStatus.CLOSED, close_reason=CloseReason.ERROR)

    def close(self):
        """手动平仓"""
        if self._long_pos:
            self._long_pos.status = PositionStatus.CLOSED
            self._long_pos.close_reason = CloseReason.MANUAL
        if self._short_pos:
            self._short_pos.status = PositionStatus.CLOSED
            self._short_pos.close_reason = CloseReason.MANUAL
        self._long_pos = None
        self._short_pos = None

    @property
    def stop_loss_price(self) -> float:
        """当前有效止损位"""
        if self._long_pos:
            return self._long_pos.trail_stop
        if self._short_pos:
            return self._short_pos.trail_stop
        return 0.0

    @property
    def entry_price(self) -> float:
        if self._long_pos:
            return self._long_pos.entry_price
        if self._short_pos:
            return self._short_pos.entry_price
        return 0.0


# 全局实例
position_manager = PositionManager()
