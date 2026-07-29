"""
真实策略引擎模拟测试
- 用真实引擎 (EntryStrategy + PositionManager + RiskManager) 驱动合成行情
- 完整记录建仓 / 追踪止损激活 / 峰值回撤止盈 / 初始止损 全过程
- 导出 results.json (原始数据) + 控制台统计报告
运行: python simulate.py
"""
import sys
import os
import json
import math
import random
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.exchange import Kline
from src.data import DataManager, MarketData
from src.strategy_entry import (
    EntryStrategy, BigTrend, SignalType
)
from src.strategy_position import (
    PositionManager, PositionStatus
)
from src.risk_manager import RiskManager
from src.config import app_config

CST = timezone(timedelta(hours=8))
random.seed(20260729)
BASE_T = 1753401600000  # 2025-07-25 UTC
BARS_PER_4H = 48
H4_MS = 4 * 3600 * 1000
M5_MS = 300000


# ============================================================
# 1. 合成行情生成
# ============================================================

def gen_4h(n=64, start=50000.0):
    """
    生成 4H K线，带清晰摆动高低点（每 period=10 根一个"腿"）：
    三角波振幅(900) 远大于 步长(25) -> 谷/峰远离 -> 回踩入场盈亏比充足(>1.8)
    - 上行段 (i<26): 峰/谷整体递增 -> HH/HL
    - 震荡段 (26<=i<37): step=0 -> RANGE
    - 下行段 (37<=i<58): 峰/谷整体递减 -> LH/LL
    - 末段上行 (i>=58): HH/HL

    同时返回 meta（宏观基线 = cum - amp/2），供 1H 生成时平滑跟随宏观趋势，
    避免 4H 锯齿在 1H 上制造与宏观趋势矛盾的反向摆动。
    """
    klines = []
    meta = []
    t = BASE_T
    cum = start
    period = 10
    amp = 900
    for i in range(n):
        if i < 26:
            step = 25
        elif i < 37:
            step = 0
        elif i < 58:
            step = -25
        else:
            step = 25
        cum += step
        phase = (i % period) / period
        tri = amp * abs(phase * 2 - 1)         # 峰(amp)@phase0, 谷(0)@phase0.5
        c = cum + tri - amp / 2                # 居中 cum-amp/2 .. cum+amp/2
        o = c - random.gauss(0, 25)
        if i % period == 0:                    # 峰: high 高
            h = c + 160 + abs(random.gauss(0, 20))
            l = c - 60 - abs(random.gauss(0, 20))
        elif i % period == 5:                  # 谷: low 低
            h = c + 60 + abs(random.gauss(0, 20))
            l = c - 160 - abs(random.gauss(0, 20))
        else:
            h = c + 90 + abs(random.gauss(0, 20))
            l = c - 90 - abs(random.gauss(0, 20))
        vol = random.uniform(800, 3000)
        klines.append(Kline(t, o, h, l, c, vol, t + H4_MS - 1, 0, 0, 0, 0))
        meta.append(cum - amp / 2)             # 宏观基线（锯齿中心）
        t += H4_MS
    return klines, meta


def _inject_bullish(seg, m, target):
    """在 seg 的 m-1(阴) / m(阳覆盖) 注入看涨吞没，回踩低点精确落在 target(已检测支撑)，
    入场价(=curr.close=target+60) 落在 0.3% 容差内；放大成交量通过放量验证"""
    prev, curr = seg[m - 1], seg[m]
    pcl = target
    plo = pcl + 40
    prev.open, prev.close = plo, pcl
    prev.high = max(plo, pcl) + 30
    prev.low = min(plo, pcl) - 25
    colo = pcl - 20
    ccl = plo + 20
    curr.open, curr.close = colo, ccl
    curr.high = max(colo, ccl) + 25
    curr.low = min(colo, ccl) - 25
    prev.volume = 5000.0
    curr.volume = 5000.0


def _inject_bearish(seg, m, target):
    prev, curr = seg[m - 1], seg[m]
    pcl = target
    phi = pcl - 40
    prev.open, prev.close = phi, pcl
    prev.high = max(phi, pcl) + 25
    prev.low = min(phi, pcl) - 30
    colo = pcl + 20
    ccl = phi - 20
    curr.open, curr.close = colo, ccl
    curr.high = max(colo, ccl) + 25
    curr.low = min(colo, ccl) - 30
    prev.volume = 5000.0
    curr.volume = 5000.0


def gen_5m(k4h, trends=None):
    """将每根 4H 细分为 48 根 5min：
    - 依据"当前 4H 窗口的实际趋势方向"(determine_trend)决定注入看涨/看跌吞没
    - 回撤目标取当前 4H 窗口内"低于/高于现价"的最近已检测摆动位(支撑/压力)，
      保证 5min 入场价落在 0.3% 容差内，通过 SRL 验证
    trends: 预计算的每根 4H 趋势(list[BigTrend])，未提供则现场计算
    """
    if trends is None:
        es = EntryStrategy()
        trends = [es.determine_trend(k4h[:i + 1]) for i in range(len(k4h))]
    k5m = []
    t = BASE_T
    m = 10
    for idx, k in enumerate(k4h):
        trend = trends[idx]
        supports, resistances = DataManager.calc_swing_levels(k4h[:idx + 1])
        recent = k4h[max(0, idx - 3):idx + 1]
        anchor_low = min(recent, key=lambda x: x.low).low
        anchor_high = max(recent, key=lambda x: x.high).high
        # 依据趋势方向决定回撤目标位与注入形态
        if trend == BigTrend.LONG:
            below = [s for s in supports if s < k.close]
            target = max(below) if below else anchor_low
        elif trend == BigTrend.SHORT:
            above = [r for r in resistances if r > k.close]
            target = min(above) if above else anchor_high
        else:
            target = anchor_low
        seg = []
        for j in range(BARS_PER_4H):
            if j == 0:
                p = k.open
            elif j <= m:
                frac = j / m
                p = k.open + (target - k.open) * frac + random.gauss(0, 10)
            else:
                frac = (j - m) / (BARS_PER_4H - 1 - m)
                p = target + (k.close - target) * frac + random.gauss(0, 10)
            o = p - random.gauss(0, 10)
            hi = max(p, o) + abs(random.gauss(0, 55)) + 20
            lo = min(p, o) - abs(random.gauss(0, 55)) - 20
            vol = random.uniform(500, 2200)
            seg.append(Kline(t, o, hi, lo, p, vol, t + M5_MS - 1, 0, 0, 0, 0))
            t += M5_MS
        if trend == BigTrend.LONG:
            _inject_bullish(seg, m, target)
        elif trend == BigTrend.SHORT:
            _inject_bearish(seg, m, target)
        k5m.extend(seg)
    return k5m


def gen_1h(k4h, meta):
    """
    4H → 4 根 1H，平滑跟随宏观基线 meta（而非单根 4H 的锯齿收盘价），
    确保 1H 趋势与 4H 宏观趋势一致，通过 check_1h_confirmation 校验。
    1H 在相邻 4H 基线之间线性插值，并在上下沿叠加合理噪声。
    """
    k1h = []
    t = BASE_T
    n = len(k4h)
    for i in range(n):
        base0 = meta[i]
        if i + 1 < n:
            base1 = meta[i + 1]
        elif i > 0:
            base1 = meta[i] + (meta[i] - meta[i - 1])
        else:
            base1 = meta[i]
        for s in range(4):
            o = base0 + (base1 - base0) * (s / 4)
            c = base0 + (base1 - base0) * ((s + 1) / 4)
            h = max(o, c) + abs(random.gauss(0, 90)) + 25
            l = min(o, c) - abs(random.gauss(0, 90)) - 25
            vol = random.uniform(300, 900)
            k1h.append(Kline(t, o, h, l, c, vol, t + 3600000 - 1, 0, 0, 0, 0))
            t += 3600000
    return k1h


# ============================================================
# 2. 模拟主循环
# ============================================================

async def run():
    k4h, meta = gen_4h()
    k5m = gen_5m(k4h)
    k1h = gen_1h(k4h, meta)
    n = len(k5m)

    entry = EntryStrategy()
    risk = RiskManager()
    pos_mgr = PositionManager()
    dm = DataManager

    equity = app_config.account_capital
    peak_eq = equity
    trades = []
    timeline = []
    position = None
    last_trend = "RANGE"
    equity_curve = []

    for i in range(n):
        cur = k5m[i]
        i4h = min(i // BARS_PER_4H, len(k4h) - 1)
        win_4h = k4h[: i4h + 1]
        win_5m = k5m[: i + 1]
        win_1h = [k for k in k1h if k.open_time <= cur.open_time]

        md = MarketData(
            symbol=app_config.symbol,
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
        md.atr_5m_mean = dm.calc_atr_mean(win_5m[-40:], 20)

        snap = {
            "i": i,
            "t": datetime.fromtimestamp(cur.close_time / 1000, tz=CST).isoformat(),
            "price": round(cur.close, 1),
            "trend": last_trend,
            "has_pos": bool(position),
        }

        # ---- 持仓管理 ----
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
                peak_eq = max(peak_eq, equity)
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

        # ---- 入场评估 ----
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

    # ---- 汇总统计 ----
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
        "total_pnl_pct": round((equity - app_config.account_capital) /
                               app_config.account_capital * 100, 2),
        "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss else float("inf"),
        "max_drawdown_pct": round(max_dd, 2),
        "close_reasons": reasons,
        "final_equity": round(equity, 2),
        "bars_total": n,
    }

    return {
        "meta": {
            "symbol": app_config.symbol,
            "capital": app_config.account_capital,
            "strategy_params": {
                "stop_loss_buffer_pct": app_config.strategy.risk.stop_loss_buffer_pct,
                "min_risk_reward_ratio": app_config.strategy.risk.min_risk_reward_ratio,
                "single_trade_risk_pct": app_config.strategy.risk.single_trade_risk_pct,
                "trail_activate_pct": app_config.strategy.position.trail_activate_pct,
                "peak_drawdown_pct": app_config.strategy.position.peak_drawdown_pct,
                "breakout_threshold_pct": app_config.strategy.trend.breakout_threshold_pct,
                "price_tolerance_pct": app_config.strategy.srl.price_tolerance_pct,
            },
        },
        "k4h": [[k.open, k.high, k.low, k.close] for k in k4h],
        "stats": stats,
        "trades": trades,
        "timeline": timeline,
        "equity_curve": equity_curve,
    }


# ============================================================
# 3. 入口
# ============================================================

def main():
    import asyncio
    from loguru import logger
    logger.remove()
    logger.add(sys.stderr, level="WARNING")

    out = asyncio.run(run())

    with open(os.path.join(ROOT, "results.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)

    s = out["stats"]
    print("\n" + "=" * 64)
    print("📊 真实引擎模拟测试报告")
    print("=" * 64)
    print(f"  标  的      : {out['meta']['symbol']}")
    print(f"  初始资金    : {out['meta']['capital']:.0f} USDT")
    print(f"  5min K线总数: {s['bars_total']} 根 (≈ {s['bars_total']//48} 根4H)")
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
        print("  交易明细 (前12笔):")
        for t in out["trades"][:12]:
            emoji = "🟢" if t["pnl"] > 0 else "🔴"
            print(f"    {emoji} {t['dir']:5} | 入场{t['entry']:.1f}→平仓{t['exit']:.1f} "
                  f"| {t['pnl']:+.2f}USDT | {t['reason']} | 持仓{t['bars']}根")
    print("=" * 64)
    print(f"✅ 结果已导出: results.json")
    print("=" * 64 + "\n")


if __name__ == "__main__":
    main()
