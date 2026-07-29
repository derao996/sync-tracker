# BTC 多周期共振交易系统

基于 **4H 道氏趋势 + 关键位验证 + 5min K线形态触发**的 BTC 永续合约自动交易系统，配套两阶段 1:1 追踪止损 + 峰值回撤止盈。

---

## 快速开始

```bash
pip install -r requirements.txt          # 安装依赖（仅需 numpy+aiohttp+loguru）
python run.py --sim                       # 合成数据模拟（2 秒出结果）
python run.py --live                      # Gate.io 真实行情模拟
python run.py --backtest                  # 多参数多窗口全面回测
python run.py --trend                     # 近一年 4H 趋势方向分析
python run.py --dashboard                 # 打开可视化面板
python run.py                             # 启动实盘（需配置 .env）
```

## 项目结构

```
btc-trader/
├── run.py                     # 统一入口（--sim / --live / --backtest / --trend / --dashboard）
├── dashboard.html             # 单文件可视化面板（Chart.js + 内置模拟引擎 + JSON 回放）
├── .env.template              # 环境变量模板
│
├── src/                       # 核心引擎
│   ├── config.py              # 策略参数（5 大类）
│   ├── exchange.py            # 交易所 API 封装（Binance/Gate.io）
│   ├── data.py                # K线数据 + 技术指标（MA/ATR/摆动点/K线形态）
│   ├── strategy_entry.py      # 入场策略（4H 趋势 → 关键位 → 5min 信号 → 风控过滤）
│   ├── strategy_position.py   # 持仓管理（两阶段追踪 + 峰值回撤止盈）
│   ├── risk_manager.py        # 风控（仓位计算/日亏损/交易次数）
│   ├── executor.py            # 订单执行
│   ├── logger.py              # Loguru 多文件日志
│   ├── monitor.py             # SQLite 数据库 + Webhook 通知
│   ├── backtest.py            # 简易回测框架
│   └── main.py                # 生产主循环
│
├── tools/                     # 模拟和回测工具
│   ├── simulate.py            # 合成行情模拟 → results.json
│   ├── simulate_live.py       # Gate.io 真实行情模拟 → results_live.json
│   ├── backtest_historical.py # 多窗口 × 多参数全面回测
│   ├── backtest_trend.py      # 全年 4H 趋势方向宏观分析
│   ├── data_cache.py          # 本地 K线缓存（每日累积，支持云部署）
│   └── archived/              # 历史诊断脚本
│
├── tests/                     # 单元测试
├── data_cache/                # 本地 K线缓存（自动累积）
├── Dockerfile                 # Docker 镜像
└── docker-compose.yml         # 容器编排
```

## 策略参数

| 类别 | 参数 | 默认值 | 说明 |
|------|------|--------|------|
| 趋势 | `breakout_threshold_pct` | 0.4% | 突破确认阈值 |
| 关键位 | `swing_lookback` | 5 | 摆动点回溯窗口 |
| 关键位 | `price_tolerance_pct` | 0.3% | 回踩验证容差 |
| 入场 | `wick_body_ratio` | 2.0 | K线形态判定 |
| 风控 | `stop_loss_buffer_pct` | 0.15% | 🔴 止损安全边距 |
| 风控 | `min_risk_reward_ratio` | 1.8 | 🔴 最低盈亏比 |
| 风控 | `single_trade_risk_pct` | 1.0% | 🔴 单笔最大风险 |
| 风控 | `max_daily_loss_pct` | 5.0% | 日亏损停牌 |
| 过滤 | `atr_abnormal_multiplier` | 2.0 | 异常波动过滤倍数 |
| 持仓 | `trail_activate_pct` | 0.8% | 🔴 追踪止损激活阈值 |
| 持仓 | `trail_ratio` | 1.0 | 止损跟随比例 |
| 持仓 | `peak_drawdown_pct` | 0.4% | 🔴 峰值回撤止盈 |

🔴 = 高敏感参数

## 可视化面板

`dashboard.html` 是单文件交互面板：

- **左侧**: 6 大类参数面板（滑块 + 数字输入双控，带说明）
- **中上**: Chart.js 实时 K线图（价格/MA50/支撑/压力/追踪线）
- **右上**: 持仓动态可视化（入场/止损/追踪/峰值位实时位移）
- **右下**: 已成交合约明细表（12 列，支持按方向/盈亏筛选，CSV/JSON 导出）
- **模式切换**: 内置模拟引擎 ⇄ 加载外部 results.json 回放
- **操控**: 暂停/重置/调速 0.5x-4x

## 已成交合约明细

12 列完整数据：序号 / 方向 / 入场价 / 平仓价 / 名义价值(USDT) / 杠杆 / 盈亏% / 盈亏(USDT) / 原因 / 持仓K线数 / 开仓时间 / 平仓时间

- 按方向筛选: 全部 / 做多 / 做空
- 按盈亏筛选: 全部 / 盈利 / 亏损
- 导出: CSV (UTF-8 BOM) / JSON
- 回放模式: 随平仓事件逐步揭示

## 仓位管理

面板左侧「⚡ 仓位管理」区：

- **自动模式**（默认）: 按单笔风险% × 本金 / 止损距离反算
- **手动模式**: 直接输入委托 USDT 金额 + 杠杆倍数，忽略风控反算
- 持仓详情实时显示「仓位金额(USDT)」和「仓位杠杆」

## 云服务器部署

```bash
# 1. 配置 .env
cp .env.template .env && vim .env

# 2. Docker 启动
docker-compose up -d

# 3. 设置每日自动拉数据 (cron)
# 0 */6 * * * cd /opt/btc-trader && python run.py --live >> logs/cron.log 2>&1
```

每日运行 `run.py --live` 会自动累积 `data_cache/`，几周后就有完整本地历史库。

## 回测报告摘要

基于 Gate.io 真实数据：

| 测试 | 时间范围 | 交易数 | 胜率 | 盈亏 |
|------|----------|--------|------|------|
| 合成模拟 | - | 6 | 100% | +24.2% |
| 实盘 20d | 07-10~07-30 | 3 | 66.7% | +7.1% |
| 多参数回测 | 06-25~07-25 | 3/组 | 100% | +10.0% |
| 趋势分析 | 2025-08~2026-07 | 268 周期 | 36.4% 方向 | SHORT 47.5% |

> 注: 趋势分析中的 36.4% 是纯 4H 方向判断准确率（不含 5min 入场过滤），完整三层策略的胜率在 66-100%。

## 风险声明

⚠️ 加密货币合约交易风险极高。本系统仅供研究和学习使用，不构成投资建议。历史回测表现不代表未来实盘表现。
