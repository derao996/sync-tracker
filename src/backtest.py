"""
回测框架 — 历史数据验证策略有效性
使用纯Python实现，不依赖外部回测框架
"""
import sys
import os
from datetime import datetime, timezone, timedelta
from dataclasses import dataclass, field
from typing import Optional

# 将项目根目录加入路径
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.config import strategy_config_dict
from src.data import DataManager, _deduplicate_levels


CST = timezone(timedelta(hours=8))


@dataclass
class BacktestTrade:
    """单笔回测交易记录"""
    entry_time: str
    exit_time: str
    direction: str  # LONG / SHORT
    entry_price: float
    exit_price: float
    quantity: float
    stop_loss: float
    take_profit: float
    pnl: float
    pnl_pct: float
    close_reason: str
    bars_held: int


@dataclass
class BacktestResult:
    """回测结果汇总"""
    total_trades: int = 0
    wins: int = 0
    losses: int = 0
    win_rate: float = 0.0
    total_pnl: float = 0.0
    total_pnl_pct: float = 0.0
    avg_pnl: float = 0.0
    max_drawdown: float = 0.0
    profit_factor: float = 0.0
    sharpe_ratio: float = 0.0
    avg_bars_held: float = 0.0
    trades: list[BacktestTrade] = field(default_factory=list)


class SimpleBacktester:
    """
    简化回测引擎
    模拟多周期共振策略在历史K线上的表现
    """

    def __init__(self, capital: float = 1000.0):
        self.capital = capital
        self.config = strategy_config_dict
        self.dm = DataManager()

    def run(self, klines_4h: list, klines_5m: list) -> BacktestResult:
        """
        运行回测
        4H 用于趋势判定和关键位
        5min 用于入场信号和持仓管理
        """
        result = BacktestResult()
        equity = self.capital
        peak_equity = self.capital
        position = None  # 持仓: {direction, entry, stop, tp, quantity}

        i_4h = 0
        for i in range(100, len(klines_5m) - 1):
            current_5m = klines_5m[i]
            prev_5m = klines_5m[i - 1]

            # 更新4H索引
            while (i_4h < len(klines_4h) - 1 and
                   klines_4h[i_4h + 1].open_time <= current_5m.open_time):
                i_4h += 1

            # ---- 持仓管理 ----
            if position:
                pos = position

                # 更新峰值/谷值
                if pos["direction"] == "LONG":
                    if current_5m.high > pos.get("peak", pos["entry"]):
                        pos["peak"] = current_5m.high
                        # 1:1 追踪止损
                        pos["trail_stop"] += (
                            current_5m.high - pos.get("last_peak", pos["entry"])
                        )
                        pos["last_peak"] = current_5m.high

                    pos["float_pnl"] = (
                        (current_5m.close - pos["entry"]) / pos["entry"]
                    )

                    # 激活追踪
                    if not pos.get("activated") and pos["float_pnl"] >= 0.008:
                        pos["activated"] = True
                        total_gain = current_5m.close - pos["entry"]
                        pos["trail_stop"] = pos["initial_stop"] + total_gain
                        pos["trail_stop"] = max(pos["trail_stop"], pos["entry"])

                    # 平仓条件
                    drawdown_exit = pos.get("peak", pos["entry"]) * 0.996
                    close_price = None
                    close_reason = None

                    if current_5m.low <= pos["initial_stop"] and not pos.get("activated"):
                        close_price = pos["initial_stop"]
                        close_reason = "初始止损"
                    elif pos.get("activated") and current_5m.low <= pos["trail_stop"]:
                        close_price = pos["trail_stop"]
                        close_reason = "追踪止损"
                    elif pos.get("activated") and current_5m.low <= drawdown_exit:
                        close_price = drawdown_exit
                        close_reason = "峰值回撤止盈"

                    if close_price:
                        pnl = (close_price - pos["entry"]) * pos["quantity"]
                        pnl_pct = (close_price - pos["entry"]) / pos["entry"] * 100
                        equity += pnl
                        result.trades.append(BacktestTrade(
                            entry_time=datetime.fromtimestamp(
                                pos["entry_time"] / 1000, tz=CST
                            ).isoformat(),
                            exit_time=datetime.fromtimestamp(
                                current_5m.open_time / 1000, tz=CST
                            ).isoformat(),
                            direction="LONG",
                            entry_price=pos["entry"],
                            exit_price=close_price,
                            quantity=pos["quantity"],
                            stop_loss=pos["initial_stop"],
                            take_profit=pos.get("tp", 0),
                            pnl=pnl,
                            pnl_pct=pnl_pct,
                            close_reason=close_reason,
                            bars_held=i - pos.get("entry_index", i),
                        ))
                        if pnl > 0:
                            result.wins += 1
                        else:
                            result.losses += 1
                        result.total_trades += 1
                        result.total_pnl += pnl
                        peak_equity = max(peak_equity, equity)
                        position = None

                else:  # SHORT
                    if current_5m.low < pos.get("trough", pos["entry"]):
                        old_trough = pos.get("trough", pos["entry"])
                        pos["trough"] = current_5m.low
                        pos["trail_stop"] -= (old_trough - pos["trough"]) * 1.0
                        pos["last_trough"] = current_5m.low

                    pos["float_pnl"] = (
                        (pos["entry"] - current_5m.close) / pos["entry"]
                    )

                    if not pos.get("activated") and pos["float_pnl"] >= 0.008:
                        pos["activated"] = True
                        total_drop = pos["entry"] - current_5m.close
                        pos["trail_stop"] = pos["initial_stop"] - total_drop
                        pos["trail_stop"] = min(pos["trail_stop"], pos["entry"])

                    drawup_exit = pos.get("trough", pos["entry"]) * 1.004
                    close_price = None
                    close_reason = None

                    if current_5m.high >= pos["initial_stop"] and not pos.get("activated"):
                        close_price = pos["initial_stop"]
                        close_reason = "初始止损"
                    elif pos.get("activated") and current_5m.high >= pos["trail_stop"]:
                        close_price = pos["trail_stop"]
                        close_reason = "追踪止损"
                    elif pos.get("activated") and current_5m.high >= drawup_exit:
                        close_price = drawup_exit
                        close_reason = "谷值反弹止盈"

                    if close_price:
                        pnl = (pos["entry"] - close_price) * pos["quantity"]
                        pnl_pct = (pos["entry"] - close_price) / pos["entry"] * 100
                        equity += pnl
                        result.trades.append(BacktestTrade(
                            entry_time=datetime.fromtimestamp(
                                pos["entry_time"] / 1000, tz=CST
                            ).isoformat(),
                            exit_time=datetime.fromtimestamp(
                                current_5m.open_time / 1000, tz=CST
                            ).isoformat(),
                            direction="SHORT",
                            entry_price=pos["entry"],
                            exit_price=close_price,
                            quantity=pos["quantity"],
                            stop_loss=pos["initial_stop"],
                            take_profit=pos.get("tp", 0),
                            pnl=pnl,
                            pnl_pct=pnl_pct,
                            close_reason=close_reason,
                            bars_held=i - pos.get("entry_index", i),
                        ))
                        if pnl > 0:
                            result.wins += 1
                        else:
                            result.losses += 1
                        result.total_trades += 1
                        result.total_pnl += pnl
                        peak_equity = max(peak_equity, equity)
                        position = None

                # 更新最大回撤
                if equity < peak_equity:
                    dd = (peak_equity - equity) / peak_equity * 100
                    result.max_drawdown = max(result.max_drawdown, dd)

                continue

            # ---- 入场信号评估 ----
            if position is not None:
                continue

            # 简单趋势判定：用当前可见的4H数据
            trend_4h = klines_4h[:i_4h + 1]
            if len(trend_4h) < 20:
                continue

            trend_closes = [k.close for k in trend_4h[-20:]]
            ma50 = sum(trend_closes) / len(trend_closes)
            current_4h_close = trend_closes[-1]

            # 简化道氏结构检测
            trend_highs = [k.high for k in trend_4h[-20:]]
            trend_lows = [k.low for k in trend_4h[-20:]]

            swing_highs = []
            swing_lows = []
            for j in range(2, len(trend_4h[-20:]) - 2):
                if trend_highs[j] == max(trend_highs[j-2:j+3]):
                    swing_highs.append((j, trend_highs[j]))
                if trend_lows[j] == min(trend_lows[j-2:j+3]):
                    swing_lows.append((j, trend_lows[j]))

            if len(swing_highs) < 2 or len(swing_lows) < 2:
                continue

            is_bullish = (
                swing_highs[-1][1] > swing_highs[-2][1] and
                swing_lows[-1][1] > swing_lows[-2][1] and
                current_4h_close > ma50
            )
            is_bearish = (
                swing_highs[-1][1] < swing_highs[-2][1] and
                swing_lows[-1][1] < swing_lows[-2][1] and
                current_4h_close < ma50
            )

            if not is_bullish and not is_bearish:
                continue

            # 支持压力计算
            supports, resistances = self.dm.calc_swing_levels(trend_4h)
            if not supports and not resistances:
                continue

            # 简化入场信号（5min 吞没形态）
            prev_body = prev_5m.close - prev_5m.open
            curr_body = current_5m.close - current_5m.open

            # 看涨吞没
            if is_bullish and prev_body < 0 and curr_body > 0:
                if (current_5m.close > prev_5m.open and
                        current_5m.open < prev_5m.close):
                    # 关键位检查
                    nearest_support = max(supports) if supports else 0
                    if nearest_support and abs(
                        current_5m.close - nearest_support
                    ) / nearest_support <= 0.005:
                        sl = current_5m.low * 0.9985
                        tp = min(resistances) if resistances else current_5m.close * 1.03
                        risk = current_5m.close - sl
                        reward = tp - current_5m.close
                        if risk > 0 and reward / risk >= 1.5:
                            qty = (equity * 0.01) / risk  # 1%风险
                            position = {
                                "direction": "LONG",
                                "entry": current_5m.close,
                                "entry_time": current_5m.open_time,
                                "entry_index": i,
                                "initial_stop": sl,
                                "trail_stop": sl,
                                "tp": tp,
                                "quantity": qty,
                                "peak": current_5m.close,
                                "activated": False,
                                "float_pnl": 0,
                            }

            # 看跌吞没
            if is_bearish and prev_body > 0 and curr_body < 0:
                if (current_5m.open > prev_5m.close and
                        current_5m.close < prev_5m.open):
                    nearest_resistance = min(resistances) if resistances else 0
                    if nearest_resistance and abs(
                        current_5m.close - nearest_resistance
                    ) / nearest_resistance <= 0.005:
                        sl = current_5m.high * 1.0015
                        tp = max(supports) if supports else current_5m.close * 0.97
                        risk = sl - current_5m.close
                        reward = current_5m.close - tp
                        if risk > 0 and reward / risk >= 1.5:
                            qty = (equity * 0.01) / risk
                            position = {
                                "direction": "SHORT",
                                "entry": current_5m.close,
                                "entry_time": current_5m.open_time,
                                "entry_index": i,
                                "initial_stop": sl,
                                "trail_stop": sl,
                                "tp": tp,
                                "quantity": qty,
                                "trough": current_5m.close,
                                "activated": False,
                                "float_pnl": 0,
                            }

        # ---- 汇总统计 ----
        result.total_trades = len(result.trades)
        if result.total_trades > 0:
            result.win_rate = result.wins / result.total_trades * 100
            result.avg_pnl = result.total_pnl / result.total_trades
            result.total_pnl_pct = result.total_pnl / self.capital * 100

            gross_profit = sum(t.pnl for t in result.trades if t.pnl > 0)
            gross_loss = abs(sum(t.pnl for t in result.trades if t.pnl < 0))
            result.profit_factor = (
                gross_profit / gross_loss if gross_loss > 0 else float('inf')
            )

            result.avg_bars_held = (
                sum(t.bars_held for t in result.trades) / result.total_trades
            )

        return result


def print_result(result: BacktestResult):
    """打印回测结果"""
    print("\n" + "=" * 60)
    print("📊 回测结果汇总")
    print("=" * 60)
    print(f"  总交易次数: {result.total_trades}")
    print(f"  盈利次数:   {result.wins}")
    print(f"  亏损次数:   {result.losses}")
    print(f"  胜率:       {result.win_rate:.1f}%")
    print(f"  总盈亏:     {result.total_pnl:+.2f} USDT ({result.total_pnl_pct:+.2f}%)")
    print(f"  平均盈亏:   {result.avg_pnl:+.2f} USDT")
    print(f"  最大回撤:   {result.max_drawdown:.2f}%")
    print(f"  盈亏比:     {result.profit_factor:.2f}")
    print(f"  平均持仓:   {result.avg_bars_held:.1f} 根5minK线")
    print("-" * 60)

    # 按平仓原因统计
    reasons = {}
    for t in result.trades:
        reasons[t.close_reason] = reasons.get(t.close_reason, 0) + 1
    print("  平仓原因分布:")
    for reason, count in reasons.items():
        print(f"    {reason}: {count}次")

    # 最近10笔交易
    if result.trades:
        print("\n  最近10笔交易:")
        for t in result.trades[-10:]:
            emoji = "🟢" if t.pnl > 0 else "🔴"
            print(
                f"    {emoji} {t.direction} | {t.entry_time[:16]} → "
                f"{t.exit_time[:16]} | {t.pnl:+.2f}USDT | {t.close_reason}"
            )
    print("=" * 60 + "\n")


if __name__ == "__main__":
    print("回测模块")
    print("用法: 从主程序导入 SimpleBacktester 并传入历史K线数据")
    print("示例:")
    print("  from src.backtest import SimpleBacktester")
    print("  bt = SimpleBacktester(capital=1000)")
    print("  result = bt.run(klines_4h, klines_5m)")
    print("  print_result(result)")
