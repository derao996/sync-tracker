"""
基础测试 — 验证各模块正确性
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def test_config():
    """测试配置加载"""
    from src.config import app_config, strategy_config_dict
    assert app_config.symbol == "BTCUSDT"
    assert strategy_config_dict["trend_lookback_bars"] == 20
    assert strategy_config_dict["min_risk_reward_ratio"] == 1.8
    print("✅ 配置加载正常")


def test_swing_levels():
    """测试摆动高低点算法"""
    from src.data import DataManager
    from src.exchange import Kline

    dm = DataManager()
    # 构造模拟K线（上升趋势，但有自然波动）
    klines = []
    # 价格序列：有波动的上升趋势，便于识别摆动高低点
    prices = [
        50000, 50500, 50300, 50800, 51200, 50900,
        50600, 51000, 51500, 52000, 51700, 51400,
        51900, 52500, 53000, 52700, 52300, 52800,
        53400, 53800, 53500, 53100, 53600, 54000,
        54500, 55000, 54700, 54300, 54800, 55300
    ]
    for i, mid in enumerate(prices):
        h = mid + 300 + (i % 3) * 200
        l = mid - 300 - (i % 2) * 200
        klines.append(Kline(
            open_time=i * 3600000,
            open=mid - 100,
            high=h,
            low=l,
            close=mid + 100,
            volume=100.0 + (i % 5) * 50,
            close_time=(i + 1) * 3600000,
            quote_volume=0, trades=0,
            taker_buy_volume=0, taker_buy_quote_volume=0,
        ))

    supports, resistances = dm.calc_swing_levels(klines, lookback=3)
    assert len(supports) > 0 or len(resistances) > 0, "未识别到支撑压力位"
    print(f"✅ 摆动高低点: 支撑{len(supports)}个 压力{len(resistances)}个")


def test_candle_patterns():
    """测试K线形态识别"""
    from src.data import DataManager
    from src.exchange import Kline

    dm = DataManager()

    # 锤子线：下影极长，上影极短，收盘接近最高点
    hammer = Kline(
        open_time=0, open=50000, high=50003, low=49500, close=50003,
        volume=200, close_time=1, quote_volume=0, trades=0,
        taker_buy_volume=0, taker_buy_quote_volume=0,
    )
    assert dm.is_hammer(hammer, 2.0), "锤子线未识别"

    # 流星线：上影极长，下影极短，收盘接近最低点
    star = Kline(
        open_time=0, open=50000, high=50500, low=49997, close=49997,
        volume=200, close_time=1, quote_volume=0, trades=0,
        taker_buy_volume=0, taker_buy_quote_volume=0,
    )
    assert dm.is_shooting_star(star, 2.0), "流星线未识别"

    print("✅ K线形态识别正常")


def test_position_tracker():
    """测试持仓追踪逻辑"""
    from src.strategy_position import LongPosition, ShortPosition

    # 做多持仓
    long_pos = LongPosition(entry_price=50000, signal_kline_low=49800)
    # 初始止损: 49800 * 0.9985 = 49725.3
    expected_stop = 49800 * 0.9985
    assert abs(long_pos.initial_stop - expected_stop) < 1.0

    # 模拟价格上涨触发激活
    state = long_pos.update(50500)  # +1%，应触发激活
    assert long_pos.is_activated, "追踪未激活"
    assert long_pos.trail_stop >= 50000, "激活后追踪止损应≥入场价"

    # 做空持仓
    short_pos = ShortPosition(entry_price=50000, signal_kline_high=50200)
    expected_stop = 50200 * 1.0015
    assert abs(short_pos.initial_stop - expected_stop) < 1.0

    state = short_pos.update(49500)  # +1%，应触发激活
    assert short_pos.is_activated, "空单追踪未激活"
    assert short_pos.trail_stop <= 50000, "空单追踪止损应≤入场价"

    print("✅ 持仓追踪逻辑正常")


def test_risk_manager():
    """测试仓位计算"""
    from src.risk_manager import RiskManager
    from src.strategy_entry import TradeSignal, SignalType
    from src.exchange import Kline
    from src.strategy_entry import BigTrend

    # 需要重置账户资金以确保可预测
    import src.risk_manager as rm_module
    import src.config as cfg_module
    cfg_module.app_config.account_capital = 1000.0
    rm_module.risk_manager = RiskManager()
    rm = rm_module.risk_manager

    kline = Kline(
        open_time=0, open=50000, high=50100, low=49800, close=50050,
        volume=100, close_time=1, quote_volume=0, trades=0,
        taker_buy_volume=0, taker_buy_quote_volume=0,
    )

    signal = TradeSignal(
        signal_type=SignalType.OPEN_LONG,
        big_trend=BigTrend.LONG,
        entry_price=50000,
        signal_kline=kline,
        stop_loss=49850,
        take_profit=50300,
        risk_reward=2.0,
        reason="test",
        timestamp=0,
    )

    ps = rm.calculate_position_size(signal, 50000)
    # 风险距离 = 50000 - 49850 = 150
    # 最大亏损 = 1000 * 1% = 10
    # 数量 = 10 / 150 = 0.0666...
    assert ps.quantity > 0, "仓位计算为0"
    assert ps.max_loss <= 10.01, f"最大亏损超限: {ps.max_loss}"
    print(f"✅ 仓位计算: {ps.quantity:.4f}张 最大亏损{ps.max_loss:.2f}USDT")


if __name__ == "__main__":
    print("=" * 50)
    print("BTC 交易系统 — 基础测试")
    print("=" * 50)

    test_config()
    test_swing_levels()
    test_candle_patterns()
    test_position_tracker()
    test_risk_manager()

    print("\n" + "=" * 50)
    print("✅ 全部测试通过！")
    print("=" * 50)
