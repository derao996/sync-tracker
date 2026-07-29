"""
Binance Futures API 封装
- 支持 testnet / 实盘切换
- WebSocket 实时行情
- K线获取、下单、持仓查询
"""
import asyncio
import hashlib
import hmac
import time
from typing import Optional
from dataclasses import dataclass
from enum import Enum

import aiohttp
from loguru import logger

from .config import app_config


# ============================================================
# 数据模型
# ============================================================

class OrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    STOP_MARKET = "STOP_MARKET"
    TAKE_PROFIT_MARKET = "TAKE_PROFIT_MARKET"


class PositionSide(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"
    BOTH = "BOTH"


@dataclass
class Kline:
    """单根K线数据"""
    open_time: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    close_time: int
    quote_volume: float
    trades: int
    taker_buy_volume: float
    taker_buy_quote_volume: float

    @classmethod
    def from_binance(cls, raw: list) -> "Kline":
        return cls(
            open_time=int(raw[0]),
            open=float(raw[1]),
            high=float(raw[2]),
            low=float(raw[3]),
            close=float(raw[4]),
            volume=float(raw[5]),
            close_time=int(raw[6]),
            quote_volume=float(raw[7]),
            trades=int(raw[8]),
            taker_buy_volume=float(raw[9]),
            taker_buy_quote_volume=float(raw[10]),
        )


@dataclass
class OrderResult:
    """下单结果"""
    order_id: int
    symbol: str
    side: str
    type: str
    quantity: float
    price: float
    avg_price: float
    status: str
    executed_qty: float


@dataclass
class Position:
    """持仓信息"""
    symbol: str
    position_side: str
    entry_price: float
    quantity: float
    unrealized_pnl: float
    leverage: int
    margin_type: str
    liquidation_price: float


@dataclass
class AccountInfo:
    """账户信息"""
    total_balance: float
    available_balance: float
    unrealized_pnl: float
    positions: list[Position]


# ============================================================
# Binance Futures Client
# ============================================================

class BinanceFuturesClient:
    """
    币安合约 API 客户端
    支持 USDT 永续合约
    """

    # API 基础地址
    TESTNET_REST = "https://testnet.binancefuture.com"
    TESTNET_WS = "wss://testnet.binancefuture.com/ws"
    LIVE_REST = "https://fapi.binance.com"
    LIVE_WS = "wss://fstream.binance.com/ws"

    def __init__(self):
        cfg = app_config
        self.api_key = cfg.api_key
        self.api_secret = cfg.api_secret
        self.symbol = cfg.symbol
        self.max_retries = cfg.max_retries
        self.retry_delay = cfg.retry_delay

        if cfg.trade_mode == "testnet":
            self.rest_base = self.TESTNET_REST
            self.ws_base = self.TESTNET_WS
        else:
            self.rest_base = self.LIVE_REST
            self.ws_base = self.LIVE_WS

        self._session: Optional[aiohttp.ClientSession] = None
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._ticker_price: float = 0.0
        self._listen_key: Optional[str] = None
        self._listen_key_expiry: float = 0.0

    # ---------- HTTP Session ----------

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    def _sign(self, params: dict) -> str:
        query = "&".join([f"{k}={v}" for k, v in params.items()])
        return hmac.new(
            self.api_secret.encode(), query.encode(), hashlib.sha256
        ).hexdigest()

    async def _request(
        self, method: str, endpoint: str, params: dict = None,
        signed: bool = False
    ) -> dict:
        """统一请求方法，含重试"""
        params = params or {}
        if signed:
            params["timestamp"] = int(time.time() * 1000)
            params["recvWindow"] = 60000
            params["signature"] = self._sign(params)

        headers = {"X-MBX-APIKEY": self.api_key} if signed else {}

        url = f"{self.rest_base}{endpoint}"
        session = await self._get_session()

        for attempt in range(self.max_retries):
            try:
                if method == "GET":
                    async with session.get(
                        url, params=params, headers=headers, timeout=15
                    ) as resp:
                        data = await resp.json()
                        if isinstance(data, dict) and "code" in data:
                            err = data
                            logger.error(f"API错误 [{data.get('code')}]: {data.get('msg')}")
                            if attempt < self.max_retries - 1:
                                await asyncio.sleep(self.retry_delay)
                                continue
                        return data
                elif method == "POST":
                    async with session.post(
                        url, params=params, headers=headers, timeout=15
                    ) as resp:
                        data = await resp.json()
                        return data
                elif method == "DELETE":
                    async with session.delete(
                        url, params=params, headers=headers, timeout=15
                    ) as resp:
                        data = await resp.json()
                        return data
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                logger.warning(f"请求失败 (尝试 {attempt+1}/{self.max_retries}): {e}")
                if attempt < self.max_retries - 1:
                    await asyncio.sleep(self.retry_delay)
                else:
                    raise
        return {}

    # ---------- 行情数据 ----------

    async def get_klines(
        self, interval: str, limit: int = 100, symbol: str = None
    ) -> list[Kline]:
        """获取K线数据"""
        sym = symbol or self.symbol
        data = await self._request("GET", "/fapi/v1/klines", {
            "symbol": sym,
            "interval": interval,
            "limit": limit,
        })
        if isinstance(data, list):
            return [Kline.from_binance(k) for k in data]
        logger.error(f"获取K线失败: {data}")
        return []

    async def get_current_price(self, symbol: str = None) -> float:
        """获取当前价格"""
        sym = symbol or self.symbol
        data = await self._request("GET", "/fapi/v1/ticker/price", {
            "symbol": sym
        })
        if isinstance(data, dict) and "price" in data:
            return float(data["price"])
        return 0.0

    # ---------- 账户与持仓 ----------

    async def get_account_info(self) -> AccountInfo:
        """获取账户信息"""
        data = await self._request("GET", "/fapi/v2/account", signed=True)
        if not isinstance(data, dict):
            return AccountInfo(0, 0, 0, [])

        positions = []
        for p in data.get("positions", []):
            qty = float(p.get("positionAmt", 0))
            if qty != 0:
                positions.append(Position(
                    symbol=p["symbol"],
                    position_side="LONG" if qty > 0 else "SHORT",
                    entry_price=float(p.get("entryPrice", 0)),
                    quantity=abs(qty),
                    unrealized_pnl=float(p.get("unrealizedProfit", 0)),
                    leverage=int(p.get("leverage", 1)),
                    margin_type=p.get("marginType", "cross"),
                    liquidation_price=float(p.get("liquidationPrice", 0)),
                ))

        return AccountInfo(
            total_balance=float(data.get("totalWalletBalance", 0)),
            available_balance=float(data.get("availableBalance", 0)),
            unrealized_pnl=float(data.get("totalUnrealizedProfit", 0)),
            positions=positions,
        )

    async def get_positions(self, symbol: str = None) -> list[Position]:
        """获取当前持仓"""
        sym = symbol or self.symbol
        info = await self.get_account_info()
        return [p for p in info.positions if p.symbol == sym]

    # ---------- 交易操作 ----------

    async def set_leverage(self, leverage: int, symbol: str = None) -> bool:
        """设置杠杆倍数"""
        sym = symbol or self.symbol
        data = await self._request("POST", "/fapi/v1/leverage", {
            "symbol": sym,
            "leverage": leverage,
        }, signed=True)
        return isinstance(data, dict) and "leverage" in data

    async def set_margin_type(self, margin_type: str, symbol: str = None) -> bool:
        """设置保证金模式: ISOLATED / CROSSED"""
        sym = symbol or self.symbol
        data = await self._request("POST", "/fapi/v1/marginType", {
            "symbol": sym,
            "marginType": margin_type,
        }, signed=True)
        # 200 表示设置成功，-4046 表示已经是该模式
        return isinstance(data, dict) and (
            data.get("code") == 200 or data.get("code") == -4046
        )

    async def place_order(
        self,
        side: str,
        order_type: str,
        quantity: float,
        price: float = None,
        symbol: str = None,
        reduce_only: bool = False,
    ) -> Optional[OrderResult]:
        """下单"""
        sym = symbol or self.symbol
        params = {
            "symbol": sym,
            "side": side,
            "type": order_type,
            "quantity": str(quantity),
        }
        if price and order_type in ("LIMIT", "STOP_MARKET", "TAKE_PROFIT_MARKET"):
            params["price"] = str(round(price, 2))
            params["stopPrice"] = str(round(price, 2))
        if reduce_only:
            params["reduceOnly"] = "true"
        if order_type in ("STOP_MARKET", "TAKE_PROFIT_MARKET"):
            params["workingType"] = "MARK_PRICE"

        data = await self._request("POST", "/fapi/v1/order", params, signed=True)
        if isinstance(data, dict) and "orderId" in data:
            logger.info(
                f"下单成功 | {side} {order_type} "
                f"数量:{quantity} 价格:{data.get('avgPrice', price)} "
                f"订单ID:{data['orderId']}"
            )
            return OrderResult(
                order_id=data["orderId"],
                symbol=data["symbol"],
                side=data["side"],
                type=data["type"],
                quantity=float(data["origQty"]),
                price=float(data.get("price", 0)),
                avg_price=float(data.get("avgPrice", 0)),
                status=data["status"],
                executed_qty=float(data.get("executedQty", 0)),
            )
        logger.error(f"下单失败: {data}")
        return None

    async def place_market_order(
        self, side: str, quantity: float, reduce_only: bool = False,
        symbol: str = None
    ) -> Optional[OrderResult]:
        """市价单"""
        return await self.place_order(
            side, "MARKET", quantity, symbol=symbol, reduce_only=reduce_only
        )

    async def place_stop_loss(
        self, side: str, quantity: float, stop_price: float,
        symbol: str = None
    ) -> Optional[OrderResult]:
        """止损单（市价触发）"""
        return await self.place_order(
            side, "STOP_MARKET", quantity, price=stop_price,
            symbol=symbol, reduce_only=True
        )

    async def place_take_profit(
        self, side: str, quantity: float, tp_price: float,
        symbol: str = None
    ) -> Optional[OrderResult]:
        """止盈单（市价触发）"""
        return await self.place_order(
            side, "TAKE_PROFIT_MARKET", quantity, price=tp_price,
            symbol=symbol, reduce_only=True
        )

    async def cancel_all_orders(self, symbol: str = None) -> bool:
        """撤销所有挂单"""
        sym = symbol or self.symbol
        data = await self._request("DELETE", "/fapi/v1/allOpenOrders", {
            "symbol": sym
        }, signed=True)
        return isinstance(data, dict) and data.get("code") == 200

    async def get_open_orders(self, symbol: str = None) -> list[dict]:
        """获取当前挂单"""
        sym = symbol or self.symbol
        data = await self._request("GET", "/fapi/v1/openOrders", {
            "symbol": sym
        }, signed=True)
        return data if isinstance(data, list) else []

    # ---------- WebSocket ----------

    async def _keepalive_listen_key(self):
        """定期续期 listenKey"""
        while True:
            await asyncio.sleep(1800)  # 30分钟续期一次（有效期60分钟）
            if self._listen_key:
                try:
                    await self._request(
                        "PUT", "/fapi/v1/listenKey", signed=True
                    )
                    logger.debug("listenKey 已续期")
                except Exception as e:
                    logger.error(f"listenKey 续期失败: {e}")

    async def start_user_stream(self):
        """启动用户数据流（监听订单成交、持仓变化）"""
        data = await self._request("POST", "/fapi/v1/listenKey", signed=True)
        if isinstance(data, dict) and "listenKey" in data:
            self._listen_key = data["listenKey"]
            asyncio.create_task(self._keepalive_listen_key())
            logger.info("用户数据流已启动")
        else:
            logger.error(f"获取 listenKey 失败: {data}")

    async def close(self):
        """关闭连接"""
        if self._session and not self._session.closed:
            await self._session.close()
        logger.info("交易所连接已关闭")


# ============================================================
# 全局客户端实例
# ============================================================

exchange = BinanceFuturesClient()
