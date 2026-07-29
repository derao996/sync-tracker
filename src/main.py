"""
BTC 自动交易系统 — 主程序入口
编排所有模块，实现完整的 信号→执行→持仓管理 循环
"""
import asyncio
import signal as unix_signal
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

from loguru import logger as log

from .config import app_config
from .logger import setup_logger, trade_log
from .exchange import exchange
from .data import data_manager
from .strategy_entry import entry_strategy, SignalType
from .strategy_position import position_manager, PositionStatus, CloseReason
from .risk_manager import risk_manager
from .executor import create_executor
from .monitor import trade_db, notifier


# 北京时间
CST = timezone(timedelta(hours=8))


class TradingSystem:
    """
    BTC 自动交易系统主控制器
    """

    def __init__(self):
        self.executor = create_executor(position_manager, risk_manager)
        self._running = False
        self._current_trade_id: int = None
        self._start_time: str = ""
        self._last_daily_reset: str = ""
        self._loop_count: int = 0
        self._error_count: int = 0

    # ============================================================
    # 生命周期管理
    # ============================================================

    async def startup(self):
        """系统启动"""
        setup_logger()
        self._running = True
        self._start_time = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
        self._last_daily_reset = datetime.now(CST).strftime("%Y-%m-%d")

        log.info("=" * 60)
        log.info(f"🚀 BTC 自动交易系统启动")
        log.info(f"   模式: {app_config.trade_mode.upper()}")
        log.info(f"   标的: {app_config.symbol}")
        log.info(f"   资金: {app_config.account_capital} USDT")
        log.info(f"   策略: 多周期共振 + 两阶段追踪止盈")
        log.info(f"   启动时间: {self._start_time}")
        log.info("=" * 60)

        # 检查API连接
        try:
            price = await exchange.get_current_price()
            if price > 0:
                log.info(f"✅ 交易所连接正常 | BTC当前价格: {price:.2f}")
            else:
                log.error("❌ 无法获取BTC价格，请检查API配置")
                self._running = False
                return
        except Exception as e:
            log.error(f"❌ 交易所连接失败: {e}")
            self._running = False
            return

        # 检查当前持仓（防止重复开仓）
        positions = await exchange.get_positions()
        if positions:
            log.warning(f"⚠️ 检测到现有持仓 {len(positions)} 个，请手动处理")
            for p in positions:
                log.warning(f"   {p.symbol} {p.position_side} "
                            f"数量:{p.quantity} 入场:{p.entry_price} "
                            f"浮盈:{p.unrealized_pnl}")

        log.info("✅ 系统就绪，开始监控行情...")

    async def shutdown(self):
        """优雅关闭"""
        log.info("🛑 收到关闭信号，正在安全退出...")
        self._running = False

        # 取消所有挂单（不自动平仓，保护现有仓位）
        try:
            await exchange.cancel_all_orders()
        except Exception:
            pass

        # 关闭数据库和连接
        trade_db.close()
        await exchange.close()

        log.info("✅ 系统已安全关闭")
        sys.exit(0)

    # ============================================================
    # 主循环
    # ============================================================

    async def run(self):
        """主交易循环"""
        await self.startup()
        if not self._running:
            return

        interval = app_config.loop_interval_seconds

        while self._running:
            try:
                self._loop_count += 1

                # 每日重置风控统计
                self._check_daily_reset()

                # ---- 获取行情数据 ----
                log.debug(f"--- 循环 #{self._loop_count} ---")
                md = await data_manager.fetch_all()

                if md.current_price <= 0:
                    log.warning("价格数据异常，跳过本轮")
                    await asyncio.sleep(interval)
                    continue

                # ---- 检查现有持仓 ----
                if position_manager.has_position:
                    close_reason = await self.executor.monitor_position(md.current_price)
                    if close_reason:
                        # 已平仓，记录结果
                        self._on_position_closed(close_reason)
                        # 平仓后冷却期
                        cooldown = app_config.strategy.cooldown_bars
                        log.info(f"平仓后冷却 {cooldown} 根K线 (~{cooldown*5}分钟)")
                    else:
                        # 持仓正常，打印状态
                        state = position_manager.update(md.current_price)
                        if self._loop_count % 5 == 0:  # 每5轮打印一次
                            act = "🔒已激活" if state.is_activated else "⏳未激活"
                            log.info(
                                f"持仓中 | 浮盈{state.float_pnl_pct:+.2f}% "
                                f"| 止损{state.trail_stop:.2f} | {act}"
                            )
                else:
                    # ---- 无持仓: 评估入场信号 ----
                    signal = await entry_strategy.evaluate(md)

                    if signal:
                        # 记录信号
                        trade_db.insert_signal(signal, executed=False)
                        trade_log.info(
                            f"信号: {signal.signal_type.value} | "
                            f"入场:{signal.entry_price:.2f} "
                            f"止损:{signal.stop_loss:.2f} "
                            f"止盈:{signal.take_profit:.2f} "
                            f"盈亏比:{signal.risk_reward:.2f}"
                        )

                        # 推送通知
                        await notifier.notify_signal(signal)

                        # 执行入场
                        success = await self.executor.execute_entry(signal)
                        if success:
                            trade_db.insert_signal(signal, executed=True)
                            self._current_trade_id = trade_db.insert_trade_open(
                                signal,
                                risk_manager.calculate_position_size(
                                    signal, signal.entry_price
                                ).quantity,
                                risk_manager.calculate_position_size(
                                    signal, signal.entry_price
                                ).leverage,
                            )
                            trade_log.info(
                                f"✅ 开仓: {signal.signal_type.value} "
                                f"@{signal.entry_price:.2f}"
                            )
                        else:
                            log.warning("入场执行失败")

                # 状态摘要（每10轮打印）
                if self._loop_count % 10 == 0:
                    stats = trade_db.get_trade_stats(7)
                    log.info(
                        f"📊 近7日: 交易{stats['total']}笔 "
                        f"胜率{stats['win_rate']:.0f}% "
                        f"累计盈亏{stats['total_pnl']:+.2f}USDT"
                    )

                self._error_count = 0  # 正常循环，重置错误计数

            except Exception as e:
                self._error_count += 1
                log.exception(f"主循环异常: {e}")

                if self._error_count > 5:
                    log.critical("连续异常超限，触发紧急保护")
                    await self.executor.emergency_close("连续异常超限")
                    await notifier.notify_error(
                        f"系统连续 {self._error_count} 次异常，已紧急平仓"
                    )
                    self._running = False
                    break

            # 等待下一轮
            await asyncio.sleep(interval)

        await self.shutdown()

    def _on_position_closed(self, close_reason: CloseReason):
        """平仓后处理"""
        pnl = self.executor.last_trade_pnl
        state = position_manager.update(0)  # 获取最后状态

        # 更新数据库
        if self._current_trade_id:
            trade_db.update_trade_close(
                self._current_trade_id,
                state.current_price if state.current_price > 0 else 0,
                close_reason,
                pnl,
                state.float_pnl_pct,
            )
            self._current_trade_id = None

        # 推送通知
        asyncio.create_task(notifier.notify_close(close_reason, pnl, state.float_pnl_pct))

    def _check_daily_reset(self):
        """检查是否需要每日重置"""
        today = datetime.now(CST).strftime("%Y-%m-%d")
        if today != self._last_daily_reset:
            risk_manager.reset_daily()
            self._last_daily_reset = today


# ============================================================
# 程序入口
# ============================================================

def main():
    """主函数"""
    system = TradingSystem()

    # 注册信号处理（优雅关闭）
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    for sig in (unix_signal.SIGINT, unix_signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, lambda: asyncio.create_task(system.shutdown()))
        except (NotImplementedError, ValueError):
            # Windows 不支持 add_signal_handler
            pass

    try:
        loop.run_until_complete(system.run())
    except KeyboardInterrupt:
        log.info("收到键盘中断")
        loop.run_until_complete(system.shutdown())
    finally:
        loop.close()


if __name__ == "__main__":
    main()
