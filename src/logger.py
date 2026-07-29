"""
日志模块 — 结构化日志 + SQLite 交易记录
"""
import sys
import os
from pathlib import Path
from loguru import logger

from .config import app_config


def setup_logger():
    """配置 loguru 日志系统"""
    log_level = app_config.log_level
    log_dir = Path("logs")
    log_dir.mkdir(exist_ok=True)

    # 移除默认handler
    logger.remove()

    # 控制台输出（彩色）
    logger.add(
        sys.stderr,
        format=(
            "<green>{time:YYYY-MM-DD HH:mm:ss}</green> | "
            "<level>{level: <8}</level> | "
            "<level>{message}</level>"
        ),
        level=log_level,
        colorize=True,
    )

    # 全量日志文件（按天轮转）
    logger.add(
        log_dir / "trader_{time:YYYY-MM-DD}.log",
        format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {name}:{function}:{line} | {message}",
        level="DEBUG",
        rotation="00:00",
        retention="30 days",
        compression="zip",
        encoding="utf-8",
    )

    # 交易信号专用日志
    logger.add(
        log_dir / "signals_{time:YYYY-MM-DD}.log",
        format="{time:YYYY-MM-DD HH:mm:ss} | {message}",
        level="INFO",
        rotation="00:00",
        retention="90 days",
        filter=lambda record: record["extra"].get("trade_log", False),
        encoding="utf-8",
    )

    # 错误日志
    logger.add(
        log_dir / "errors_{time:YYYY-MM-DD}.log",
        format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {name}:{function}:{line} | {message}",
        level="ERROR",
        rotation="00:00",
        retention="90 days",
        encoding="utf-8",
    )

    logger.info(f"日志系统已初始化 | 级别: {log_level}")
    return logger


# 交易日志（带标记的结构化日志）
trade_log = logger.bind(trade_log=True)
