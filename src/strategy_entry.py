"""
多周期共振入场策略引擎
四层架构：
  第一层：4H 趋势判定（道氏高低点结构）
  第二层：关键支撑压力位验证
  第三层：5min 入场触发信号
  第四层：风控过滤（异常行情、冷却期等）
"""
from enum import Enum
from dataclasses import dataclass
from typing import Optional
from loguru import logger

from .data import MarketData, data_manager
from .config import app_config, cfg_helper
from .exchange import Kline


# ============================================================
# 枚举与数据类
# ============================================================

class BigTrend(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"
    RANGE = "RANGE"


class SignalType(str, Enum):
    OPEN_LONG = "OPEN_LONG"
    OPEN_SHORT = "OPEN_SHORT"
    NO_SIGNAL = "NO_SIGNAL"


@dataclass
class TradeSignal:
    """交易信号"""
    signal_type: SignalType
    big_trend: BigTrend
    entry_price: float           # 信号触发时的价格（5min收盘价）
    signal_kline: Kline          # 触发信号的5min K线
    stop_loss: float             # 初始止损位
    take_profit: float           # 止盈目标位
    risk_reward: float           # 盈亏比
    reason: str                  # 触发原因
    timestamp: int               # 信号时间戳
    nearest_support: float = 0   # 最近支撑位
    nearest_resistance: float = 0  # 最近压力位


# ============================================================
# 入场策略引擎
# ============================================================

class EntryStrategy:
    """多周期共振入场策略"""

    def __init__(self):
        cfg = app_config.strategy
        self.cfg = cfg
        self._ban_until: int = 0       # 禁交易截止时间戳
        self._last_close_time: int = 0  # 上次平仓时间

    # ============================================================
    # 第一层：大周期趋势判定
    # ============================================================

    def determine_trend(self, klines: list[Kline]) -> BigTrend:
        """
        4H 道氏高低点结构趋势判定
        """
        cfg = self.cfg.trend
        lookback = cfg.trend_lookback_bars
        recent = klines[-lookback:] if len(klines) >= lookback else klines

        if len(recent) < 5:
            return BigTrend.RANGE

        highs = [k.high for k in recent]
        lows = [k.low for k in recent]
        closes = [k.close for k in recent]

        # 查找局部高低点
        swing_highs = []
        swing_lows = []
        for i in range(2, len(recent) - 2):
            if highs[i] == max(highs[i-2:i+3]):
                swing_highs.append((i, highs[i]))
            if lows[i] == min(lows[i-2:i+3]):
                swing_lows.append((i, lows[i]))

        if len(swing_highs) < 2 or len(swing_lows) < 2:
            # 无法识别清晰的高低点结构
            return self._fallback_trend_check(recent)

        # 检查HH+HL (多头) 或 LH+LL (空头)
        last_two_highs = swing_highs[-2:]
        last_two_lows = swing_lows[-2:]

        has_hh = last_two_highs[1][1] > last_two_highs[0][1]
        has_hl = last_two_lows[1][1] > last_two_lows[0][1]
        has_lh = last_two_highs[1][1] < last_two_highs[0][1]
        has_ll = last_two_lows[1][1] < last_two_lows[0][1]

        current_price = closes[-1]
        ma50 = data_manager.calc_ma(closes, cfg.ma_trend_period)

        # 震荡检测
        range_pct = (max(highs) - min(lows)) / min(lows) * 100
        if range_pct < cfg.range_threshold_pct:
            logger.debug(f"判定震荡: 振幅 {range_pct:.2f}% < {cfg.range_threshold_pct}%")
            return BigTrend.RANGE

        # 多头判定
        if has_hh and has_hl and current_price > ma50:
            # 验证最近回调没破重要低点
            last_important_low = last_two_lows[0][1]
            recent_low = min(lows[-3:])  # 最近3根低点
            if recent_low > last_important_low:
                logger.info(
                    f"4H 多头趋势: HH={has_hh} HL={has_hl} "
                    f"价格{current_price:.0f}>{ma50:.0f}(MA50)"
                )
                return BigTrend.LONG

        # 空头判定
        if has_lh and has_ll and current_price < ma50:
            last_important_high = last_two_highs[0][1]
            recent_high = max(highs[-3:])
            if recent_high < last_important_high:
                logger.info(
                    f"4H 空头趋势: LH={has_lh} LL={has_ll} "
                    f"价格{current_price:.0f}<{ma50:.0f}(MA50)"
                )
                return BigTrend.SHORT

        logger.debug(f"4H 震荡: 无明确趋势结构")
        return BigTrend.RANGE

    def _fallback_trend_check(self, klines: list[Kline]) -> BigTrend:
        """高低点结构不清晰时的回退判断：纯MA比较"""
        closes = [k.close for k in klines]
        if len(closes) < 2:
            return BigTrend.RANGE

        ma20 = data_manager.calc_ma(closes, 20)
        ma50 = data_manager.calc_ma(closes, 50)
        current = closes[-1]

        range_pct = abs(closes[-1] - closes[-min(5, len(closes))]) / closes[-min(5, len(closes))] * 100
        if range_pct < self.cfg.trend.range_threshold_pct:
            return BigTrend.RANGE

        if current > ma20 > ma50 and ma20 > ma50:
            return BigTrend.LONG
        elif current < ma20 < ma50 and ma20 < ma50:
            return BigTrend.SHORT
        return BigTrend.RANGE

    # ============================================================
    # 第二层：关键位验证
    # ============================================================

    def check_support_for_long(
        self, price: float, supports: list[float], resistances: list[float],
        klines_4h: list[Kline]
    ) -> tuple[bool, float, str]:
        """
        做多关键位验证
        返回: (是否通过, 最近的支撑位, 原因)
        """
        tolerance = cfg_helper.price_tolerance
        breakout_threshold = cfg_helper.breakout_threshold

        # 条件A：价格回踩支撑位附近
        for s in sorted(supports, reverse=True):
            deviation = abs(price - s) / s
            if deviation <= tolerance:
                # 检查支撑是否有效（没被跌破）
                if not self._is_level_broken(
                    s, klines_4h, breakout_threshold, "support"
                ):
                    return True, s, f"价格回踩支撑 {s:.2f} (偏差 {deviation*100:.2f}%)"

        # 条件B：价格突破旧压力，压力转支撑
        for r in sorted(resistances, reverse=True):
            deviation = abs(price - r) / r
            if deviation <= tolerance:
                # 检查是否已有效突破
                if self._is_level_broken(
                    r, klines_4h, breakout_threshold, "resistance"
                ):
                    return True, r, f"突破旧压力 {r:.2f} 转为支撑 (偏差 {deviation*100:.2f}%)"

        return False, 0, "未到达有效支撑区域"

    def check_resistance_for_short(
        self, price: float, supports: list[float], resistances: list[float],
        klines_4h: list[Kline]
    ) -> tuple[bool, float, str]:
        """
        做空关键位验证
        返回: (是否通过, 最近的压力位, 原因)
        """
        tolerance = cfg_helper.price_tolerance
        breakout_threshold = cfg_helper.breakout_threshold

        # 条件A：价格反弹到压力位附近
        for r in sorted(resistances):
            deviation = abs(price - r) / r
            if deviation <= tolerance:
                if not self._is_level_broken(
                    r, klines_4h, breakout_threshold, "resistance"
                ):
                    return True, r, f"价格反弹至压力 {r:.2f} (偏差 {deviation*100:.2f}%)"

        # 条件B：价格跌破旧支撑，支撑转压力
        for s in sorted(supports, reverse=True):
            deviation = abs(price - s) / s
            if deviation <= tolerance:
                if self._is_level_broken(
                    s, klines_4h, breakout_threshold, "support"
                ):
                    return True, s, f"跌破支撑 {s:.2f} 转为压力 (偏差 {deviation*100:.2f}%)"

        return False, 0, "未到达有效压力区域"

    def _is_level_broken(
        self, level: float, klines: list[Kline],
        threshold: float, level_type: str
    ) -> bool:
        """
        判断关键位是否被有效突破/跌破
        - support被跌破: 收盘价 < support * (1 - threshold)
        - resistance被突破: 收盘价 > resistance * (1 + threshold)
        """
        confirm_bars = self.cfg.srl.breakout_confirm_bars
        if len(klines) < confirm_bars:
            return False

        recent = klines[-confirm_bars:]
        if level_type == "support":
            return all(k.close < level * (1 - threshold) for k in recent)
        else:
            return all(k.close > level * (1 + threshold) for k in recent)

    # ============================================================
    # 第三层：小周期入场信号
    # ============================================================

    def check_long_entry(
        self, klines_5m: list[Kline]
    ) -> Optional[tuple[bool, Kline, str]]:
        """
        5min 做多入场触发
        返回: (是否触发, 信号K线, 原因)
        """
        if len(klines_5m) < 2:
            return None

        prev = klines_5m[-2]  # 前一根
        curr = klines_5m[-1]  # 最新收盘的

        entry_cfg = self.cfg.entry
        dm = data_manager

        # 条件A：看涨吞没
        engulf = dm.is_bullish_engulfing(prev, curr)
        # 条件B：锤子线
        hammer = dm.is_hammer(curr, entry_cfg.wick_body_ratio)

        if not (engulf or hammer):
            return None

        # 成交量验证（可选）
        if entry_cfg.volume_multiplier > 0:
            recent_volumes = [
                k.volume for k in klines_5m[-entry_cfg.volume_lookback-1:-1]
            ]
            avg_vol = sum(recent_volumes) / len(recent_volumes) if recent_volumes else 0
            if curr.volume < avg_vol * entry_cfg.volume_multiplier:
                logger.debug(
                    f"成交量不足: {curr.volume:.1f} < "
                    f"{avg_vol * entry_cfg.volume_multiplier:.1f}"
                )
                return None

        signal_reason = "看涨吞没" if engulf else "锤子线"
        return True, curr, signal_reason

    def check_short_entry(
        self, klines_5m: list[Kline]
    ) -> Optional[tuple[bool, Kline, str]]:
        """
        5min 做空入场触发
        返回: (是否触发, 信号K线, 原因)
        """
        if len(klines_5m) < 2:
            return None

        prev = klines_5m[-2]
        curr = klines_5m[-1]

        entry_cfg = self.cfg.entry
        dm = data_manager

        # 条件A：看跌吞没
        engulf = dm.is_bearish_engulfing(prev, curr)
        # 条件B：流星线
        star = dm.is_shooting_star(curr, entry_cfg.wick_body_ratio)

        if not (engulf or star):
            return None

        # 成交量验证
        if entry_cfg.volume_multiplier > 0:
            recent_volumes = [
                k.volume for k in klines_5m[-entry_cfg.volume_lookback-1:-1]
            ]
            avg_vol = sum(recent_volumes) / len(recent_volumes) if recent_volumes else 0
            if curr.volume < avg_vol * entry_cfg.volume_multiplier:
                return None

        signal_reason = "看跌吞没" if engulf else "流星线"
        return True, curr, signal_reason

    # ============================================================
    # 辅助确认: 1H 趋势一致性
    # ============================================================

    def check_1h_confirmation(
        self, trend_4h: BigTrend, klines_1h: list[Kline]
    ) -> bool:
        """
        1H 与 4H 趋势一致性校验
        - 4H看多时，1H不能是明确空头
        - 4H看空时，1H不能是明确多头
        """
        if not klines_1h or len(klines_1h) < 20:
            return True  # 数据不足时放行

        closes = [k.close for k in klines_1h]
        current = closes[-1]
        ma50_1h = data_manager.calc_ma(closes, 50)

        if trend_4h == BigTrend.LONG:
            # 1H不能是明确空头: 价格在MA50下方且MA下降
            ma20_1h = data_manager.calc_ma(closes, 20)
            if current < ma50_1h and ma20_1h < ma50_1h:
                logger.warning("1H明确空头，与4H多头矛盾，放弃交易")
                return False
        elif trend_4h == BigTrend.SHORT:
            ma20_1h = data_manager.calc_ma(closes, 20)
            if current > ma50_1h and ma20_1h > ma50_1h:
                logger.warning("1H明确多头，与4H空头矛盾，放弃交易")
                return False

        return True

    # ============================================================
    # 汇总：生成最终交易信号
    # ============================================================

    async def evaluate(self, md: MarketData) -> Optional[TradeSignal]:
        """
        完整入场评估流程
        返回: TradeSignal 或 None (无信号)
        """
        cfg = self.cfg

        # ---- 前置过滤 ----
        # 1. 禁交易期检查
        if md.timestamp < self._ban_until:
            logger.debug(f"处于禁交易期，剩余 {self._ban_until - md.timestamp}ms")
            return None

        # 2. 异常行情过滤
        if data_manager.is_abnormal_market(md):
            logger.warning("异常行情，暂停交易")
            return None

        # ---- 第一层: 大周期趋势 ----
        big_trend = self.determine_trend(md.klines_4h)
        if big_trend == BigTrend.RANGE:
            logger.debug("大周期震荡 RANGE，无信号")
            return None

        # ---- 辅助确认: 1H 一致性 ----
        if not self.check_1h_confirmation(big_trend, md.klines_1h):
            return None

        # ---- 第二层: 关键位验证 ----
        supports, resistances = md.support_levels, md.resistance_levels
        if not supports and not resistances:
            logger.warning("无有效支撑压力位，跳过")
            return None

        price = md.current_price
        signal_kline: Optional[Kline] = None
        stop_loss: float = 0
        take_profit: float = 0
        reason: str = ""
        signal_type: SignalType
        nearest_s: float = 0
        nearest_r: float = 0

        if big_trend == BigTrend.LONG:
            # 关键位
            ok, key_level, reason_srl = self.check_support_for_long(
                price, supports, resistances, md.klines_4h
            )
            if not ok:
                logger.debug(f"做多关键位验证失败: {reason_srl}")
                return None

            # 5min信号
            entry_result = self.check_long_entry(md.klines_5m)
            if not entry_result:
                logger.debug("无5min做多入场信号")
                return None

            _, signal_kline, candle_reason = entry_result
            signal_type = SignalType.OPEN_LONG
            reason = f"多头共振: [{reason_srl}] + [{candle_reason}]"

            # 止损 = 信号K线最低点 - 缓冲
            stop_loss = signal_kline.low * (1 - cfg_helper.stop_loss_buffer)
            # 止盈 = 最近4H压力位
            nearest_r = min(resistances) if resistances else signal_kline.close * 1.05
            take_profit = nearest_r
            nearest_s = key_level

        elif big_trend == BigTrend.SHORT:
            ok, key_level, reason_srl = self.check_resistance_for_short(
                price, supports, resistances, md.klines_4h
            )
            if not ok:
                logger.debug(f"做空关键位验证失败: {reason_srl}")
                return None

            entry_result = self.check_short_entry(md.klines_5m)
            if not entry_result:
                logger.debug("无5min做空入场信号")
                return None

            _, signal_kline, candle_reason = entry_result
            signal_type = SignalType.OPEN_SHORT
            reason = f"空头共振: [{reason_srl}] + [{candle_reason}]"

            # 止损 = 信号K线最高点 + 缓冲
            stop_loss = signal_kline.high * (1 + cfg_helper.stop_loss_buffer)
            # 止盈 = 最近4H支撑位
            nearest_s = max(supports) if supports else signal_kline.close * 0.95
            take_profit = nearest_s
            nearest_r = key_level

        else:
            return None

        if not signal_kline:
            return None

        # ---- 盈亏比校验 ----
        if signal_type == SignalType.OPEN_LONG:
            risk = signal_kline.close - stop_loss
            reward = take_profit - signal_kline.close
        else:
            risk = stop_loss - signal_kline.close
            reward = signal_kline.close - take_profit

        risk_reward = reward / risk if risk > 0 else 0

        if risk_reward < cfg.risk.min_risk_reward_ratio:
            logger.info(
                f"盈亏比不足: {risk_reward:.2f} < {cfg.risk.min_risk_reward_ratio} "
                f"(风险:{risk:.2f} 收益:{reward:.2f})"
            )
            return None

        # ---- 生成信号 ----
        logger.info(f"🔥 生成交易信号: {signal_type.value} | {reason}")
        logger.info(
            f"   入场:{signal_kline.close:.2f} 止损:{stop_loss:.2f} "
            f"止盈:{take_profit:.2f} 盈亏比:{risk_reward:.2f}"
        )

        return TradeSignal(
            signal_type=signal_type,
            big_trend=big_trend,
            entry_price=signal_kline.close,
            signal_kline=signal_kline,
            stop_loss=stop_loss,
            take_profit=take_profit,
            risk_reward=risk_reward,
            reason=reason,
            timestamp=md.timestamp,
            nearest_support=nearest_s,
            nearest_resistance=nearest_r,
        )

    # ============================================================
    # 禁交易管理
    # ============================================================

    def set_ban(self, duration_hours: float):
        """设置禁交易期（极端行情后）"""
        import time
        ban_ms = int(duration_hours * 3600 * 1000)
        self._ban_until = int(time.time() * 1000) + ban_ms
        logger.warning(f"设置禁交易期 {duration_hours}h, 至 {self._ban_until}")


# 全局实例
entry_strategy = EntryStrategy()
