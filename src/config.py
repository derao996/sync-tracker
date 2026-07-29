"""
多周期共振交易体系 — 标准化参数配置
来源：入场策略文档 + 持仓策略文档
所有百分比类参数以"百分点数值"存储（如 0.3 = 0.3%），代码中使用时 /100 转为小数。
标注 🔴 为高敏感参数，调优需谨慎。
"""

import os
from dataclasses import dataclass, field
from typing import Literal
from dotenv import load_dotenv

load_dotenv()


@dataclass
class TrendConfig:
    """大周期趋势判定参数 — 定全局多空方向"""
    big_trend_timeframe: str = "4h"        # 基准K线周期
    trend_lookback_bars: int = 20           # 回溯K线数量
    ma_trend_period: int = 50               # 辅助均线周期
    breakout_threshold_pct: float = 0.4     # 🔴 有效突破/跌破收盘价偏离阈值(%)
    range_threshold_pct: float = 2.5        # 震荡判定幅度阈值(%)


@dataclass
class SRLConfig:
    """支撑压力位计算参数 — 定交易边界"""
    swing_lookback: int = 5                 # 🔴 摆动高低点前后对比K线数
    price_tolerance_pct: float = 0.3        # 🔴 价位匹配容差(%)
    max_levels_count: int = 4               # 保留最近有效支撑/压力位数量
    breakout_confirm_bars: int = 1          # 有效突破确认K线数


@dataclass
class EntrySignalConfig:
    """小周期入场信号参数 — 定入场时机"""
    entry_timeframe: str = "5m"             # 入场K线周期
    wick_body_ratio: float = 2.0            # 锤子线/流星线影线实体比
    engulf_cover_ratio: float = 1.0         # 吞没形态覆盖比例(1.0=完全覆盖)
    volume_lookback: int = 20               # 成交量均线回溯周期
    volume_multiplier: float = 1.2          # 放量验证倍数(0=关闭)
    signal_expire_bars: int = 1             # 信号有效K线数


@dataclass
class RiskConfig:
    """风控与仓位参数 — 控账户风险"""
    stop_loss_buffer_pct: float = 0.15      # 🔴 止损缓冲比例(%)
    min_risk_reward_ratio: float = 1.8      # 🔴 最低盈亏比要求
    single_trade_risk_pct: float = 1.0      # 🔴 单笔最大风险比例(%)
    trail_stop_trigger_pct: float = 1.0     # 移动止损触发比例(%)


@dataclass
class FilterConfig:
    """异常行情过滤参数 — 屏蔽极端行情"""
    atr_lookback: int = 20                  # ATR回溯周期
    atr_abnormal_multiplier: float = 2.0    # 波动率异常ATR倍数
    extreme_ban_bars: int = 4               # 极端行情禁交易K线数


@dataclass
class PositionConfig:
    """
    两阶段 1:1 追踪 + 峰值回撤止盈持仓策略
    来源：持仓策略文档
    """
    trail_activate_pct: float = 0.8         # 🔴 追踪策略激活阈值(%)，浮盈达标后启动锁盈
    trail_ratio: float = 1.0                # 止损跟随比例(1.0 = 1:1同步)
    peak_drawdown_pct: float = 0.4          # 🔴 峰值回撤清仓比例(%)


@dataclass
class StrategyConfig:
    """策略总配置 — 聚合所有子配置"""
    trend: TrendConfig = field(default_factory=TrendConfig)
    srl: SRLConfig = field(default_factory=SRLConfig)
    entry: EntrySignalConfig = field(default_factory=EntrySignalConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    filter: FilterConfig = field(default_factory=FilterConfig)
    position: PositionConfig = field(default_factory=PositionConfig)

    # 辅助周期
    aux_timeframe: str = "1h"               # 1H辅助确认

    # 并发控制
    max_concurrent_positions: int = 1       # 最大同时持仓数
    cooldown_bars: int = 2                  # 平仓后冷却K线数


# ============================================================
# 全局配置 — 从环境变量加载
# ============================================================

@dataclass
class AppConfig:
    """应用运行配置"""
    # 交易所
    api_key: str = field(
        default_factory=lambda: os.getenv("BINANCE_API_KEY", "")
    )
    api_secret: str = field(
        default_factory=lambda: os.getenv("BINANCE_API_SECRET", "")
    )
    trade_mode: Literal["testnet", "live"] = field(
        default_factory=lambda: os.getenv("TRADE_MODE", "testnet")  # type: ignore
    )

    # 交易标的
    symbol: str = field(
        default_factory=lambda: os.getenv("SYMBOL", "BTCUSDT")
    )

    # 账户
    account_capital: float = field(
        default_factory=lambda: float(os.getenv("ACCOUNT_CAPITAL", "1000.0"))
    )

    # 日志
    log_level: str = field(
        default_factory=lambda: os.getenv("LOG_LEVEL", "INFO")
    )

    # Webhook
    webhook_url: str = field(
        default_factory=lambda: os.getenv("WEBHOOK_URL", "")
    )

    # 策略
    strategy: StrategyConfig = field(default_factory=StrategyConfig)

    # 系统
    loop_interval_seconds: int = 60         # 主循环间隔(秒)
    max_retries: int = 3                    # API调用最大重试次数
    retry_delay: float = 2.0                # 重试间隔(秒)


# ============================================================
# 快捷访问 — 将百分比参数转为小数的辅助属性
# ============================================================

class ConfigHelper:
    """将百分点参数转为实际小数值的辅助类"""

    def __init__(self, cfg: AppConfig):
        self._cfg = cfg

    @property
    def breakout_threshold(self) -> float:
        return self._cfg.strategy.trend.breakout_threshold_pct / 100

    @property
    def price_tolerance(self) -> float:
        return self._cfg.strategy.srl.price_tolerance_pct / 100

    @property
    def stop_loss_buffer(self) -> float:
        return self._cfg.strategy.risk.stop_loss_buffer_pct / 100

    @property
    def single_trade_risk(self) -> float:
        return self._cfg.strategy.risk.single_trade_risk_pct / 100

    @property
    def trail_activate(self) -> float:
        return self._cfg.strategy.position.trail_activate_pct / 100

    @property
    def peak_drawdown(self) -> float:
        return self._cfg.strategy.position.peak_drawdown_pct / 100

    @property
    def trail_stop_trigger(self) -> float:
        return self._cfg.strategy.risk.trail_stop_trigger_pct / 100

    @property
    def range_threshold(self) -> float:
        return self._cfg.strategy.trend.range_threshold_pct / 100


# ============================================================
# 全局单例
# ============================================================

app_config = AppConfig()
cfg_helper = ConfigHelper(app_config)


# ============================================================
# 策略参数字典 — 兼容文档中的蛇形命名格式
# ============================================================

strategy_config_dict = {
    # 1. 大周期趋势判定
    "big_trend_timeframe": "4h",
    "trend_lookback_bars": 20,
    "ma_trend_period": 50,
    "breakout_threshold_pct": 0.4,
    "range_threshold_pct": 2.5,
    # 2. 支撑压力位计算
    "swing_lookback": 5,
    "price_tolerance_pct": 0.3,
    "max_levels_count": 4,
    "breakout_confirm_bars": 1,
    # 3. 小周期入场信号
    "entry_timeframe": "5m",
    "wick_body_ratio": 2.0,
    "engulf_cover_ratio": 1.0,
    "volume_lookback": 20,
    "volume_multiplier": 1.2,
    "signal_expire_bars": 1,
    # 4. 风控与仓位
    "stop_loss_buffer_pct": 0.15,
    "min_risk_reward_ratio": 1.8,
    "single_trade_risk_pct": 1.0,
    "trail_stop_trigger_pct": 1.0,
    # 5. 异常行情过滤
    "atr_lookback": 20,
    "atr_abnormal_multiplier": 2.0,
    "extreme_ban_bars": 4,
    # 6. 持仓策略
    "trail_activate_pct": 0.8,
    "trail_ratio": 1.0,
    "peak_drawdown_pct": 0.4,
}
