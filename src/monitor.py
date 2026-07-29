"""
监控模块 — 交易记录持久化 + Webhook 告警
"""
import json
import sqlite3
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional
from dataclasses import asdict

import aiohttp
from loguru import logger

from .config import app_config
from .strategy_entry import TradeSignal, SignalType
from .strategy_position import CloseReason


# 北京时间时区
CST = timezone(timedelta(hours=8))


class TradeDatabase:
    """SQLite 交易记录数据库"""

    def __init__(self, db_path: str = "data/trades.db"):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_tables()

    def _init_tables(self):
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                signal_type TEXT NOT NULL,
                entry_price REAL NOT NULL,
                entry_time TEXT NOT NULL,
                exit_price REAL,
                exit_time TEXT,
                quantity REAL NOT NULL,
                leverage INTEGER NOT NULL,
                stop_loss REAL NOT NULL,
                take_profit REAL NOT NULL,
                close_reason TEXT,
                pnl REAL,
                pnl_pct REAL,
                reason TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                signal_type TEXT NOT NULL,
                entry_price REAL,
                stop_loss REAL,
                take_profit REAL,
                risk_reward REAL,
                big_trend TEXT,
                reason TEXT,
                executed INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS daily_stats (
                date TEXT PRIMARY KEY,
                total_trades INTEGER DEFAULT 0,
                wins INTEGER DEFAULT 0,
                losses INTEGER DEFAULT 0,
                total_pnl REAL DEFAULT 0,
                max_drawdown REAL DEFAULT 0,
                win_rate REAL DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_trades_entry_time ON trades(entry_time);
            CREATE INDEX IF NOT EXISTS idx_signals_created ON signals(created_at);
        """)
        self.conn.commit()

    def insert_signal(self, signal: TradeSignal, executed: bool = False):
        """记录交易信号"""
        self.conn.execute(
            """INSERT INTO signals (signal_type, entry_price, stop_loss, take_profit,
               risk_reward, big_trend, reason, executed)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                signal.signal_type.value,
                signal.entry_price,
                signal.stop_loss,
                signal.take_profit,
                signal.risk_reward,
                signal.big_trend.value,
                signal.reason,
                1 if executed else 0,
            ),
        )
        self.conn.commit()

    def insert_trade_open(
        self, signal: TradeSignal, quantity: float, leverage: int
    ) -> int:
        """记录开仓"""
        now = datetime.now(CST).isoformat()
        cursor = self.conn.execute(
            """INSERT INTO trades (signal_type, entry_price, entry_time,
               quantity, leverage, stop_loss, take_profit, reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                signal.signal_type.value,
                signal.entry_price,
                now,
                quantity,
                leverage,
                signal.stop_loss,
                signal.take_profit,
                signal.reason,
            ),
        )
        self.conn.commit()
        return cursor.lastrowid

    def update_trade_close(
        self, trade_id: int, exit_price: float, close_reason: CloseReason,
        pnl: float, pnl_pct: float
    ):
        """记录平仓"""
        now = datetime.now(CST).isoformat()
        self.conn.execute(
            """UPDATE trades SET exit_price=?, exit_time=?, close_reason=?, pnl=?, pnl_pct=?
               WHERE id=?""",
            (exit_price, now, close_reason.value, pnl, pnl_pct, trade_id),
        )
        self.conn.commit()

    def get_trade_stats(self, days: int = 7) -> dict:
        """获取近N天交易统计"""
        cutoff = (datetime.now(CST) - timedelta(days=days)).isoformat()
        row = self.conn.execute(
            """SELECT COUNT(*) as total,
               SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins,
               SUM(CASE WHEN pnl <= 0 THEN 1 ELSE 0 END) as losses,
               COALESCE(SUM(pnl), 0) as total_pnl
               FROM trades WHERE entry_time >= ? AND exit_time IS NOT NULL""",
            (cutoff,),
        ).fetchone()

        total = row["total"] or 0
        wins = row["wins"] or 0
        return {
            "total": total,
            "wins": wins,
            "losses": row["losses"] or 0,
            "total_pnl": row["total_pnl"] or 0,
            "win_rate": (wins / total * 100) if total > 0 else 0,
        }

    def close(self):
        self.conn.close()


class Notifier:
    """Webhook 告警通知"""

    def __init__(self):
        self.webhook_url = app_config.webhook_url

    async def send(self, title: str, content: str, level: str = "info"):
        """发送通知"""
        if not self.webhook_url:
            return

        colors = {"info": 5814783, "warning": 16776960, "error": 16711680}
        payload = {
            "embeds": [{
                "title": title,
                "description": content,
                "color": colors.get(level, 5814783),
                "timestamp": datetime.now(CST).isoformat(),
            }]
        }

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    self.webhook_url, json=payload, timeout=10
                ) as resp:
                    if resp.status == 204:
                        logger.debug("通知已发送")
                    else:
                        logger.warning(f"通知发送失败: HTTP {resp.status}")
        except Exception as e:
            logger.warning(f"通知发送异常: {e}")

    async def notify_signal(self, signal: TradeSignal):
        """推送交易信号"""
        emoji = "📈" if signal.signal_type == SignalType.OPEN_LONG else "📉"
        await self.send(
            f"{emoji} 交易信号: {signal.signal_type.value}",
            (
                f"**方向**: {signal.big_trend.value}\n"
                f"**入场价**: {signal.entry_price}\n"
                f"**止损**: {signal.stop_loss}\n"
                f"**止盈**: {signal.take_profit}\n"
                f"**盈亏比**: {signal.risk_reward:.2f}\n"
                f"**原因**: {signal.reason}"
            ),
        )

    async def notify_close(
        self, close_reason: CloseReason, pnl: float, pnl_pct: float
    ):
        """推送平仓通知"""
        emoji = "🟢" if pnl > 0 else "🔴"
        await self.send(
            f"{emoji} 平仓: {close_reason.value}",
            (
                f"**原因**: {close_reason.value}\n"
                f"**盈亏**: {pnl:.2f} USDT ({pnl_pct:+.2f}%)"
            ),
        )

    async def notify_error(self, error_msg: str):
        """推送异常告警"""
        await self.send("🚨 系统异常", error_msg, level="error")


# 全局实例
trade_db = TradeDatabase()
notifier = Notifier()
