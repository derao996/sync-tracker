"""
K线数据管理模块
- 多周期K线获取与缓存
- 技术指标计算 (MA, ATR, 摆动高低点)
- K线形态识别 (吞没, 锤子线, 流星线)
"""
import numpy as np
from typing import Optional
from dataclasses import dataclass, field
from loguru import logger

from .exchange import exchange, Kline
from .config import app_config, cfg_helper, strategy_config_dict


# ============================================================
# 数据缓存
# ============================================================

@dataclass
class MarketData:
    """市场数据快照"""
    symbol: str
    timestamp: int
    current_price: float

    # 多周期K线 (按时间倒序，[0]=最新已收盘)
    klines_4h: list[Kline] = field(default_factory=list)
    klines_1h: list[Kline] = field(default_factory=list)
    klines_5m: list[Kline] = field(default_factory=list)

    # 指标缓存
    ma50_4h: float = 0.0
    ma50_1h: float = 0.0
    atr_5m: float = 0.0
    atr_5m_mean: float = 0.0

    # 支撑压力位
    support_levels: list[float] = field(default_factory=list)
    resistance_levels: list[float] = field(default_factory=list)


class DataManager:
    """K线数据管理器"""

    def __init__(self):
        cfg = app_config.strategy
        self.symbol = app_config.symbol
        self.trend_bars = cfg.trend.trend_lookback_bars + 10  # 多取一些用于MA计算
        self.entry_bars = cfg.entry.volume_lookback + 50
        self.aux_bars = cfg.trend.trend_lookback_bars + 10
        self._cache: Optional[MarketData] = None
        self._last_fetch_4h: int = 0
        self._last_fetch_5m: int = 0

    async def fetch_all(self) -> MarketData:
        """获取全周期数据"""
        symbol = self.symbol

        # 并行获取多周期K线
        k4h = await exchange.get_klines("4h", self.trend_bars, symbol)
        k1h = await exchange.get_klines("1h", self.aux_bars, symbol)
        k5m = await exchange.get_klines("5m", self.entry_bars, symbol)
        current = await exchange.get_current_price(symbol)

        if not k4h or not k5m:
            logger.error("K线数据获取不完整，跳过本轮")
            return self._cache or MarketData(
                symbol=symbol, timestamp=0, current_price=0
            )

        md = MarketData(
            symbol=symbol,
            timestamp=k5m[-1].close_time,
            current_price=current,
            klines_4h=k4h,
            klines_1h=k1h if k1h else [],
            klines_5m=k5m,
        )

        # 预计算指标
        md.ma50_4h = self.calc_ma([k.close for k in k4h], 50)
        md.ma50_1h = self.calc_ma([k.close for k in k1h], 50) if k1h else 0
        md.atr_5m = self.calc_atr(k5m, 14)
        md.atr_5m_mean = self.calc_atr_mean(k5m, 20)
        md.support_levels, md.resistance_levels = self.calc_swing_levels(k4h)

        self._cache = md
        return md

    # ============================================================
    # 技术指标
    # ============================================================

    @staticmethod
    def calc_ma(prices: list[float], period: int) -> float:
        """简单移动平均"""
        if len(prices) < period:
            return np.mean(prices) if prices else 0
        return float(np.mean(prices[-period:]))

    @staticmethod
    def calc_atr(klines: list[Kline], period: int) -> float:
        """平均真实波幅 (ATR)"""
        if len(klines) < period + 1:
            return 0.0

        tr_values = []
        for i in range(1, min(len(klines), period + 1)):
            h, l, pc = klines[-i].high, klines[-i].low, klines[-i-1].close
            tr = max(h - l, abs(h - pc), abs(l - pc))
            tr_values.append(tr)

        return float(np.mean(tr_values)) if tr_values else 0.0

    @staticmethod
    def calc_atr_mean(klines: list[Kline], period: int) -> float:
        """ATR均值（用于异常检测）"""
        if len(klines) < period * 2:
            return 0.0

        atrs = []
        for start in range(0, period):
            segment = klines[start:start + 15]
            if len(segment) >= 2:
                atrs.append(DataManager.calc_atr(segment, 14))

        return float(np.mean(atrs)) if atrs else 0.0

    @staticmethod
    def calc_swing_levels(
        klines: list[Kline], lookback: int = None, max_count: int = None
    ) -> tuple[list[float], list[float]]:
        """
        摆动高低点算法 — 识别支撑/压力位
        返回: (支撑列表, 压力列表)，价格由远到近排序
        """
        lookback = lookback or app_config.strategy.srl.swing_lookback
        max_count = max_count or app_config.strategy.srl.max_levels_count

        highs = [k.high for k in klines]
        lows = [k.low for k in klines]

        swing_highs = []
        swing_lows = []

        for i in range(lookback, len(klines) - lookback):
            # 摆动高点：高于前后各 lookback 根
            if highs[i] == max(highs[i-lookback:i+lookback+1]):
                swing_highs.append(highs[i])
            # 摆动低点：低于前后各 lookback 根
            if lows[i] == min(lows[i-lookback:i+lookback+1]):
                swing_lows.append(lows[i])

        # 去重合并相近点位（容差 0.5%）
        swing_highs = _deduplicate_levels(swing_highs, 0.005)
        swing_lows = _deduplicate_levels(swing_lows, 0.005)

        # 按价格排序（支撑低→高，压力高→低），只保留最近 max_count 个
        swing_highs_sorted = sorted(set(swing_highs), reverse=True)[:max_count]
        swing_lows_sorted = sorted(set(swing_lows))[:max_count]

        return swing_lows_sorted, swing_highs_sorted

    # ============================================================
    # K线形态识别
    # ============================================================

    @staticmethod
    def is_bullish_engulfing(prev: Kline, curr: Kline) -> bool:
        """看涨吞没：前阴后阳，阳线实体覆盖阴线实体"""
        prev_body = prev.close - prev.open
        curr_body = curr.open - curr.close

        if prev_body >= 0 or curr_body >= 0:
            return False  # 前一根不是阴线，或当前不是阳线

        return (curr.close > prev.open and curr.open < prev.close)

    @staticmethod
    def is_bearish_engulfing(prev: Kline, curr: Kline) -> bool:
        """看跌吞没：前阳后阴，阴线实体覆盖阳线实体"""
        prev_body = prev.close - prev.open
        curr_body = curr.open - curr.close

        if prev_body <= 0 or curr_body <= 0:
            return False  # 前一根不是阳线，或当前不是阴线

        return (curr.open > prev.close and curr.close < prev.open)

    @staticmethod
    def is_hammer(kline: Kline, wick_body_ratio: float = 2.0) -> bool:
        """
        锤子线：下影长≥实体×2，收盘靠近上沿
        用于做多信号
        """
        body = abs(kline.close - kline.open)
        if body == 0:
            return False

        lower_wick = kline.open - kline.low if kline.close > kline.open else kline.close - kline.low
        upper_wick = kline.high - kline.close if kline.close > kline.open else kline.high - kline.open

        wick_ratio_ok = lower_wick >= body * wick_body_ratio
        small_upper = upper_wick <= body * 0.5
        close_near_high = kline.close >= kline.high - body * 0.5

        return wick_ratio_ok and small_upper and close_near_high

    @staticmethod
    def is_shooting_star(kline: Kline, wick_body_ratio: float = 2.0) -> bool:
        """
        流星线：上影长≥实体×2，收盘靠近下沿
        用于做空信号
        """
        body = abs(kline.close - kline.open)
        if body == 0:
            return False

        upper_wick = kline.high - kline.close if kline.close > kline.open else kline.high - kline.open
        lower_wick = kline.open - kline.low if kline.close > kline.open else kline.close - kline.low

        wick_ratio_ok = upper_wick >= body * wick_body_ratio
        small_lower = lower_wick <= body * 0.5
        close_near_low = kline.close <= kline.low + body * 0.5

        return wick_ratio_ok and small_lower and close_near_low

    # ============================================================
    # 异常行情检测
    # ============================================================

    def is_abnormal_market(self, md: MarketData) -> bool:
        """检测是否为异常行情"""
        cfg = app_config.strategy.filter
        if md.atr_5m > 0 and md.atr_5m_mean > 0:
            if md.atr_5m > md.atr_5m_mean * cfg.atr_abnormal_multiplier:
                logger.warning(
                    f"异常波动率 ATR={md.atr_5m:.2f} > "
                    f"{cfg.atr_abnormal_multiplier}x 均值={md.atr_5m_mean:.2f}"
                )
                return True
        return False


def _deduplicate_levels(levels: list[float], tolerance: float) -> list[float]:
    """合并相近价格水平"""
    if not levels:
        return []
    sorted_levels = sorted(levels)
    result = [sorted_levels[0]]
    for lvl in sorted_levels[1:]:
        if abs(lvl - result[-1]) / result[-1] > tolerance:
            result.append(lvl)
    return result


# 全局实例
data_manager = DataManager()
