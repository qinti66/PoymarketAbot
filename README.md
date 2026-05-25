# PoymarketAbot 项目说明

## 项目简介

`PoymarketAbot` 是一个用于 Polymarket BTC 5 分钟涨跌市场的自动化双边做市套利机器人。

它的目标是在 Polymarket 的 `BTC Up/Down 5m` 市场中，同时在 `Up` 和 `Down` 两侧挂 Maker 限价买单。当两侧都以较低合计价格成交时，利用结算时其中一侧必定归零、另一侧归一的机制获得价差收益。

项目核心文件是：

- `bot.py`：机器人主程序
- `requirements.txt`：Python 依赖列表
- `.env`：本地环境变量配置，包含私钥等敏感信息，不应提交到 GitHub
- `.gitignore`：忽略 `.env`、虚拟环境、日志等文件

## 项目主要做什么

该机器人主要完成以下工作：

- 自动识别当前 Polymarket BTC 5 分钟市场
- 查询当前市场的 `Up` / `Down` token id
- 从 Polymarket CLOB 订单簿读取最优挂单价格
- 同时在 `Up` 和 `Down` 两侧挂 Maker 限价买单
- 使用 Chainlink BTC/USD 价格作为主价格参考
- 使用 Binance BTCUSDT WebSocket 作为快速波动预警
- 在极端波动、预言机异常、亏损过大等情况下自动暂停或撤单
- 在收盘前自动撤销未成交挂单，降低单腿敞口风险
- 将运行日志输出到终端和 `arb_bot.log`

## 策略逻辑概览

### 核心套利思路

Polymarket 的 BTC 5 分钟市场一般有两个结果：

- `Up`：BTC 在该 5 分钟周期结束时上涨
- `Down`：BTC 在该 5 分钟周期结束时下跌或未上涨

如果机器人可以同时买入相同份数的 `Up` 和 `Down`：

```text
Up 成本 = Up 价格 × 份数
Down 成本 = Down 价格 × 份数
总成本 = (Up 价格 + Down 价格) × 份数
结算回收 = 1.00 × 份数
利润 = 份数 × (1.00 - Up价格 - Down价格)
```

因此当：

```text
Up价格 + Down价格 < 1.00
```

且两边都成交时，理论上存在正收益空间。

当前代码中设置的双边价格上限为：

```text
TARGET_SPREAD_MAX = 0.94
```

也就是只有当 `Up价格 + Down价格 <= 0.94` 时才会尝试挂单。

### Maker 双边挂单

机器人不是直接吃单，而是尝试做 Maker：

- 从订单簿读取 `best_bid`
- 在 `best_bid` 位置挂买单
- 两侧下相同份数
- 使用 GTC 限价单

相关代码位置：

- `PolymarketArbBot._get_best_maker_price()`
- `PolymarketArbBot.place_both_sides()`

### 等份额策略

机器人不是让两侧投入完全相同 USDC，而是让两侧买入相同份数。

这样结算时，无论 `Up` 赢还是 `Down` 赢，回收金额都是：

```text
成交份数 × 1 USDC
```

为了避免超预算，程序使用较贵的一侧价格计算最大可买份数。

示例：

```text
ORDER_SIZE_USDC = 100
Up价格 = 0.46
Down价格 = 0.45
较贵价格 = 0.46
份数 = floor(100 / 0.46, 0.01) = 217.39
Up花费 = 217.39 × 0.46 ≈ 100.00
Down花费 = 217.39 × 0.45 ≈ 97.83
总投入 ≈ 197.83
结算回收 = 217.39
理论利润 ≈ 19.56
```

## 数据来源

### Polymarket Gamma API

用于获取当前 BTC 5 分钟市场信息。

请求格式：

```text
https://gamma-api.polymarket.com/markets?slug=btc-updown-5m-{timestamp}
```

机器人根据当前时间计算 5 分钟窗口时间戳，然后拼接市场 slug。

### Polymarket CLOB API

用于：

- 读取订单簿
- 创建订单
- 查询订单状态
- 撤单
- 批量撤单

依赖库：

```text
py-clob-client
```

### Chainlink BTC/USD

用于读取 Polygon 链上的 BTC/USD 预言机价格。

当前合约地址：

```text
0xc907E116054Ad103354f2D350FD2514433D57F6f
```

用途：

- 判断价格是否陈旧
- 与 Polymarket 隐含概率做偏差检查
- Chainlink 超时未更新时暂停交易

### Binance BTCUSDT WebSocket

WebSocket 地址：

```text
wss://stream.binance.com:9443/ws/btcusdt@trade
```

用途：

- 获取快速成交价格
- 检测 1 秒和 3 秒内的急速波动
- 触发预警或暂停

## 状态机说明

机器人内部使用 `BotState` 管理运行状态。

| 状态 | 含义 |
| --- | --- |
| `IDLE` | 初始空闲状态 |
| `MONITORING` | 正在监控市场，等待挂单条件 |
| `READY` | 预留状态，当前代码中基本未使用 |
| `ACTIVE` | 已经挂单，正在等待成交或收盘前处理 |
| `PAUSED` | 因偏差、预言机异常或波动过大暂停 |
| `CIRCUIT_BREAK` | 熔断状态，停止下单并等待恢复 |
| `STOPPED` | 程序停止 |

主循环位于：

```text
PolymarketArbBot.main_loop()
```

同时运行三个异步任务：

```text
self.main_loop()
self.poll_chainlink()
self.binance_ws_feed()
```

## 风控机制

### 价格偏差保护

机器人会比较 Polymarket 的 `Up` 隐含价格与外部价格推导概率之间的偏差。

配置项：

```text
DELTA_WARN = 0.08
DELTA_PAUSE = 0.15
```

含义：

- 偏差小于 8%：正常下单
- 偏差大于等于 8%：缩仓 50%
- 偏差大于等于 15%：暂停并撤单

### Binance 快速波动保护

配置项：

```text
BINANCE_FAST_WARN = 50.0
BINANCE_FAST_PAUSE = 150.0
```

含义：

- 1 秒内波动超过 50 美元：输出快速预警
- 3 秒内波动超过 150 美元：暂停并紧急撤单

### 收盘前撤单

配置项：

```text
CANCEL_BEFORE_CLOSE_SEC = 15
```

含义：

距离 5 分钟市场收盘还剩 15 秒时：

- 检查订单成交状态
- 双边都成交：等待结算
- 单腿成交：撤销另一侧并记录风险
- 两侧都未成交：全部撤单

### 熔断机制

相关配置：

```text
MAX_DAILY_LOSS_USDC = 500
MAX_SINGLE_LEG_LOSS_USDC = 200
MAX_OPEN_ORDERS = 10
MAX_ORDERS_PER_HOUR = 400
MAX_ORDERS_PER_ROUND = 2
CIRCUIT_BREAKER_LOSS_STREAK = 5
CIRCUIT_BREAKER_PAUSE_MIN = 15
```

触发条件包括：

- 单日亏损达到上限
- 连续亏损场次达到阈值
- 每小时下单次数超过阈值
- 单腿敞口风险超过阈值

## 环境变量说明

`.env` 文件需要和 `bot.py` 放在同一目录下。

当前代码会读取以下环境变量：

| 变量名 | 必填 | 作用 | 默认值 |
| --- | --- | --- | --- |
| `POLYMARKET_PRIVATE_KEY` | 是 | Polymarket 钱包私钥，用于签名和下单 | 无 |
| `POLYGON_RPC_WS` | 否 | Polygon RPC WebSocket 或 HTTPS 地址 | `wss://polygon-mainnet.g.alchemy.com/v2/demo` |
| `ORDER_SIZE_USDC` | 否 | 每侧基础预算 USDC | `100` |
| `MAX_USDC_PER_SIDE` | 否 | 每侧最大投入 USDC | `200` |
| `UP_PRICE` | 否 | Up 价格默认回退值 | `0.46` |
| `DOWN_PRICE` | 否 | Down 价格默认回退值 | `0.46` |
| `MAX_DAILY_LOSS` | 否 | 最大单日亏损 USDC | `500` |

示例 `.env`：

```bash
POLYMARKET_PRIVATE_KEY=你的钱包私钥
POLYGON_RPC_WS=wss://polygon-mainnet.g.alchemy.com/v2/你的key
ORDER_SIZE_USDC=100
MAX_USDC_PER_SIDE=200
UP_PRICE=0.46
DOWN_PRICE=0.46
MAX_DAILY_LOSS=500
```

重要提示：

- `.env` 包含私钥，不能上传到 GitHub
- 当前项目已通过 `.gitignore` 忽略 `.env`
- 不要把私钥写进 `bot.py`
- 运行前请确认钱包中有足够资金和 Polymarket 交易权限

## 安装方法

### 1. 进入项目目录

```bash
cd /Users/qin/Desktop/Code/Coin/PoymarketAbot
```

### 2. 创建虚拟环境

```bash
python3 -m venv venv
```

### 3. 激活虚拟环境

macOS / Linux：

```bash
source venv/bin/activate
```

### 4. 安装依赖

```bash
pip install -r requirements.txt
```

## 启动方式

确认 `.env` 已配置后，运行：

```bash
python bot.py
```

正常启动后，终端会看到类似日志：

```text
Polymarket BTC 5分钟 双边做市套利机器人 启动
策略：Chainlink主检测 + 币安快速预警 + 多层黑天鹅保护
已连接 Binance WebSocket
新场次开始
```

机器人会持续运行，直到手动停止。

## 停止方式

在终端按：

```text
Ctrl + C
```

程序捕获中断后会尝试：

- 切换到 `STOPPED` 状态
- 紧急撤销所有开放挂单
- 输出安全停止日志

## 日志文件

程序会同时输出日志到：

- 终端
- `arb_bot.log`

`arb_bot.log` 已被 `.gitignore` 忽略，不会上传到 GitHub。

常见日志含义：

| 日志 | 含义 |
| --- | --- |
| `市场已获取` | 成功找到当前 5 分钟市场 |
| `挂单参数计算完成` | 已计算双边价格、份数和预期利润 |
| `Up 挂单成功` | Up 侧订单提交成功 |
| `Down 挂单成功` | Down 侧订单提交成功 |
| `双边挂单完成` | 两侧订单都已提交 |
| `偏差超阈值` | 外部价格与 Polymarket 价格偏离较大 |
| `紧急撤单` | 风控触发，正在撤销订单 |
| `单腿敞口` | 一侧成交，另一侧未成交，存在风险 |

## 常见问题

### 1. 启动时报缺少环境变量

错误类似：

```text
缺少必填环境变量: POLYMARKET_PRIVATE_KEY
```

原因：

- `.env` 不存在
- `.env` 不在 `bot.py` 同目录
- 变量名拼错
- 私钥为空

解决：

- 检查 `.env` 文件
- 确认包含 `POLYMARKET_PRIVATE_KEY=...`

### 2. Chainlink 读取失败

可能原因：

- RPC 地址不可用
- Alchemy demo 节点限制
- 网络连接异常
- Polygon RPC 服务不稳定

建议：

- 使用自己的 Alchemy、Infura 或其他 Polygon RPC
- 将 `POLYGON_RPC_WS` 配置成可靠节点

### 3. Binance WebSocket 断开

程序会自动 5 秒后重连。

如果频繁断开，通常是：

- 本地网络不稳定
- Binance WebSocket 被网络环境限制
- SSL 证书问题

项目已使用 `certifi` 处理 macOS 常见 SSL 验证问题。

### 4. 下单失败或 401

可能原因：

- 私钥错误
- 钱包未授权或未完成 Polymarket 交易配置
- CLOB API 凭证派生失败
- 钱包余额不足
- 网络请求失败

代码中已经调用：

```text
self.clob.set_api_creds(self.clob.create_or_derive_api_creds())
```

用于 EOA / MetaMask 用户初始化 API 凭证。

### 5. 找不到当前市场

日志可能出现：

```text
未找到市场: btc-updown-5m-{timestamp}
```

可能原因：

- 当前 5 分钟市场尚未创建
- Gamma API 延迟
- slug 规则变化
- Polymarket 该市场临时不可用

程序会在下一轮继续尝试。

## 当前项目结构

```text
PoymarketAbot/
├── bot.py              # 核心机器人代码
├── requirements.txt    # Python 依赖
├── README.md           # 项目说明文档
├── .env                # 本地敏感配置，不提交
├── .gitignore          # Git 忽略规则
├── arb_bot.log         # 运行日志，不提交
└── venv/               # Python 虚拟环境，不提交
```

## 部署到 GitHub

当前项目已经配置 Git，并推送到：

```text
https://github.com/qinti66/PoymarketAbot.git
```

当前远程分支：

```text
main -> origin/main
```

后续修改后可以使用：

```bash
git status
git add .
git commit -m "Update project documentation"
git push
```

注意：

- 提交前一定要确认 `.env` 没有进入暂存区
- 可以用 `git status --short` 检查将要提交的文件

## 重要风险提示

这是一个真实交易机器人，存在资金损失风险。

主要风险包括：

- 双边订单无法同时成交，产生单腿敞口
- 市场剧烈波动导致挂单成交后价格反转
- Polymarket 订单簿流动性不足
- Chainlink 或 Binance 数据延迟
- RPC、API、WebSocket 网络异常
- 私钥泄露导致资产被盗
- 策略参数不适合当前市场环境
- 程序异常、进程中断或机器断网导致无法及时撤单

使用建议：

- 先用很小资金测试
- 不要在未理解代码逻辑前大额运行
- 保持 `.env` 私钥安全
- 运行时持续观察日志
- 根据真实成交情况调整参数
- 不要把该策略视为无风险套利

## 快速启动 checklist

运行前确认：

- Python 依赖已安装
- `.env` 已配置 `POLYMARKET_PRIVATE_KEY`
- `POLYGON_RPC_WS` 可用
- 钱包有足够 USDC 或相关交易资金
- Polymarket 账户可以正常交易
- 理解单腿成交风险
- `.env` 未提交到 GitHub

启动命令：

```bash
source venv/bin/activate
python bot.py
```

停止命令：

```text
Ctrl + C
```
