"""
Polymarket BTC 5分钟市场双边做市套利机器人
策略：Maker双边挂单 + Chainlink主检测 + 币安快速预警 + 黑天鹅保护
"""

import asyncio
import json
import logging
import ssl
import time
import os
import certifi
import aiohttp
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Optional
from collections import deque

# .env 文件自动加载（必须在读取 os.environ 之前执行）
from dotenv import load_dotenv
load_dotenv()  # 自动寻找同目录下的 .env 文件并加载

import websockets
from web3 import Web3
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import OrderArgs, OrderType
from py_clob_client.order_builder.constants import BUY
from py_clob_client.constants import POLYGON

# ─────────────────────────────────────────────
# 日志配置
# ─────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("arb_bot.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("arb_bot")


# ─────────────────────────────────────────────
# 配置（从环境变量读取，绝不硬编码密钥）
# ─────────────────────────────────────────────
def _require_env(key: str) -> str:
    """读取必填环境变量，未设置时给出清晰错误提示"""
    val = os.environ.get(key)
    if not val:
        raise SystemExit(
            f"\n❌ 缺少必填环境变量: {key}\n"
            f"   请检查 .env 文件是否存在，且包含 {key}=你的值\n"
            f"   .env 文件应与 bot.py 在同一目录下"
        )
    return val


class Config:
    # Polymarket
    PRIVATE_KEY: str = _require_env("POLYMARKET_PRIVATE_KEY")
    CLOB_HOST: str = "https://clob.polymarket.com"
    CHAIN_ID: int = 137  # Polygon

    # ── 挂单参数 ────────────────────────────────────
    #
    # Polymarket 限价单参数：price（每份价格）+ size（份数）
    #
    # 用户设置：每侧愿意投入多少 USDC
    # 程序自动换算：shares = floor(USDC ÷ price, 精度0.01)
    #
    # 例：投入 $100 USDC，Up 挂单价 $0.46/份
    #   → shares = floor(100 / 0.46, 0.01) = 217.39 → 217.39 份
    #   → 实际花费 = 217.39 × $0.46 = $100.00 USDC（向下取整，不会超支）
    #
    # 结算时：每份收到 $1.00，盈利 = (1.00 - up_price - down_price) × shares
    #
    ORDER_SIZE_USDC: Decimal = Decimal(os.getenv("ORDER_SIZE_USDC", "100"))
    # 每侧最大投入 USDC（含缩仓后仍不能超过此值）
    MAX_USDC_PER_SIDE: Decimal = Decimal(os.getenv("MAX_USDC_PER_SIDE", "200"))

    # 挂单价格：从当前订单簿最优买价动态取，这里设默认回退值
    UP_PRICE_DEFAULT: Decimal = Decimal(os.getenv("UP_PRICE", "0.46"))
    DOWN_PRICE_DEFAULT: Decimal = Decimal(os.getenv("DOWN_PRICE", "0.46"))

    # 价格约束
    TARGET_SPREAD_MAX: Decimal = Decimal("0.94")    # Up价+Down价 合计上限，超过不挂
    TARGET_SPREAD_IDEAL: Decimal = Decimal("0.92")  # 理想合计价格
    MIN_PRICE_PER_SIDE: Decimal = Decimal("0.35")   # 单侧价格下限（太低说明市场异常）
    MAX_PRICE_PER_SIDE: Decimal = Decimal("0.65")   # 单侧价格上限

    # Polymarket 份数精度：最小挂单单位 0.01 份
    SHARES_PRECISION: Decimal = Decimal("0.01")
    # 最小有效份数：低于此值不下单（避免尘埃单）
    MIN_SHARES: Decimal = Decimal("1.00")

    # ── 偏差阈值（Chainlink vs Polymarket隐含价）─────────────
    # 只在真正极端情况才介入，日常波动放行
    DELTA_WARN: float = 0.08    # 8%  → 缩仓50%（之前是4%，太敏感）
    DELTA_PAUSE: float = 0.15   # 15% → 暂停挂单（之前是8%，会频繁触发）

    # 币安快速预警：只拦截真正的闪崩/闪涨
    BINANCE_FAST_WARN: float = 50.0    # 1秒内波动$50 → 预警（之前$20太敏感）
    BINANCE_FAST_PAUSE: float = 150.0  # 3秒内波动$150 → 暂停（之前$50太敏感）

    # 时间控制
    CANCEL_BEFORE_CLOSE_SEC: int = 15  # 收盘前15秒撤单（之前60秒太保守，大幅缩短挂单窗口）
    COOLDOWN_ROUNDS: int = 1           # 暂停后恢复只需1场（之前2场恢复太慢）
    CHAINLINK_STALE_SEC: int = 60      # Chainlink超过60秒未更新才异常（之前30秒太严）

    # ── 黑天鹅防护（保留核心，放开细节）────────────────
    MAX_DAILY_LOSS_USDC: Decimal = Decimal(os.getenv("MAX_DAILY_LOSS", "500"))
    MAX_SINGLE_LEG_LOSS_USDC: Decimal = Decimal("200") # 单腿亏损阈值放宽（之前$50）
    MAX_OPEN_ORDERS: int = 10           # 最多同时10笔挂单（之前4笔太少）
    MAX_ORDERS_PER_HOUR: int = 400      # 每小时最多400次（288场×每场最多下2次=576，留余量）
    MAX_ORDERS_PER_ROUND: int = 2       # 每场最多2次，保持不变
    CIRCUIT_BREAKER_LOSS_STREAK: int = 5  # 连续5场亏损才熔断（之前3场太敏感）
    CIRCUIT_BREAKER_PAUSE_MIN: int = 15   # 熔断暂停15分钟（之前30分钟太长）

    # Chainlink on Polygon
    POLYGON_RPC_WS: str = os.getenv(
        "POLYGON_RPC_WS",
        "wss://polygon-mainnet.g.alchemy.com/v2/demo"
    )
    CHAINLINK_BTC_USD: str = "0xc907E116054Ad103354f2D350FD2514433D57F6f"
    CHAINLINK_ABI = [
        {
            "inputs": [],
            "name": "latestRoundData",
            "outputs": [
                {"name": "roundId", "type": "uint80"},
                {"name": "answer", "type": "int256"},
                {"name": "startedAt", "type": "uint256"},
                {"name": "updatedAt", "type": "uint256"},
                {"name": "answeredInRound", "type": "uint80"},
            ],
            "stateMutability": "view",
            "type": "function",
        }
    ]

    # Binance WebSocket
    BINANCE_WS: str = "wss://stream.binance.com:9443/ws/btcusdt@trade"


cfg = Config()


# ─────────────────────────────────────────────
# 状态枚举
# ─────────────────────────────────────────────
class BotState(Enum):
    IDLE = "idle"
    MONITORING = "monitoring"   # 场1：观察中
    READY = "ready"             # 偏差正常，准备场2挂单
    ACTIVE = "active"           # 已挂单，等待成交
    PAUSED = "paused"           # 偏差过大，暂停
    CIRCUIT_BREAK = "circuit_break"  # 熔断，强制停止
    STOPPED = "stopped"


# ─────────────────────────────────────────────
# 持仓 & 订单追踪
# ─────────────────────────────────────────────
@dataclass
class RoundPosition:
    round_id: str
    up_order_id: Optional[str] = None
    down_order_id: Optional[str] = None
    up_filled: bool = False
    down_filled: bool = False

    # ── 价格（每份 USDC，如 0.46）──────────────────
    up_price: Decimal = Decimal("0")
    down_price: Decimal = Decimal("0")

    # ── 份额数量（shares，两侧相同 = 等份额策略）──────
    # 等份额策略：up_size == down_size == target_shares
    # 计算方式：target_shares = budget_usdc / max(up_price, down_price)
    # 再向下取整到 TICK_SIZE（Polymarket 最小单位 0.01 shares）
    up_size: Decimal = Decimal("0")    # Up 侧下单份额
    down_size: Decimal = Decimal("0")  # Down 侧下单份额

    # ── 实际花费 USDC（= price × size，两侧可能略有不同）
    up_cost: Decimal = Decimal("0")    # up_price × up_size
    down_cost: Decimal = Decimal("0")  # down_price × down_size

    open_time: float = field(default_factory=time.time)
    settled: bool = False
    pnl: Decimal = Decimal("0")

    @property
    def total_cost(self) -> Decimal:
        """总投入 USDC"""
        return self.up_cost + self.down_cost

    @property
    def both_filled(self) -> bool:
        return self.up_filled and self.down_filled

    @property
    def single_leg_exposed(self) -> bool:
        return self.up_filled != self.down_filled

    @property
    def expected_profit(self) -> Decimal:
        """
        等份额策略下，无论 Up 还是 Down 结算：
        收回 = target_shares × $1.00
        利润 = target_shares - total_cost
              = up_size × (1 - up_price - down_price)
        """
        if self.both_filled:
            # 两侧 size 相同时，结算收回 up_size × $1
            return self.up_size - self.total_cost
        return Decimal("0")

    @property
    def single_leg_max_loss(self) -> Decimal:
        """单腿成交的最大亏损（另一侧全亏）"""
        if self.up_filled and not self.down_filled:
            return self.up_cost  # Up成交后若结算为Down，亏掉全部Up成本
        if self.down_filled and not self.up_filled:
            return self.down_cost
        return Decimal("0")


# ─────────────────────────────────────────────
# 黑天鹅熔断器
# ─────────────────────────────────────────────
class CircuitBreaker:
    def __init__(self):
        self.daily_loss: Decimal = Decimal("0")
        self.loss_streak: int = 0
        self.orders_this_hour: deque = deque()  # 存timestamp
        self.tripped: bool = False
        self.trip_time: float = 0
        self.trip_reason: str = ""
        self._reset_day = datetime.now(timezone.utc).date()

    def _reset_daily_if_needed(self):
        today = datetime.now(timezone.utc).date()
        if today != self._reset_day:
            log.info(f"新的一天，重置日亏损计数（昨日亏损: ${self.daily_loss}）")
            self.daily_loss = Decimal("0")
            self.loss_streak = 0
            self._reset_day = today

    def record_loss(self, amount: Decimal):
        self._reset_daily_if_needed()
        self.daily_loss += amount
        self.loss_streak += 1
        log.warning(f"记录亏损 ${amount:.2f} | 今日累计 ${self.daily_loss:.2f} | 连亏 {self.loss_streak} 场")
        self._check_trip()

    def record_win(self):
        self.loss_streak = 0

    def record_order(self):
        """记录下单，用于频率限制"""
        now = time.time()
        self.orders_this_hour.append(now)
        # 清理超过1小时的记录
        while self.orders_this_hour and self.orders_this_hour[0] < now - 3600:
            self.orders_this_hour.popleft()

    def can_place_order(self) -> tuple[bool, str]:
        """检查是否可以下单"""
        self._reset_daily_if_needed()

        if self.tripped:
            elapsed = time.time() - self.trip_time
            remain = cfg.CIRCUIT_BREAKER_PAUSE_MIN * 60 - elapsed
            if remain > 0:
                return False, f"熔断中，还需等待 {remain/60:.1f} 分钟（原因: {self.trip_reason}）"
            else:
                log.info("熔断时间已过，自动恢复")
                self.tripped = False
                self.loss_streak = 0

        if self.daily_loss >= cfg.MAX_DAILY_LOSS_USDC:
            return False, f"日亏损已达上限 ${cfg.MAX_DAILY_LOSS_USDC}，今日停止交易"

        # 检查每小时频率
        now = time.time()
        recent = sum(1 for t in self.orders_this_hour if t > now - 3600)
        if recent >= cfg.MAX_ORDERS_PER_HOUR:
            return False, f"每小时下单已达上限 {cfg.MAX_ORDERS_PER_HOUR} 次，防无限下单保护触发"

        return True, "ok"

    def _check_trip(self):
        if self.daily_loss >= cfg.MAX_DAILY_LOSS_USDC:
            self._trip(f"日亏损 ${self.daily_loss:.2f} 超过上限 ${cfg.MAX_DAILY_LOSS_USDC}")
        elif self.loss_streak >= cfg.CIRCUIT_BREAKER_LOSS_STREAK:
            self._trip(f"连续亏损 {self.loss_streak} 场超过阈值 {cfg.CIRCUIT_BREAKER_LOSS_STREAK}")

    def _trip(self, reason: str):
        if not self.tripped:
            self.tripped = True
            self.trip_time = time.time()
            self.trip_reason = reason
            log.error(f"🚨 熔断触发！原因: {reason} | 暂停 {cfg.CIRCUIT_BREAKER_PAUSE_MIN} 分钟")


# ─────────────────────────────────────────────
# 价格数据聚合器
# ─────────────────────────────────────────────
class PriceAggregator:
    def __init__(self):
        self.chainlink_price: Optional[float] = None
        self.chainlink_updated_at: float = 0
        self.binance_price: Optional[float] = None
        self.binance_prices_1s: deque = deque(maxlen=10)   # 最近10次报价
        self.binance_prices_3s: deque = deque(maxlen=30)
        self._lock = asyncio.Lock()

    async def update_chainlink(self, price: float, updated_at: int):
        async with self._lock:
            self.chainlink_price = price
            self.chainlink_updated_at = updated_at
            log.debug(f"Chainlink 更新: ${price:,.2f}")

    async def update_binance(self, price: float):
        async with self._lock:
            self.binance_price = price
            now = time.time()
            self.binance_prices_1s.append((now, price))
            self.binance_prices_3s.append((now, price))

    def is_chainlink_stale(self) -> bool:
        if self.chainlink_updated_at == 0:
            return True
        return time.time() - self.chainlink_updated_at > cfg.CHAINLINK_STALE_SEC

    def binance_1s_move(self) -> float:
        """币安1秒内价格变动幅度"""
        if not self.binance_prices_1s:
            return 0
        now = time.time()
        recent = [p for t, p in self.binance_prices_1s if t > now - 1.0]
        if len(recent) < 2:
            return 0
        return abs(max(recent) - min(recent))

    def binance_3s_move(self) -> float:
        """币安3秒内价格变动幅度"""
        if not self.binance_prices_3s:
            return 0
        now = time.time()
        recent = [p for t, p in self.binance_prices_3s if t > now - 3.0]
        if len(recent) < 2:
            return 0
        return abs(max(recent) - min(recent))

    def compute_delta(self, poly_up_price: float) -> Optional[float]:
        """
        计算 Chainlink 隐含概率 vs Polymarket Up价格 的偏差
        Chainlink价格 → 隐含概率：用价格动量法
        """
        if self.chainlink_price is None or self.binance_price is None:
            return None

        # 用币安价格的5分钟动量估算隐含概率（简化版）
        # 真实生产中应用历史波动率σ做标准化
        raw_move_pct = 0.0
        if self.binance_prices_3s:
            prices = [p for _, p in self.binance_prices_3s]
            if prices:
                oldest = prices[0]
                latest = prices[-1]
                if oldest > 0:
                    raw_move_pct = (latest - oldest) / oldest

        # 将动量映射到 [0.05, 0.95] 的概率
        implied_prob = 0.5 + min(0.45, max(-0.45, raw_move_pct * 50))
        delta = abs(poly_up_price - implied_prob)
        return delta


# ─────────────────────────────────────────────
# 核心套利机器人
# ─────────────────────────────────────────────
class PolymarketArbBot:
    def __init__(self):
        self.state = BotState.IDLE
        self.clob = ClobClient(
            host=cfg.CLOB_HOST,
            chain_id=POLYGON,
            key=cfg.PRIVATE_KEY,
        )
        # EOA/MetaMask 用户必须初始化 API 凭证，否则下单会 401
        self.clob.set_api_creds(self.clob.create_or_derive_api_creds())
        self.w3 = Web3(Web3.HTTPProvider(
            cfg.POLYGON_RPC_WS.replace("wss://", "https://").replace("ws://", "http://")
        ))
        self.chainlink_contract = self.w3.eth.contract(
            address=Web3.to_checksum_address(cfg.CHAINLINK_BTC_USD),
            abi=cfg.CHAINLINK_ABI,
        )
        self.prices = PriceAggregator()
        self.circuit = CircuitBreaker()

        self.current_round: Optional[RoundPosition] = None
        self.cooldown_counter: int = 0
        self.open_orders: dict[str, RoundPosition] = {}
        self.round_order_count: int = 0  # 当前场下单次数

        # 当前场次市场ID
        self.current_market_id: Optional[str] = None
        self.up_token_id: Optional[str] = None
        self.down_token_id: Optional[str] = None

        log.info("机器人初始化完成")

    # ── 辅助：获取当前5分钟窗口时间戳 ───────────────
    def current_window_ts(self) -> int:
        now = int(time.time())
        return now - (now % 300)

    def next_window_ts(self) -> int:
        return self.current_window_ts() + 300

    def seconds_to_close(self) -> int:
        return self.next_window_ts() - int(time.time())

    # ── 获取当前场次的市场信息 ───────────────────────
    async def fetch_current_market(self) -> bool:
        """
        通过 Gamma API 用 slug 查询当前5分钟BTC市场的 token_id。

        CLOB 的 get_markets() 不支持 slug 参数，需要走 Gamma API：
          GET https://gamma-api.polymarket.com/markets?slug=btc-updown-5m-{ts}
        返回的 tokens 字段包含 Up/Down 各自的 token_id，
        token_id 是下单时 OrderArgs 里的 token_id 字段。
        """
        window = self.current_window_ts()
        slug = f"btc-updown-5m-{window}"
        url = f"https://gamma-api.polymarket.com/markets?slug={slug}"

        try:
            ssl_ctx = ssl.create_default_context(cafile=certifi.where())
            async with aiohttp.ClientSession() as session:
                async with session.get(url, ssl=ssl_ctx, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status != 200:
                        log.warning(f"Gamma API 返回 {resp.status}，slug={slug}")
                        return False
                    data = await resp.json()

            # Gamma API 返回列表，取第一个匹配项
            markets = data if isinstance(data, list) else data.get("markets", [])
            if not markets:
                log.warning(f"未找到市场: {slug}，可能尚未创建或已结束")
                return False

            market = markets[0]
            self.current_market_id = market.get("conditionId") or market.get("condition_id", "")

            # tokens 字段：[{"token_id": "...", "outcome": "Up"}, {"token_id": "...", "outcome": "Down"}]
            tokens = market.get("tokens", [])
            self.up_token_id = None
            self.down_token_id = None
            for token in tokens:
                outcome = token.get("outcome", "")
                tid = token.get("token_id") or token.get("tokenId", "")
                if outcome == "Up":
                    self.up_token_id = tid
                elif outcome == "Down":
                    self.down_token_id = tid

            if not self.up_token_id or not self.down_token_id:
                log.warning(f"Token ID 不完整 | Up={self.up_token_id} Down={self.down_token_id}")
                log.debug(f"原始 tokens 数据: {tokens}")
                return False

            log.info(f"✅ 市场已获取: {slug}")
            log.info(f"   Up   token: {self.up_token_id[:16]}...")
            log.info(f"   Down token: {self.down_token_id[:16]}...")
            return True

        except aiohttp.ClientError as e:
            log.error(f"Gamma API 网络错误: {e}")
        except Exception as e:
            log.error(f"获取市场信息失败: {e}", exc_info=True)
        return False

    # ── Chainlink 价格读取 ────────────────────────
    async def poll_chainlink(self):
        """定期从链上读取Chainlink BTC/USD"""
        while self.state != BotState.STOPPED:
            try:
                data = self.chainlink_contract.functions.latestRoundData().call()
                price = data[1] / 1e8  # answer / 10^8
                updated_at = data[3]
                await self.prices.update_chainlink(price, updated_at)

                if self.prices.is_chainlink_stale():
                    log.error("⚠️  Chainlink 价格超过30秒未更新！触发暂停")
                    self._set_state(BotState.PAUSED)

            except Exception as e:
                log.error(f"Chainlink 读取失败: {e}")
            await asyncio.sleep(2)  # 每2秒轮询一次

    # ── 币安 WebSocket ────────────────────────────
    async def binance_ws_feed(self):
        """订阅币安实时成交价"""
        while self.state != BotState.STOPPED:
            try:
                # macOS Python 需要显式传入 certifi 证书，否则 SSL 验证失败
                ssl_ctx = ssl.create_default_context(cafile=certifi.where())
                async with websockets.connect(
                    cfg.BINANCE_WS,
                    ping_interval=20,
                    ssl=ssl_ctx,
                ) as ws:
                    log.info("已连接 Binance WebSocket")
                    async for msg in ws:
                        data = json.loads(msg)
                        price = float(data["p"])
                        await self.prices.update_binance(price)

                        # 快速预警检测
                        move_1s = self.prices.binance_1s_move()
                        move_3s = self.prices.binance_3s_move()

                        if move_3s >= cfg.BINANCE_FAST_PAUSE:
                            log.warning(f"⚡ 币安3秒波动 ${move_3s:.1f} 超阈值，直接触发暂停")
                            self._set_state(BotState.PAUSED)
                            await self._emergency_cancel_all()

                        elif move_1s >= cfg.BINANCE_FAST_WARN:
                            log.warning(f"⚡ 币安1秒波动 ${move_1s:.1f}，快速预警，等Chainlink确认")

                        if self.state == BotState.STOPPED:
                            break

            except Exception as e:
                log.error(f"Binance WS 断开: {e}，5秒后重连")
                await asyncio.sleep(5)

    # ── 实时获取 Polymarket Up 最优买价 ────────────
    def _get_poly_up_price(self) -> float:
        """
        从订单簿获取 Up token 当前最优买价（best_bid）。
        这个价格代表市场当前对"Up结果"的隐含概率估计，
        用于与 Chainlink 隐含概率对比，计算偏差 Δ。
        读取失败时返回 0.5（中性值，不触发任何偏差保护）。
        """
        if not self.up_token_id:
            return 0.5
        try:
            book = self.clob.get_order_book(self.up_token_id)
            bids = book.get("bids", [])
            if bids:
                return float(bids[0]["price"])
        except Exception as e:
            log.debug(f"获取 Up 订单簿失败: {e}")
        return 0.5

    # ── 偏差检测（主循环调用）────────────────────────
    def _check_delta(self, poly_up_price: float) -> tuple[str, float]:
        """
        返回 (action, delta)
        action: "go" | "reduce" | "pause" | "stop"
        """
        if self.prices.is_chainlink_stale():
            return "stop", 0.0

        delta = self.prices.compute_delta(poly_up_price)
        if delta is None:
            return "pause", 0.0

        if delta >= cfg.DELTA_PAUSE:
            return "pause", delta
        elif delta >= cfg.DELTA_WARN:
            return "reduce", delta
        else:
            return "go", delta

    # ── 从订单簿读取最优挂单价 ───────────────────────
    def _get_best_maker_price(self, token_id: str, fallback: Decimal) -> Decimal:
        """
        从 CLOB 订单簿读取当前最优 Maker 挂单价（即最高买单价 best_bid）。
        我们的限价单挂在 buy 侧，报价略低于 best_ask 才能成为 Maker。
        实际策略：取 best_bid（最高买价）作为我们的挂单价，
        或者取 (best_bid + best_ask) / 2 的中间价再往下减 0.01。
        """
        try:
            book = self.clob.get_order_book(token_id)
            bids = book.get("bids", [])   # 格式: [{"price": "0.46", "size": "100"}, ...]
            asks = book.get("asks", [])

            if not bids or not asks:
                log.warning(f"订单簿为空，使用默认价格 {fallback}")
                return fallback

            best_bid = Decimal(bids[0]["price"])   # 最高买价
            best_ask = Decimal(asks[0]["price"])   # 最低卖价

            # 我们挂在 best_bid 处（与现有最高买单同价），作为 Maker 排队等成交
            # 也可以用 best_bid（不抢先），取决于你想要的激进程度
            maker_price = best_bid

            # 价格合理性检查
            if maker_price < cfg.MIN_PRICE_PER_SIDE:
                log.warning(f"订单簿 best_bid={maker_price} 低于最小价格阈值，使用默认值")
                return fallback
            if maker_price > cfg.MAX_PRICE_PER_SIDE:
                log.warning(f"订单簿 best_bid={maker_price} 高于最大价格阈值，使用默认值")
                return fallback

            log.debug(f"Token {token_id[:8]} | bid={best_bid} ask={best_ask} → maker_price={maker_price}")
            return maker_price

        except Exception as e:
            log.warning(f"读取订单簿失败: {e}，使用默认价格 {fallback}")
            return fallback

    # ── USDC → 份数换算 ──────────────────────────────
    @staticmethod
    def _usdc_to_shares(budget_usdc: Decimal, price_per_share: Decimal) -> tuple[Decimal, Decimal]:
        """
        核心换算函数：
          输入：愿意花多少 USDC，每份价格是多少
          输出：(实际下单份数, 实际花费 USDC)

        Polymarket 限价单的 size 字段 = 份数（shares），不是 USDC 金额。
        例：budget=100 USDC, price=0.46/份
          shares = floor(100 / 0.46 / 0.01) * 0.01
                 = floor(217.391... / 0.01) * 0.01
                 = floor(21739.1...) * 0.01
                 = 21739 * 0.01
                 = 217.39 份
          实际花费 = 217.39 × 0.46 = $99.9994 USDC（不超预算）

        向下取整确保不超出预算，0.01 是 Polymarket 最小单位。
        """
        if price_per_share <= 0:
            raise ValueError(f"价格必须大于0，得到: {price_per_share}")

        tick = cfg.SHARES_PRECISION  # 0.01

        # shares = floor(budget / price, tick精度)
        raw_shares = budget_usdc / price_per_share
        shares = (raw_shares / tick).to_integral_value(rounding="ROUND_DOWN") * tick

        actual_cost = shares * price_per_share
        return shares, actual_cost

    # ── 下单（双边）────────────────────────────────
    async def place_both_sides(self, size_multiplier: float = 1.0) -> bool:
        """
        在Up和Down两侧同时挂Maker限价单。

        核心流程：
          1. 从订单簿读取 Up / Down 当前最优 Maker 价格
          2. 校验双边合计价格 ≤ TARGET_SPREAD_MAX
          3. 用 USDC 预算换算出两侧各自的份数（shares）
          4. 等份额：两侧下相同份数（取较小值），确保对称
          5. 下单，记录实际花费

        size_multiplier: 1.0=正常仓位, 0.5=缩仓50%
        """
        if not self.up_token_id or not self.down_token_id:
            log.error("Token ID 未获取，跳过")
            return False

        # ── 黑天鹅检查 ────────────────────────────
        can, reason = self.circuit.can_place_order()
        if not can:
            log.warning(f"下单被阻止: {reason}")
            return False

        if self.round_order_count >= cfg.MAX_ORDERS_PER_ROUND:
            log.warning(f"本场下单次数已达上限 {cfg.MAX_ORDERS_PER_ROUND}，不再追单")
            return False

        if len(self.open_orders) >= cfg.MAX_OPEN_ORDERS:
            log.warning(f"挂单数已达上限 {cfg.MAX_OPEN_ORDERS}，等待清仓")
            return False

        # ── 步骤1：从订单簿读取最优 Maker 挂单价 ────
        up_price = self._get_best_maker_price(self.up_token_id, cfg.UP_PRICE_DEFAULT)
        down_price = self._get_best_maker_price(self.down_token_id, cfg.DOWN_PRICE_DEFAULT)

        # ── 步骤2：校验价差 ──────────────────────────
        total_price = up_price + down_price
        if total_price > cfg.TARGET_SPREAD_MAX:
            log.warning(
                f"双边合计价 {total_price:.4f} > 上限 {cfg.TARGET_SPREAD_MAX}，"
                f"（Up={up_price} Down={down_price}），跳过本场"
            )
            return False

        # ── 步骤3：USDC 预算 → 份数换算 ─────────────
        #
        # 等份额策略：两侧份数相同
        # 为保证两侧 USDC 花费不超预算，用"较贵的那一侧"来计算份数上限
        # 再用该份数乘以"较便宜的那一侧"的价格，得到两侧实际花费
        #
        budget = cfg.ORDER_SIZE_USDC * Decimal(str(size_multiplier))
        budget = min(budget, cfg.MAX_USDC_PER_SIDE)  # 绝对上限保护

        # 用价格较高的一侧作为约束（price 越高，同样 budget 能买的 shares 越少）
        # 等份额：两侧 shares 相同 → 用 max(price) 限制 shares
        constraining_price = max(up_price, down_price)
        target_shares, _ = self._usdc_to_shares(budget, constraining_price)

        if target_shares < cfg.MIN_SHARES:
            log.warning(
                f"换算后份数 {target_shares} 小于最小份数 {cfg.MIN_SHARES}，"
                f"（预算=${budget}, 价格={constraining_price}），跳过"
            )
            return False

        # 两侧实际花费
        up_cost = target_shares * up_price
        down_cost = target_shares * down_price
        total_cost = up_cost + down_cost
        expected_profit = (Decimal("1") - up_price - down_price) * target_shares

        log.info(
            f"📊 挂单参数计算完成：\n"
            f"   Up  : {target_shares} 份 × ${up_price}/份 = ${up_cost:.4f} USDC\n"
            f"   Down: {target_shares} 份 × ${down_price}/份 = ${down_cost:.4f} USDC\n"
            f"   合计价格: ${up_price + down_price:.4f}/份\n"
            f"   总投入: ${total_cost:.4f} USDC\n"
            f"   预期利润: ${expected_profit:.4f} USDC（若双边成交）"
        )

        # ── 步骤4：费率设置 ──────────────────────────────
        # Maker 挂单费率为 0（Polymarket Maker 免手续费）
        # 动态加密市场的 Taker 费率由公式 Fee=C×0.25×(p×(1-p))² 决定
        # 我们是 Maker，fee_rate_bps 填 0 即可
        fee_up = 0
        fee_dn = 0

        # ── 步骤5：构建 RoundPosition & 下单 ─────────
        round_id = str(self.current_window_ts())
        pos = RoundPosition(
            round_id=round_id,
            up_price=up_price,
            down_price=down_price,
            up_size=target_shares,
            down_size=target_shares,
            up_cost=up_cost,
            down_cost=down_cost,
        )

        try:
            # ── Up 侧限价买单 ────────────────────────
            # OrderArgs.size = 份数（shares），不是 USDC
            # OrderArgs.price = 每份价格（0~1 之间的小数）
            up_order = OrderArgs(
                token_id=self.up_token_id,
                price=float(up_price),        # 每份价格，如 0.46
                size=float(target_shares),    # 份数，如 217.39
                side=BUY,
                order_type=OrderType.GTC,     # Good-Till-Cancelled，即 Maker 限价单
                fee_rate_bps=fee_up,          # 必须包含费率字段，否则订单被拒
            )
            up_resp = self.clob.create_and_post_order(up_order)
            pos.up_order_id = up_resp.get("orderID")
            self.circuit.record_order()
            log.info(
                f"✅ Up 挂单成功 | "
                f"价格=${up_price}/份 | 份数={target_shares} | "
                f"花费≈${up_cost:.2f} USDC | ID={pos.up_order_id}"
            )

            # ── Down 侧限价买单 ──────────────────────
            down_order = OrderArgs(
                token_id=self.down_token_id,
                price=float(down_price),
                size=float(target_shares),    # 与 Up 侧相同份数 = 等份额策略
                side=BUY,
                order_type=OrderType.GTC,
                fee_rate_bps=fee_dn,
            )
            down_resp = self.clob.create_and_post_order(down_order)
            pos.down_order_id = down_resp.get("orderID")
            self.circuit.record_order()
            log.info(
                f"✅ Down 挂单成功 | "
                f"价格=${down_price}/份 | 份数={target_shares} | "
                f"花费≈${down_cost:.2f} USDC | ID={pos.down_order_id}"
            )

            self.current_round = pos
            self.open_orders[round_id] = pos
            self.round_order_count += 1

            log.info(
                f"📋 双边挂单完成 | "
                f"总投入=${total_cost:.2f} | "
                f"每份利润=${Decimal('1') - up_price - down_price:.4f} | "
                f"预期总利润=${expected_profit:.4f}"
            )
            return True

        except Exception as e:
            log.error(f"下单失败: {e}")
            # Up 成功但 Down 失败 → 立即撤 Up，防止单腿敞口
            if pos.up_order_id and not pos.down_order_id:
                log.warning("Down侧下单失败，撤销已成功的Up侧，避免单腿敞口")
                await self._cancel_order(pos.up_order_id)
            return False

    # ── 撤单 ──────────────────────────────────────
    async def _cancel_order(self, order_id: str):
        try:
            self.clob.cancel_order(order_id)
            log.info(f"🗑️  撤单成功: {order_id}")
        except Exception as e:
            log.error(f"撤单失败 {order_id}: {e}")

    async def _cancel_current_round(self):
        """撤销当前场所有挂单"""
        if not self.current_round:
            return
        pos = self.current_round
        tasks = []
        if pos.up_order_id and not pos.up_filled:
            tasks.append(self._cancel_order(pos.up_order_id))
        if pos.down_order_id and not pos.down_filled:
            tasks.append(self._cancel_order(pos.down_order_id))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _emergency_cancel_all(self):
        """紧急撤销所有挂单（黑天鹅触发）"""
        log.warning("🚨 紧急撤单！撤销所有开放挂单")
        try:
            self.clob.cancel_all()
            log.info("全部挂单已撤销")
        except Exception as e:
            log.error(f"批量撤单失败: {e}")
            # 逐个撤
            for pos in list(self.open_orders.values()):
                await self._cancel_order(pos.up_order_id or "")
                await self._cancel_order(pos.down_order_id or "")

    # ── 检查成交状态 ──────────────────────────────
    async def _check_fill_status(self):
        """检查当前场次订单成交情况"""
        if not self.current_round:
            return
        pos = self.current_round
        try:
            if pos.up_order_id and not pos.up_filled:
                order = self.clob.get_order(pos.up_order_id)
                if order.get("status") == "MATCHED":
                    pos.up_filled = True
                    log.info(f"✅ Up 侧成交")

            if pos.down_order_id and not pos.down_filled:
                order = self.clob.get_order(pos.down_order_id)
                if order.get("status") == "MATCHED":
                    pos.down_filled = True
                    log.info(f"✅ Down 侧成交")

        except Exception as e:
            log.error(f"查询订单状态失败: {e}")

    # ── T-60s 收盘前处理 ───────────────────────────
    async def _pre_close_handler(self):
        """收盘前60秒处理单腿敞口"""
        if not self.current_round:
            return
        pos = self.current_round
        await self._check_fill_status()

        if pos.both_filled:
            log.info("✅ 双边均已成交，等待结算")
            return

        if pos.single_leg_exposed:
            exposed_side = "Up" if pos.up_filled else "Down"
            exposed_cost = pos.up_cost if pos.up_filled else pos.down_cost
            exposed_shares = pos.up_size if pos.up_filled else pos.down_size
            log.warning(
                f"⚠️  单腿敞口！{exposed_side} 已成交 {exposed_shares} 份 "
                f"花费 ${exposed_cost:.2f} USDC，另一侧未成交"
            )
            # 撤销未成交侧
            await self._cancel_current_round()
            # 最坏情况：已成交侧结算为 0（另一边赢），亏掉全部成本
            max_loss = pos.single_leg_max_loss
            log.warning(f"单腿最大亏损估计: ${max_loss:.2f} USDC")
            if max_loss > cfg.MAX_SINGLE_LEG_LOSS_USDC:
                log.error(f"单腿亏损 ${max_loss:.2f} 超阈值 ${cfg.MAX_SINGLE_LEG_LOSS_USDC}，触发熔断计数")
                self.circuit.record_loss(max_loss)
            else:
                log.warning(f"单腿亏损 ${max_loss:.2f} 在可接受范围内，不触发熔断")
            return

        # 两侧均未成交 → 直接全部撤单
        log.info("两侧均未成交，收盘前撤单")
        await self._cancel_current_round()

    # ── 结算后处理 ────────────────────────────────
    async def _post_settle_handler(self):
        """结算后更新盈亏"""
        if not self.current_round:
            return
        pos = self.current_round
        if pos.both_filled:
            profit = pos.expected_profit
            if profit > 0:
                self.circuit.record_win()
                log.info(f"💰 本场盈利 +${profit:.4f}")
            else:
                self.circuit.record_loss(abs(profit))
                log.warning(f"📉 本场亏损 -${abs(profit):.4f}")
        pos.settled = True
        if pos.round_id in self.open_orders:
            del self.open_orders[pos.round_id]
        self.current_round = None

    # ── 状态切换 ──────────────────────────────────
    def _set_state(self, new_state: BotState):
        if self.state != new_state:
            log.info(f"状态变更: {self.state.value} → {new_state.value}")
            self.state = new_state

    # ── 主循环 ────────────────────────────────────
    async def main_loop(self):
        log.info("=" * 60)
        log.info("  Polymarket BTC 5分钟 双边做市套利机器人 启动")
        log.info("  策略：Chainlink主检测 + 币安快速预警 + 多层黑天鹅保护")
        log.info("=" * 60)

        self._set_state(BotState.MONITORING)
        last_window = 0

        while self.state != BotState.STOPPED:
            try:
                now = time.time()
                window = self.current_window_ts()
                seconds_left = self.seconds_to_close()

                # ── 新场次开始 ───────────────────────
                if window != last_window:
                    last_window = window
                    self.round_order_count = 0
                    log.info(f"\n{'='*50}")
                    log.info(f"新场次开始 | 窗口时间: {datetime.fromtimestamp(window).strftime('%H:%M:%S')}")
                    await self._post_settle_handler()
                    await self.fetch_current_market()
                    self._set_state(BotState.MONITORING)
                    self.cooldown_counter = max(0, self.cooldown_counter - 1)

                # ── 熔断检查 ─────────────────────────
                can, reason = self.circuit.can_place_order()
                if not can:
                    if self.state not in (BotState.CIRCUIT_BREAK, BotState.PAUSED):
                        self._set_state(BotState.CIRCUIT_BREAK)
                        await self._emergency_cancel_all()
                        log.error(f"🚨 熔断: {reason}")
                    await asyncio.sleep(10)
                    continue

                # ── 偏差检测：实时获取 Up 最优买价 ──────
                poly_up_price = self._get_poly_up_price()
                action, delta = self._check_delta(poly_up_price)

                # ── 状态机 ───────────────────────────
                if action == "stop":
                    # Chainlink 冻结
                    if self.state != BotState.PAUSED:
                        log.error("Chainlink 预言机异常，暂停所有操作")
                        self._set_state(BotState.PAUSED)
                        await self._emergency_cancel_all()

                elif action == "pause":
                    # 偏差过大
                    if self.state == BotState.ACTIVE:
                        log.warning(f"⛔ 偏差 {delta:.1%} 超阈值，撤单暂停")
                        await self._emergency_cancel_all()
                    self._set_state(BotState.PAUSED)
                    self.cooldown_counter = cfg.COOLDOWN_ROUNDS
                    log.warning(f"暂停 | Δ={delta:.1%} | 需要连续 {cfg.COOLDOWN_ROUNDS} 场偏差正常才恢复")

                elif action in ("go", "reduce"):
                    # 偏差正常或轻微偏离

                    if self.state == BotState.PAUSED:
                        if self.cooldown_counter <= 0:
                            log.info(f"✅ 偏差 {delta:.1%} 已恢复正常，重新进入监控")
                            self._set_state(BotState.MONITORING)
                        else:
                            log.info(f"冷却中，还需 {self.cooldown_counter} 场后恢复 | Δ={delta:.1%}")

                    elif self.state == BotState.MONITORING:
                        # 每场开盘后只要偏差正常就立即挂单，不再等第2场
                        # 挂单窗口：开盘 ~ 收盘前 CANCEL_BEFORE_CLOSE_SEC 秒
                        if seconds_left > cfg.CANCEL_BEFORE_CLOSE_SEC:
                            size_mult = 0.5 if action == "reduce" else 1.0
                            if size_mult < 1.0:
                                log.warning(f"偏差 {delta:.1%} 偏高，缩仓50%挂单")
                            success = await self.place_both_sides(size_multiplier=size_mult)
                            if success:
                                self._set_state(BotState.ACTIVE)
                        else:
                            log.debug(f"距收盘 {seconds_left}s 太短，跳过本场挂单")

                    elif self.state == BotState.ACTIVE:
                        # 挂单中：持续检查成交 & 收盘前保护
                        await self._check_fill_status()

                        if seconds_left <= cfg.CANCEL_BEFORE_CLOSE_SEC:
                            log.info(f"⏰ 距收盘 {seconds_left}s，执行收盘前保护")
                            await self._pre_close_handler()
                            self._set_state(BotState.MONITORING)

                # 日志输出心跳
                if int(now) % 30 == 0:
                    log.info(
                        f"心跳 | 状态={self.state.value} | "
                        f"Δ={delta:.1%} | 距收盘={seconds_left}s | "
                        f"CL=${self.prices.chainlink_price or 0:,.0f} | "
                        f"BN=${self.prices.binance_price or 0:,.0f} | "
                        f"日亏损=${self.circuit.daily_loss:.2f}"
                    )

                await asyncio.sleep(1)

            except Exception as e:
                log.error(f"主循环异常: {e}", exc_info=True)
                await asyncio.sleep(2)

    # ── 启动入口 ──────────────────────────────────
    async def run(self):
        try:
            await asyncio.gather(
                self.main_loop(),
                self.poll_chainlink(),
                self.binance_ws_feed(),
            )
        except KeyboardInterrupt:
            log.info("收到中断信号，安全停止中...")
            self._set_state(BotState.STOPPED)
            await self._emergency_cancel_all()
            log.info("机器人已安全停止")


# ─────────────────────────────────────────────
# 入口
# ─────────────────────────────────────────────
if __name__ == "__main__":
    bot = PolymarketArbBot()
    asyncio.run(bot.run())
