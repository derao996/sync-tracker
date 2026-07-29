"""
真实行情引擎模拟 — 从 Gate.io 公开 API 拉取 K 线，跑真实策略引擎
运行: python simulate_live.py
输出: results_live.json（与 simulate.py 同 schema，可直接回放面板）
"""
import sys
import os
import json
import asyncio
from datetime import datetime, timezone, timedelta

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
SYMBOL = "BTC_USDT"
REST = "https://api.gateio.ws/api/v4"
INTERVAL_MAP = {"4h": 14400, "1h": 3600, "5m": 300}
H4_BARS = 120
M5_LIMIT = 2000   # Gate.io 上限更大
H1_LIMIT = 600


def _gateio_to_kline(raw: dict, interval: str) -> Kline:
    """Gate.io futures K线 → 内部 Kline dataclass"""
    sec = int(raw["t"])
    return Kline(
        open_time=sec * 1000,
        open=float(raw["o"]),
        high=float(raw["h"]),
        low=float(raw["l"]),
        close=float(raw["c"]),
        volume=float(raw["v"]),
        close_time=(sec + INTERVAL_MAP[interval]) * 1000,
        quote_volume=float(raw.get("sum", 0)),
        trades=0,
        taker_buy_volume=0,
        taker_buy_quote_volume=0,
    )


# ============================================================
# 1. 行情获取
# ============================================================

async def _fetch_klines(session: aiohttp.ClientSession, interval: str, limit: int,
                         end_time: int = None) -> list[Kline]:
    """从 Gate.io 拉取合约 K 线（公开接口，无需 API Key）"""
    url = f"{REST}/futures/usdt/candlesticks"
    params = {"contract": SYMBOL, "interval": interval, "limit": limit}
    if end_time:
        params["to"] = end_time

    for attempt in range(3):
        try:
            async with session.get(url, params=params, timeout=20) as resp:
                data = await resp.json()
                if isinstance(data, list) and len(data) > 0:
                    return [_gateio_to_kline(k, interval) for k in data]
                print(f"  ⚠  Gate.io 返回异常: {data}")
                if attempt < 2:
                    await asyncio.sleep(1.5)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            print(f"  ⚠  请求失败 (尝试 {attempt+1}/3): {e}")
            if attempt < 2:
                await asyncio.sleep(2)
    return []


async def fetch_all():
    """拉取 4H → 5min → 1H K 线"""
    print(f"\n📡 Gate.io 合约公开API — 拉取 {SYMBOL} 行情...\n")

    async with aiohttp.ClientSession() as session:
        # 1) 4H K线
        print(f"  ├ 拉取 4H K线 ×{H4_BARS} ...")
        k4h = await _fetch_klines(session, "4h", H4_BARS)
        if not k4h:
            print("  ❌ 4H 数据为空")
            return None, None, None
        print(f"  │  ✓ 获取 {len(k4h)} 根  "
              f"({datetime.fromtimestamp(k4h[0].open_time/1000,tz=CST).strftime('%m-%d %H:%M')} ~ "
              f"{datetime.fromtimestamp(k4h[-1].close_time/1000,tz=CST).strftime('%m-%d %H:%M')})")

        # 2) 5min K线 — 滚动拉取
        total_needed = len(k4h) * 48
        end_time = int(k4h[-1].close_time / 1000) + 1
        print(f"  ├ 拉取 5min K线 (需 {total_needed} 根) ...")
        parts = []
        fetched = 0
        max_batches = (total_needed // M5_LIMIT) + 3
        for batch in range(max_batches):
            part = await _fetch_klines(session, "5m", M5_LIMIT, end_time=end_time)
            if not part:
                break
            parts.insert(0, part)
            fetched += len(part)
            end_time = int(part[0].open_time / 1000) - 1
            if fetched >= total_needed + 100:
                break
            if batch % 3 == 2:
                print(f"  │  ├ 已拉取 {fetched} 根 ...")
        k5m_all = []
        for p in parts:
            k5m_all.extend(p)
        start_t = k4h[0].open_time
        end_t = k4h[-1].close_time
        k5m = [k for k in k5m_all if start_t <= k.open_time <= end_t]
        k5m.sort(key=lambda x: x.open_time)
        print(f"  │  ✓ 获取 {len(k5m)} 根有效 5min K线  "
              f"({datetime.fromtimestamp(k5m[0].open_time/1000,tz=CST).strftime('%m-%d %H:%M')} ~ "
              f"{datetime.fromtimestamp(k5m[-1].close_time/1000,tz=CST).strftime('%m-%d %H:%M')})")

        # 3) 1H K线
        print(f"  ├ 拉取 1H K线 ...")
        k1h_raw = await _fetch_klines(session, "1h", H1_LIMIT, end_time=int(end_t / 1000) + 1)
        k1h = [k for k in k1h_raw if k.open_time >= start_t]
        k1h.sort(key=lambda x: x.open_time)
        print(f"  └  ✓ 获取 {len(k1h)} 根有效 1H K线\n")

    return k4h, k5m, k1h


# ============================================================
# 2. 引擎主循环（与 simulate.py 完全一致）
# ============================================================

async def run():
    k4h, k5m, k1h = await fetch_all()
    if not k5m or len(k5m) < 20:
        print("❌ 行情数据不足，无法运行模拟")
        return

    n = len(k5m)
    entry = EntryStrategy()
    risk = RiskManager()
    pos_mgr = PositionManager()
    dm = DataManager

    equity = app_config.account_capital
    trades = []
    timeline = []
    position = None
    last_trend = "RANGE"
    equity_curve = []

    print(f"🚀 模拟启动 | {n} 根 5min K线 | 初始 {equity:.0f} USDT")
    print("-" * 64)

    for i in range(n):
        cur = k5m[i]
        i4h = 0
        for j in range(len(k4h)):
            if k4h[j].open_time <= cur.open_time:
                i4h = j

        win_4h = k4h[: i4h + 1]
        win_5m = k5m[: i + 1]
        win_1h = [k for k in k1h if k.open_time <= cur.open_time]

        md = MarketData(
            symbol=SYMBOL,
            timestamp=cur.close_time,
            current_price=cur.close,
            klines_4h=win_4h,
            klines_1h=win_1h,
            klines_5m=win_5m,
        )
        md.support_levels, md.resistance_levels = dm.calc_swing_levels(win_4h)
        md.ma50_4h = dm.calc_ma([k.close for k in win_4h], 50)
        md.ma50_1h = dm.calc_ma([k.close for k in win_1h], 50) if win_1h else 0
        md.atr_5m = dm.calc_atr(win_5m[-30:], 14)
        md.atr_5m_mean = dm.calc_atr_mean(win_5m[-40:], 20) if len(win_5m) >= 40 else md.atr_5m

        snap = {
            "i": i,
            "t": datetime.fromtimestamp(cur.close_time / 1000, tz=CST).isoformat(),
            "price": round(cur.close, 1),
            "trend": last_trend,
            "has_pos": bool(position),
        }

        if position:
            state = pos_mgr.update(cur.close)
            snap.update({
                "dir": position["dir"],
                "entry": position["entry"],
                "initial_stop": position["initial_stop"],
                "trail": round(state.trail_stop, 1),
                "peak": round(state.peak_price, 1),
                "tp": position["tp"],
                "pnl": round(state.float_pnl_pct, 3),
                "activated": state.is_activated,
            })
            if state.status == PositionStatus.CLOSED:
                reason = state.close_reason.value
                if position["dir"] == "LONG":
                    pnl = (cur.close - position["entry"]) * position["qty"]
                else:
                    pnl = (position["entry"] - cur.close) * position["qty"]
                equity += pnl
                trades.append({
                    "entry_t": position["entry_t"],
                    "exit_t": snap["t"],
                    "dir": position["dir"],
                    "entry": position["entry"],
                    "exit": round(cur.close, 1),
                    "initial_stop": position["initial_stop"],
                    "tp": position["tp"],
                    "qty": position["qty"],
                    "pnl": round(pnl, 2),
                    "pnl_pct": round(state.float_pnl_pct, 3),
                    "reason": reason,
                    "bars": i - position["entry_index"],
                })
                snap["event"] = f"CLOSE:{reason}"
                snap["trade_pnl"] = round(pnl, 2)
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
                        "dir": direction,
                        "entry": signal.entry_price,
                        "entry_t": snap["t"],
                        "initial_stop": signal.stop_loss,
                        "tp": signal.take_profit,
                        "qty": ps.quantity,
                        "entry_index": i,
                    }
                    snap.update({
                        "dir": direction,
                        "entry": signal.entry_price,
                        "initial_stop": signal.stop_loss,
                        "tp": signal.take_profit,
                        "pnl": 0.0,
                        "activated": False,
                    })
                    snap["event"] = "OPEN"
                    snap["signal_reason"] = signal.reason

        timeline.append(snap)
        if i % 48 == 0:
            equity_curve.append({"i": i, "equity": round(equity, 2)})

    # ---- 统计 ----
    total = len(trades)
    wins = sum(1 for t in trades if t["pnl"] > 0)
    losses = sum(1 for t in trades if t["pnl"] <= 0)
    gross_profit = sum(t["pnl"] for t in trades if t["pnl"] > 0)
    gross_loss = abs(sum(t["pnl"] for t in trades if t["pnl"] < 0))
    max_dd = 0.0
    pe = app_config.account_capital
    pk = pe
    for eq in [app_config.account_capital] + [e["equity"] for e in equity_curve]:
        pk = max(pk, eq)
        if pk > 0:
            max_dd = max(max_dd, (pk - eq) / pk * 100)

    reasons = {}
    for t in trades:
        reasons[t["reason"]] = reasons.get(t["reason"], 0) + 1

    stats = {
        "total_trades": total,
        "wins": wins,
        "losses": losses,
        "win_rate": round(wins / total * 100, 1) if total else 0,
        "total_pnl": round(equity - app_config.account_capital, 2),
        "total_pnl_pct": round((equity - app_config.account_capital)
                               / app_config.account_capital * 100, 2),
        "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss else 999.99,
        "max_drawdown_pct": round(max_dd, 2),
        "close_reasons": reasons,
        "final_equity": round(equity, 2),
        "bars_total": n,
    }

    result = {
        "meta": {
            "symbol": SYMBOL,
            "capital": app_config.account_capital,
            "source": "gateio_live",
            "k4h_start": datetime.fromtimestamp(k4h[0].open_time / 1000, tz=CST).isoformat(),
            "k4h_end": datetime.fromtimestamp(k4h[-1].close_time / 1000, tz=CST).isoformat(),
            "strategy_params": {
                "stop_loss_buffer_pct": app_config.strategy.risk.stop_loss_buffer_pct,
                "min_risk_reward_ratio": app_config.strategy.risk.min_risk_reward_ratio,
                "single_trade_risk_pct": app_config.strategy.risk.single_trade_risk_pct,
                "trail_activate_pct": app_config.strategy.position.trail_activate_pct,
                "peak_drawdown_pct": app_config.strategy.position.peak_drawdown_pct,
            },
        },
        "k4h": [[k.open, k.high, k.low, k.close] for k in k4h],
        "stats": stats,
        "trades": trades,
        "timeline": timeline,
        "equity_curve": equity_curve,
    }
    return result


# ============================================================
# 3. 入口
# ============================================================

def main():
    from loguru import logger
    logger.remove()
    logger.add(sys.stderr, level="WARNING")

    out = asyncio.run(run())
    if out is None:
        return

    name = "results_live.json"
    with open(os.path.join(ROOT, name), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)

    s = out["stats"]
    m = out["meta"]
    print("=" * 64)
    print("📊 Gate.io 真实行情引擎模拟报告")
    print("=" * 64)
    print(f"  数据来源    : Gate.io 合约公开 API")
    print(f"  标的        : {m['symbol']}")
    print(f"  时间区间    : {m['k4h_start'][:10]} ~ {m['k4h_end'][:10]}")
    print(f"  初始资金    : {m['capital']:.0f} USDT")
    print(f"  5min K线总数: {s['bars_total']} 根")
    print("-" * 64)
    print(f"  总交易次数  : {s['total_trades']}")
    print(f"  盈利 / 亏损 : {s['wins']} / {s['losses']}")
    print(f"  胜率        : {s['win_rate']}%")
    print(f"  总盈亏      : {s['total_pnl']:+.2f} USDT ({s['total_pnl_pct']:+.2f}%)")
    print(f"  盈亏比      : {s['profit_factor']}")
    print(f"  最大回撤    : {s['max_drawdown_pct']}%")
    print(f"  期末资金    : {s['final_equity']:.2f} USDT")
    print("-" * 64)
    print("  平仓原因分布:")
    for r, c in s["close_reasons"].items():
        print(f"    {r}: {c} 次")
    print("-" * 64)
    if out["trades"]:
        print("  交易明细:")
        for t in out["trades"]:
            emoji = "🟢" if t["pnl"] > 0 else "🔴"
            print(f"    {emoji} {t['dir']:5} | 入场 {t['entry']:.1f} → 平仓 {t['exit']:.1f} "
                  f"| {t['pnl']:+.2f} USDT | {t['reason']} | 持仓 {t['bars']} 根")
    print("=" * 64)
    print(f"✅ 结果已导出: {name}")
    print("=" * 64 + "\n")
    print("💡 面板加载: 点击顶栏「📂 加载JSON」→ 选择 btc-trader/results_live.json")


if __name__ == "__main__":
    main()
