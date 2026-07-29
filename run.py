#!/usr/bin/env python3
"""
BTC 多周期共振交易系统 — 统一入口

用法:
    python run.py                      # 实盘/测试网（取决于 .env TRADE_MODE）
    python run.py --sim                # 合成数据模拟 → results.json
    python run.py --live               # Gate.io 真实行情模拟 → results_live.json
    python run.py --backtest           # 多参数多窗口回测 → backtest_results.json
    python run.py --trend              # 全年趋势方向分析 → backtest_trend.json
    python run.py --dashboard          # 在浏览器中打开可视化面板
    python run.py --dry-run            # 模拟运行（不实际下单）
"""

import sys
import os
import subprocess

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
TOOLS = os.path.join(ROOT, "tools")


def _python(cmd: str):
    """运行 Python 脚本"""
    python = sys.executable
    subprocess.run([python] + cmd.split(), cwd=ROOT)


def check_env():
    """检查环境配置"""
    env_file = os.path.join(ROOT, ".env")
    if not os.path.exists(env_file):
        print("=" * 60)
        print("⚠️  未找到 .env 配置文件！")
        print("=" * 60)
        print("\n请执行以下步骤:")
        print("1. 复制 .env.template 为 .env")
        print("2. 填入你的交易所 API Key 和 Secret")
        print("3. 确认 TRADE_MODE=testnet（推荐先用测试网）")
        print("=" * 60)
        sys.exit(1)


def main():
    args = sys.argv[1:]

    # ── 无需 .env 的命令 ──
    if "--sim" in args:
        _python(os.path.join(TOOLS, "simulate.py"))
        return
    if "--live" in args:
        _python(os.path.join(TOOLS, "simulate_live.py"))
        return
    if "--backtest" in args:
        _python(os.path.join(TOOLS, "backtest_historical.py"))
        return
    if "--trend" in args:
        _python(os.path.join(TOOLS, "backtest_trend.py"))
        return
    if "--dashboard" in args:
        dash = os.path.join(ROOT, "dashboard.html")
        if sys.platform == "win32":
            os.startfile(dash)
        else:
            subprocess.run(["open", dash])
        print(f"📊 面板已打开: {dash}")
        return

    # ── 需要 .env 的命令 ──
    check_env()

    if "--dry-run" in args:
        print("🔍 模拟运行模式（不实际下单）...")
        # TODO: 接入 dry-run 模式
        return

    # 默认: 启动生产交易
    print("🚀 启动交易系统...")
    from src.main import main as run_main
    run_main()


if __name__ == "__main__":
    main()
