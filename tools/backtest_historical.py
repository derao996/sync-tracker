"""
历史行情全面回测 — Gate.io 真实数据 × 多窗口 × 多参数组合
运行: python backtest_historical.py
输出: backtest_results.json（每窗口/每参数明细 + 汇总报告）
"""
import sys
import os
import json
import asyncio
from datetime import datetime, timezone, timedelta
from dataclasses import dataclass, field

import aiohttp

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.exchange import Kline
from src.data import DataManager, MarketData
from src.strategy_entry import EntryStrategy, BigTrend, SignalType
from src.strategy_position import PositionManager, PositionStatus
from src.risk_manager import RiskManager
from src.config import app_config

CST = timezone(timedelta(hours=8))

# ── Gate.io API ──
REST = "https://api.gateio.ws/api/v4"
SYMBOL = "BTC_USDT"
INTERVAL_SEC = {"4h": 14400, "1h": 3600, "5m": 300}

# ── 回测范围 ──
TOTAL_DAYS = 120         # 拉取总天数（回溯到 4 月初）
WINDOW_DAYS = 20         # 每个测试窗口天数
STEP_DAYS = 10           # 窗口滑动步长
H4_BARS = (TOTAL_DAYS * 6) + 50
M5_LIMIT = 2000          # 单次拉取上限（~7天）
H1_LIMIT = 2000
M5_PER_CHUNK = 2000      # 每次拉取 2000 根（~7天）


# ============================================================
# 参数组合
# ============================================================

PARAM_SETS = [
    {
        "name": "默认(0.15%/1.8RR/2.0ATR)",
        "stop_loss_buffer_pct": 0.15,
        "min_risk_reward_ratio": 1.8,
        "atr_abnormal_multiplier": 2.0,
        "single_trade_risk_pct": 1.0,
        "trail_activate_pct": 0.8,
        "peak_drawdown_pct": 0.4,
    },
    {
        "name": "宽松止损(0.25%/1.5RR)",
        "stop_loss_buffer_pct": 0.25,
        "min_risk_reward_ratio": 1.5,
        "atr_abnormal_multiplier": 2.0,
        "single_trade_risk_pct": 1.0,
        "trail_activate_pct": 0.8,
        "peak_drawdown_pct": 0.4,
    },
    {
        "name": "高盈亏比(0.15%/2.5RR)",
        "stop_loss_buffer_pct": 0.15,
        "min_risk_reward_ratio": 2.5,
        "atr_abnormal_multiplier": 2.0,
        "single_trade_risk_pct": 1.0,
        "trail_activate_pct": 0.8,
        "peak_drawdown_pct": 0.4,
    },
    {
        "name": "低过滤(0.15%/1.8RR/4.0ATR)",
        "stop_loss_buffer_pct": 0.15,
        "min_risk_reward_ratio": 1.8,
        "atr_abnormal_multiplier": 4.0,
        "single_trade_risk_pct": 1.0,
        "trail_activate_pct": 0.8,
        "peak_drawdown_pct": 0.4,
    },
]


@dataclass
class WindowResult:
    window_idx: int
    param_name: str
    start_date: str
    end_date: str
    bars_total: int
    total_trades: int
    wins: int
    losses: int
    win_rate: float
    total_pnl: float
    total_pnl_pct: float
    profit_factor: float
    max_drawdown_pct: float
    final_equity: float
    long_trades: int = 0
    short_trades: int = 0
    close_reasons: dict = field(default_factory=dict)
    trades_detail: list = field(default_factory=list)


# ============================================================
# 数据获取
# ============================================================

def _gateio_to_kline(raw: dict, interval: str) -> Kline:
    sec = int(raw["t"])
    return Kline(
        open_time=sec * 1000,
        open=float(raw["o"]),
        high=float(raw["h"]),
        low=float(raw["l"]),
        close=float(raw["c"]),
        volume=float(raw["v"]),
        close_time=(sec + INTERVAL_SEC[interval]) * 1000,
        quote_volume=float(raw.get("sum", 0)),
        trades=0, taker_buy_volume=0, taker_buy_quote_volume=0,
    )


async def _fetch(session: aiohttp.ClientSession, interval: str, limit: int,
                 from_time: int = None, end_time: int = None) -> list[Kline]:
    url = f"{REST}/futures/usdt/candlesticks"
    params = {"contract": SYMBOL, "interval": interval, "limit": limit}
    if from_time:
        params["from"] = from_time
    if end_time:
        params["to"] = end_time
    for _ in range(3):
        try:
            async with session.get(url, params=params, timeout=30) as resp:
                data = await resp.json()
                if isinstance(data, list) and len(data) > 0:
                    return [_gateio_to_kline(k, interval) for k in data]
                await asyncio.sleep(1)
        except Exception:
            await asyncio.sleep(2)
    return []


async def fetch_all_history():
    """滚动拉取 5min K 线回溯到 4 月"""
    # 计算起始时间戳：TOTAL_DAYS 天前
    cutoff = int((datetime.now(CST) - timedelta(days=TOTAL_DAYS)).timestamp())

    async with aiohttp.ClientSession() as s:
        # 1) 4H + 1H 一次拉够
        print(f"\n📡 Gate.io — 回溯到 {datetime.fromtimestamp(cutoff,tz=CST).strftime('%Y-%m-%d')} ...\n")
        print(f"  ├ 拉取 4H K线 ...")
        k4h = await _fetch(s, "4h", H4_BARS, from_time=cutoff)
        if not k4h:
            print("  ❌ 无数据"); return None, None, None
        print(f"  │  ✓ {len(k4h)} 根  "
              f"({datetime.fromtimestamp(k4h[0].open_time/1000,tz=CST).strftime('%m-%d')} ~ "
              f"{datetime.fromtimestamp(k4h[-1].close_time/1000,tz=CST).strftime('%m-%d')})")

        # 2) 5min — 分块滚动拉取
        chunk_s = M5_PER_CHUNK * 300  # 2000根 × 300秒 ≈ 7天秒数
        needed = len(k4h) * 48
        print(f"  ├ 拉取 5min K线 (需 ~{needed} 根，分块拉取) ...")
        k5m_all = []
        batch_t = int(k4h[-1].close_time / 1000) + 1  # 从最新往旧拉
        batch_no = 0
        while batch_t > cutoff and len(k5m_all) < needed + 500:
            batch_no += 1
            part = await _fetch(s, "5m", M5_PER_CHUNK, end_time=batch_t)
            if not part or len(part) == 0:
                break
            k5m_all = part + k5m_all  # 旧数据插前面
            batch_t = int(part[0].open_time / 1000) - 1
            if batch_no % 5 == 0:
                print(f"  │  ├ {batch_no} 批 / {len(k5m_all)} 根 → "
                      f"已到 {datetime.fromtimestamp(batch_t,tz=CST).strftime('%m-%d %H:%M')}")
        # 对齐到 4H 区间
        st, ed = k4h[0].open_time, k4h[-1].close_time
        k5m = [k for k in k5m_all if st <= k.open_time <= ed]
        print(f"  │  ✓ {len(k5m)} 根有效 5min  "
              f"({datetime.fromtimestamp(k5m[0].open_time/1000,tz=CST).strftime('%m-%d')} ~ "
              f"{datetime.fromtimestamp(k5m[-1].close_time/1000,tz=CST).strftime('%m-%d')})")

        # 3) 1H
        print(f"  ├ 拉取 1H K线 ...")
        k1h_raw = await _fetch(s, "1h", H1_LIMIT, end_time=int(ed / 1000) + 1)
        k1h = [k for k in k1h_raw if k.open_time >= st]
        print(f"  └  ✓ {len(k1h)} 根有效 1H\n")

    return k4h, k5m, k1h


# ============================================================
# 单窗口引擎（函数化，无日志输出）
# ============================================================

def _apply_params(params_dict):
    """临时覆盖 app_config 策略参数"""
    cfg = app_config.strategy
    cfg.risk.stop_loss_buffer_pct = params_dict["stop_loss_buffer_pct"]
    cfg.risk.min_risk_reward_ratio = params_dict["min_risk_reward_ratio"]
    cfg.trend.atr_abnormal_multiplier = params_dict["atr_abnormal_multiplier"]
    cfg.risk.single_trade_risk_pct = params_dict["single_trade_risk_pct"]
    cfg.position.trail_activate_pct = params_dict["trail_activate_pct"]
    cfg.position.peak_drawdown_pct = params_dict["peak_drawdown_pct"]


async def run_window(k4h_window, k5m_window, k1h_window, param_set) -> WindowResult:
    """对一段 K 线窗口跑完整引擎，返回结果"""
    _apply_params(param_set)

    k4h = k4h_window
    k5m = k5m_window
    k1h = k1h_window

    entry = EntryStrategy()
    risk = RiskManager()
    pos_mgr = PositionManager()
    dm = DataManager

    equity = app_config.account_capital
    trades = []
    position = None
    last_trend = "RANGE"
    equity_curve = []

    for i, cur in enumerate(k5m):
        i4h = 0
        for j in range(len(k4h)):
            if k4h[j].open_time <= cur.open_time:
                i4h = j
        win_4h = k4h[: i4h + 1]
        win_5m = k5m[: i + 1]
        win_1h = [k for k in k1h if k.open_time <= cur.open_time]

        md = MarketData(
            symbol=SYMBOL, timestamp=cur.close_time, current_price=cur.close,
            klines_4h=win_4h, klines_1h=win_1h, klines_5m=win_5m,
        )
        md.support_levels, md.resistance_levels = dm.calc_swing_levels(win_4h)
        md.ma50_4h = dm.calc_ma([k.close for k in win_4h], 50)
        md.ma50_1h = dm.calc_ma([k.close for k in win_1h], 50) if win_1h else 0
        md.atr_5m = dm.calc_atr(win_5m[-30:], 14)
        md.atr_5m_mean = dm.calc_atr_mean(win_5m[-40:], 20) if len(win_5m) >= 40 else md.atr_5m

        if position:
            state = pos_mgr.update(cur.close)
            if state.status == PositionStatus.CLOSED:
                reason = state.close_reason.value
                if position["dir"] == "LONG":
                    pnl = (cur.close - position["entry"]) * position["qty"]
                else:
                    pnl = (position["entry"] - cur.close) * position["qty"]
                equity += pnl
                trades.append(dict(
                    dir=position["dir"], entry=position["entry"],
                    exit=round(cur.close, 1), pnl=round(pnl, 2),
                    pnl_pct=round(state.float_pnl_pct, 3),
                    reason=reason, bars=i - position["entry_index"],
                ))
                position = None
                pos_mgr.close()
        else:
            signal = await entry.evaluate(md)
            if signal:
                last_trend = signal.big_trend.value
                ps = risk.calculate_position_size(signal, signal.entry_price)
                if ps.quantity > 0:
                    if signal.signal_type == SignalType.OPEN_LONG:
                        pos_mgr.open_long(signal.entry_price, signal.signal_kline.low)
                        direction = "LONG"
                    else:
                        pos_mgr.open_short(signal.entry_price, signal.signal_kline.high)
                        direction = "SHORT"
                    position = {
                        "dir": direction, "entry": signal.entry_price,
                        "qty": ps.quantity, "entry_index": i,
                    }
        if i % 48 == 0:
            equity_curve.append({"i": i, "equity": round(equity, 2)})

    # 统计
    total = len(trades)
    wins = sum(1 for t in trades if t["pnl"] > 0)
    losses = sum(1 for t in trades if t["pnl"] <= 0)
    gp = sum(t["pnl"] for t in trades if t["pnl"] > 0)
    gl = abs(sum(t["pnl"] for t in trades if t["pnl"] < 0))
    dd = 0.0
    pe_val = app_config.account_capital
    pk_val = pe_val
    for eq in [app_config.account_capital] + [e["equity"] for e in equity_curve]:
        pk_val = max(pk_val, eq)
        if pk_val > 0:
            dd = max(dd, (pk_val - eq) / pk_val * 100)

    reasons = {}
    for t in trades:
        reasons[t["reason"]] = reasons.get(t["reason"], 0) + 1

    longs = sum(1 for t in trades if t["dir"] == "LONG")
    shorts = sum(1 for t in trades if t["dir"] == "SHORT")

    return WindowResult(
        window_idx=0, param_name=param_set["name"],
        start_date=datetime.fromtimestamp(k5m[0].open_time / 1000, tz=CST).strftime("%Y-%m-%d"),
        end_date=datetime.fromtimestamp(k5m[-1].close_time / 1000, tz=CST).strftime("%Y-%m-%d"),
        bars_total=len(k5m),
        total_trades=total, wins=wins, losses=losses,
        win_rate=round(wins / total * 100, 1) if total else 0,
        total_pnl=round(equity - app_config.account_capital, 2),
        total_pnl_pct=round((equity - app_config.account_capital) / app_config.account_capital * 100, 2),
        profit_factor=round(gp / gl, 2) if gl else 999,
        max_drawdown_pct=round(dd, 2),
        final_equity=round(equity, 2),
        long_trades=longs, short_trades=shorts,
        close_reasons=reasons, trades_detail=trades,
    )


# ============================================================
# 主流程
# ============================================================

async def main():
    # 1) 拉取全量数据
    k4h, k5m, k1h = await fetch_all_history()
    if not k5m or len(k5m) < 1000:
        print("❌ 数据不足"); return

    # 2) 切分窗口
    from loguru import logger
    logger.remove()

    m5_per_day = 288  # 24h * 12
    window_bars = WINDOW_DAYS * m5_per_day
    step_bars = STEP_DAYS * m5_per_day
    total_bars = len(k5m)

    windows_5m = []
    windows_4h = []
    windows_1h = []
    for start in range(0, total_bars - window_bars, step_bars):
        end = start + window_bars
        windows_5m.append(k5m[start:end])
        # 对应 4H 区间
        t0, t1 = k5m[start].open_time, k5m[end - 1].close_time
        w4h = [k for k in k4h if t0 <= k.open_time <= t1]
        windows_4h.append(w4h)
        w1h = [k for k in k1h if t0 <= k.open_time <= t1]
        windows_1h.append(w1h)

    print(f"📊 回测计划: {len(windows_5m)} 个窗口 × {len(PARAM_SETS)} 组参数 = {len(windows_5m) * len(PARAM_SETS)} 次运行")
    print("-" * 64)

    all_results: list[WindowResult] = []

    for wi, (w5m, w4h, w1h) in enumerate(zip(windows_5m, windows_4h, windows_1h)):
        for pi, ps in enumerate(PARAM_SETS):
            r = await run_window(w4h, w5m, w1h, ps)
            r.window_idx = wi + 1
            all_results.append(r)
            print(f"  W{wi+1:02d} [{ps['name'][:12]}] "
                  f"{r.start_date}~{r.end_date} | "
                  f"{r.total_trades}笔 | 胜率{r.win_rate}% | "
                  f"{r.total_pnl_pct:+.2f}% | "
                  f"多{r.long_trades}空{r.short_trades} | {r.close_reasons}")

    # 3) 汇总
    print("\n" + "=" * 64)
    print("📊 汇总报告")
    print("=" * 64)

    # 按参数汇总
    for ps in PARAM_SETS:
        subset = [r for r in all_results if r.param_name == ps["name"]]
        if not subset:
            continue
        total_t = sum(r.total_trades for r in subset)
        avg_wr = sum(r.win_rate for r in subset) / len(subset) if subset else 0
        total_pnl_pct = sum(r.total_pnl_pct for r in subset)
        avg_trades = total_t / len(subset)
        print(f"\n  [{ps['name']}]")
        print(f"    窗口数: {len(subset)} | 总交易: {total_t} | 窗口均: {avg_trades:.1f}笔")
        print(f"    平均胜率: {avg_wr:.1f}% | 累计盈亏: {total_pnl_pct:+.2f}%")
        print(f"    各窗口盈亏: {' | '.join(f'{r.total_pnl_pct:+.1f}%' for r in subset)}")

    # 找出最佳单窗口
    best = max(all_results, key=lambda r: r.total_pnl_pct)
    print(f"\n🏆 最佳窗口: W{best.window_idx} [{best.param_name}] {best.total_pnl_pct:+.2f}% "
          f"({best.total_trades}笔, 胜率{best.win_rate}%)")

    # 4) 导出
    export = {
        "meta": {"symbol": SYMBOL, "source": "gateio_historical",
                 "total_days": TOTAL_DAYS, "window_days": WINDOW_DAYS,
                 "step_days": STEP_DAYS, "windows": len(windows_5m),
                 "param_sets": [p["name"] for p in PARAM_SETS]},
        "results": [{
            "window": r.window_idx, "param": r.param_name,
            "start": r.start_date, "end": r.end_date,
            "bars": r.bars_total, "trades": r.total_trades,
            "wins": r.wins, "losses": r.losses,
            "win_rate": r.win_rate, "total_pnl_pct": r.total_pnl_pct,
            "total_pnl": r.total_pnl, "profit_factor": r.profit_factor,
            "max_dd": r.max_drawdown_pct, "final_equity": r.final_equity,
            "longs": r.long_trades, "shorts": r.short_trades,
            "close_reasons": r.close_reasons,
            "trades": r.trades_detail,
        } for r in all_results],
    }
    fname = "backtest_results.json"
    with open(os.path.join(ROOT, fname), "w", encoding="utf-8") as f:
        json.dump(export, f, ensure_ascii=False, indent=2)
    print(f"\n✅ 完整结果已导出: {fname}")


if __name__ == "__main__":
    asyncio.run(main())
