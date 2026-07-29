"""
宏观趋势回测 — 4H 趋势判断 + 1H 确认，跨全年数据
跳过 5min 精细入场，纯评估策略方向准确性
运行: python backtest_trend.py
输出: backtest_trend.json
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
from src.data import DataManager
from src.strategy_entry import EntryStrategy, BigTrend
from src.config import app_config
from data_cache import merge_klines, cache_info

CST = timezone(timedelta(hours=8))
SYMBOL = "BTC_USDT"
REST = "https://api.gateio.ws/api/v4"
INTERVAL_SEC = {"4h": 14400, "1h": 3600}
TOTAL_DAYS = 365
H4_LIMIT = 2000
H1_LIMIT = 4000


def _gateio_to_kline(raw: dict, interval: str) -> Kline:
    sec = int(raw["t"])
    return Kline(open_time=sec * 1000, open=float(raw["o"]),
                 high=float(raw["h"]), low=float(raw["l"]),
                 close=float(raw["c"]), volume=float(raw["v"]),
                 close_time=(sec + INTERVAL_SEC[interval]) * 1000,
                 quote_volume=float(raw.get("sum", 0)),
                 trades=0, taker_buy_volume=0, taker_buy_quote_volume=0)


async def _fetch(session, interval: str, limit: int,
                 from_time: int = None, end_time: int = None) -> list[Kline]:
    url = f"{REST}/futures/usdt/candlesticks"
    params = {"contract": SYMBOL, "interval": interval, "limit": limit}
    if from_time: params["from"] = from_time
    if end_time: params["to"] = end_time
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


@dataclass
class TrendPeriod:
    """一个连续趋势周期"""
    start_date: str
    end_date: str
    trend: str          # LONG / SHORT / RANGE
    bars: int           # 持续多少根 4H
    start_price: float
    end_price: float
    pct_change: float = 0.0
    direction_correct: bool = True   # 趋势方向 vs 实际价差是否一致
    entries_triggered: int = 0       # 此周期内触发了多少入场


@dataclass
class TrendSummary:
    total_periods: int
    long_periods: int
    short_periods: int
    range_periods: int
    long_correct: int     # LONG判断正确次数
    short_correct: int    # SHORT判断正确次数
    direction_accuracy: float   # 方向正确率
    avg_period_bars: float
    periods: list = field(default_factory=list)


async def main():
    cutoff = int((datetime.now(CST) - timedelta(days=TOTAL_DAYS)).timestamp())
    print(f"\n📡 Gate.io 趋势回测 — 目标回溯到 {datetime.fromtimestamp(cutoff,tz=CST).strftime('%Y-%m-%d')}")

    async with aiohttp.ClientSession() as s:
        # 拉取 4H + 1H
        print("  ├ 拉取 4H K线 (最大 2000 根) ...")
        k4h = await _fetch(s, "4h", H4_LIMIT)
        if not k4h:
            print("  ❌ 无数据"); return
        print(f"  │  ✓ {len(k4h)} 根  "
              f"({datetime.fromtimestamp(k4h[0].open_time/1000,tz=CST).strftime('%Y-%m-%d')} ~ "
              f"{datetime.fromtimestamp(k4h[-1].close_time/1000,tz=CST).strftime('%Y-%m-%d')})")

        print("  ├ 拉取 1H K线 ...")
        k1h_raw = await _fetch(s, "1h", H1_LIMIT,
                               end_time=int(k4h[-1].close_time / 1000) + 1)
        k1h = [k for k in k1h_raw if k.open_time >= k4h[0].open_time]
        print(f"  └  ✓ {len(k1h)} 根有效 1H\n")

    window_days = 20
    k4h_sorted = sorted(k4h, key=lambda x: x.open_time)
    bars_per_window = window_days * 6
    window_count = len(k4h_sorted) // bars_per_window
    print(f"   窗口: 20 天 × {window_count} 个窗口\n")

    # ── 缓存到本地 ──
    from src.exchange import Kline as KlineClass
    print("📦 更新本地缓存 ...")
    cache_4h = merge_klines(SYMBOL, "4h", INTERVAL_SEC["4h"], k4h, KlineClass)
    cache_1h = merge_klines(SYMBOL, "1h", INTERVAL_SEC["1h"], k1h, KlineClass)
    info4 = cache_info(SYMBOL, "4h")
    info1 = cache_info(SYMBOL, "1h")
    print(f"   4H 缓存: {info4.get('total_bars', 0)} 根 / {len(info4.get('months', []))} 个月")
    print(f"   1H 缓存: {info1.get('total_bars', 0)} 根 / {len(info1.get('months', []))} 个月\n")

    # ── 趋势评估 ──
    print("🔍 逐根 4H 评估趋势方向 ...\n")
    entry = EntryStrategy()
    dm = DataManager

    periods: list[TrendPeriod] = []
    current_period = None
    trend_history = []

    for i, cur in enumerate(k4h_sorted):
        if i < 20:
            continue  # 需要至少 20 根 4H 来建立上下文

        window = k4h_sorted[: i + 1]
        trend = entry.determine_trend(window)

        # 1H 确认
        cur_close = cur.close_time
        win_1h = [k for k in k1h if k.open_time <= cur_close]
        if win_1h and trend != BigTrend.RANGE:
            ma50_1h = dm.calc_ma([k.close for k in win_1h], 50)
            h1_trend = "多头" if cur.close > ma50_1h else "空头"
            if (trend == BigTrend.LONG and h1_trend == "空头") or \
               (trend == BigTrend.SHORT and h1_trend == "多头"):
                trend = BigTrend.RANGE  # 1H 矛盾 → 视为无趋势

        trend_str = "LONG" if trend == BigTrend.LONG else ("SHORT" if trend == BigTrend.SHORT else "RANGE")
        trend_history.append({
            "date": datetime.fromtimestamp(cur.open_time / 1000, tz=CST).strftime("%Y-%m-%d %H:%M"),
            "price": round(cur.close, 1),
            "trend": trend_str,
        })

        # 合并连续同向趋势为周期
        if current_period and current_period.trend == trend_str:
            current_period.end_date = datetime.fromtimestamp(cur.close_time / 1000, tz=CST).strftime("%Y-%m-%d")
            current_period.end_price = cur.close
            current_period.bars += 1
        else:
            if current_period:
                current_period.pct_change = round((current_period.end_price - current_period.start_price)
                                                  / current_period.start_price * 100, 2)
                current_period.direction_correct = (
                    (current_period.trend == "LONG" and current_period.pct_change > 0) or
                    (current_period.trend == "SHORT" and current_period.pct_change < 0) or
                    current_period.trend == "RANGE"
                )
                periods.append(current_period)
            current_period = TrendPeriod(
                start_date=datetime.fromtimestamp(cur.open_time / 1000, tz=CST).strftime("%Y-%m-%d"),
                end_date=datetime.fromtimestamp(cur.close_time / 1000, tz=CST).strftime("%Y-%m-%d"),
                trend=trend_str, bars=1,
                start_price=cur.close, end_price=cur.close,
            )

    if current_period:
        current_period.pct_change = round((current_period.end_price - current_period.start_price)
                                          / current_period.start_price * 100, 2)
        current_period.direction_correct = (
            (current_period.trend == "LONG" and current_period.pct_change > 0) or
            (current_period.trend == "SHORT" and current_period.pct_change < 0) or
            current_period.trend == "RANGE"
        )
        periods.append(current_period)

    # ── 窗口分析（每 20 天一个窗口） ──
    window_days = 20
    bars_per_window = window_days * 6
    window_count = len(k4h_sorted) // bars_per_window

    print(f"{'窗口':<6} {'日期区间':<24} {'LONG':>5} {'SHORT':>6} {'RANGE':>6} {'正确率':>7} {'总盈亏%':>8} {'主导趋势'}")
    print("-" * 80)

    long_c = short_c = range_c = 0
    long_right = short_right = 0

    for w in range(window_count):
        start = w * bars_per_window
        end = min(start + bars_per_window, len(k4h_sorted))
        wp = [p for p in periods
              if p.start_date >= datetime.fromtimestamp(k4h_sorted[start].open_time / 1000, tz=CST).strftime("%Y-%m-%d")
              and p.end_date <= datetime.fromtimestamp(k4h_sorted[end - 1].close_time / 1000, tz=CST).strftime("%Y-%m-%d")]

        lc = sum(1 for p in wp if p.trend == "LONG")
        sc = sum(1 for p in wp if p.trend == "SHORT")
        rc = sum(1 for p in wp if p.trend == "RANGE")
        lr = sum(1 for p in wp if p.trend == "LONG" and p.direction_correct)
        sr = sum(1 for p in wp if p.trend == "SHORT" and p.direction_correct)
        total_dir = lc + sc
        acc = round((lr + sr) / total_dir * 100, 1) if total_dir else 0

        pnl = round((k4h_sorted[end - 1].close - k4h_sorted[start].close)
                     / k4h_sorted[start].close * 100, 2)
        dominant = "多" if lc > sc else ("空" if sc > lc else "震")

        long_c += lc; short_c += sc; range_c += rc
        long_right += lr; short_right += sr

        d0 = datetime.fromtimestamp(k4h_sorted[start].open_time / 1000, tz=CST).strftime("%m-%d")
        d1 = datetime.fromtimestamp(k4h_sorted[end - 1].close_time / 1000, tz=CST).strftime("%m-%d")
        print(f"  W{w+1:02d}  {d0}~{d1}  {lc:>5} {sc:>6} {rc:>6} {acc:>6.0f}% {pnl:>+7.1f}%    {dominant}")

    total_dir_all = long_c + short_c
    acc_all = round((long_right + short_right) / total_dir_all * 100, 1) if total_dir_all else 0

    print("-" * 80)
    print(f"  合计  {'':>23} {long_c:>5} {short_c:>6} {range_c:>6} {acc_all:>6.0f}%")
    print(f"\n  方向正确率: {acc_all}%  ({long_right + short_right}/{total_dir_all})")
    print(f"  - LONG 判断准确: {long_right}/{long_c} ({round(long_right / long_c * 100, 1) if long_c else 0}%)")
    print(f"  - SHORT 判断准确: {short_right}/{short_c} ({round(short_right / short_c * 100, 1) if short_c else 0}%)")
    print(f"  - RANGE 震荡占比: {round(range_c / (long_c + short_c + range_c) * 100, 1)}%")

    # ── 市场阶段识别 ──
    print(f"\n📈 市场阶段划分（按 4H 趋势连续性）:")
    significant = [p for p in periods if p.bars >= 6]  # 持续 ≥ 1 天
    for p in significant:
        emoji = {"LONG": "🟢", "SHORT": "🔴", "RANGE": "⚪"}.get(p.trend, "")
        ok = "✓" if p.direction_correct else "✗"
        print(f"  {emoji} {p.start_date} → {p.end_date}  [{p.trend:>5}]  "
              f"持续 {p.bars:>3} 根 4H ({p.bars/6:.1f}天) | "
              f"涨跌 {p.pct_change:+.2f}% | 方向{ok}")

    # 导出
    export = {
        "meta": {"symbol": SYMBOL, "source": "gateio_trend",
                 "total_days": TOTAL_DAYS, "bars_4h": len(k4h_sorted),
                 "cache_info": {"4h": info4, "1h": info1}},
        "window_analysis": [{
            "window": w + 1, "start": "",  # filled below
            "longs": 0, "shorts": 0, "ranges": 0, "accuracy": 0, "pnl_pct": 0
        } for w in range(window_count)],
        "periods": [{
            "start": p.start_date, "end": p.end_date,
            "trend": p.trend, "bars": p.bars,
            "pct_change": p.pct_change, "correct": p.direction_correct,
        } for p in periods],
        "trend_history": trend_history,
    }
    # fill window data
    for w in range(window_count):
        wx = export["window_analysis"][w]
        s, e = w * bars_per_window, min((w + 1) * bars_per_window, len(k4h_sorted))
        wx["start"] = datetime.fromtimestamp(k4h_sorted[s].open_time / 1000, tz=CST).strftime("%Y-%m-%d")
        wx["end"] = datetime.fromtimestamp(k4h_sorted[e - 1].close_time / 1000, tz=CST).strftime("%Y-%m-%d")
        wp2 = [p for p in periods
               if p.start_date >= wx["start"] and p.end_date <= wx["end"]]
        wx["longs"] = sum(1 for p in wp2 if p.trend == "LONG")
        wx["shorts"] = sum(1 for p in wp2 if p.trend == "SHORT")
        wx["ranges"] = sum(1 for p in wp2 if p.trend == "RANGE")
        td = wx["longs"] + wx["shorts"]
        wx["accuracy"] = round(sum(1 for p in wp2 if p.direction_correct) / td * 100, 1) if td else 0
        wx["pnl_pct"] = round((k4h_sorted[e - 1].close - k4h_sorted[s].close)
                               / k4h_sorted[s].close * 100, 2)

    with open(os.path.join(ROOT, "backtest_trend.json"), "w", encoding="utf-8") as f:
        json.dump(export, f, ensure_ascii=False, indent=2)
    print(f"\n✅ 结果已导出: backtest_trend.json")
    print(f"📦 缓存就绪: data_cache/ ({info4.get('total_bars', 0)} 根 4H + {info1.get('total_bars', 0)} 根 1H)")


if __name__ == "__main__":
    asyncio.run(main())
