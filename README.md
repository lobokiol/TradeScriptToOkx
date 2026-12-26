# TradeScriptToOkx - BTC EMA120 日线滚仓策略机器人

基于 OKX v5 REST API 的 BTC 永续合约（`BTC-USDT-SWAP`）日线趋势滚仓交易脚本，仅依赖 Python 3 标准库（零第三方依赖）。

## 策略逻辑

基于 OKX 已收盘的 UTC 日线（`1Dutc`）执行：

- **牛熊过滤**：收盘价 `> EMA120` 判定为牛市，否则为熊市空仓。
- **趋势信号**：`EMA10 > EMA30`（金叉）且处于牛市时做多；跌破 `EMA120` 或 `EMA10 <= EMA30`（死叉）时全平离场。
- **浮盈滚仓**：底仓名义价值为 `equity * base_notional_mult`（默认 `1.0x`）；持仓期间较上次成交价每上涨 `roll_step_pct`（默认 `15%`）追加 `roll_add_mult`（默认 `0.5x` 初始名义价值），最多 `max_layers`（默认 `3` 层），且受 `max_total_leverage`（默认 `2.5x`）硬杠杆上限约束。
- **风控与运维**：
  - 每次开仓/加仓自动在 OKX 服务器端同步全仓条件硬止损单（默认低于持仓均价 `18%`，标记价格触发，`reduceOnly`）。
  - 单日涨跌幅超过 `50%` 时触发异常行情熔断，中止下单。
  - `PAPER` / `LIVE` 模式下支持与交易所实时持仓对账，本地 `bot_state.json` 丢失时可自动恢复状态。
  - 可选开启 `auto_earn`，空仓时自动将闲置 USDT 申购 OKX 简单赚币，开仓前自动赎回划回交易账户。
  - 支持飞书、企业微信、Server酱、Telegram 推送执行报告与异常告警。

## 文件说明

- `btc_ema120_bot.py`：主交易脚本
- `bot_config.example.json`：配置文件模板（无密钥）

## 快速开始

1. 克隆仓库并复制配置模板：

```bash
git clone https://github.com/lobokiol/TradeScriptToOkx.git
cd TradeScriptToOkx
cp bot_config.example.json bot_config.json
```

2. 编辑 `bot_config.json`：

- `mode`：
  - `NOTIFY_ONLY`（默认）：仅拉取行情计算信号并推送通知，不下单
  - `PAPER`：OKX 模拟盘自动下单（自动携带 `x-simulated-trading: 1`）
  - `LIVE`：OKX 实盘自动下单
- 按需填写 `okx`（`api_key` / `secret_key` / `passphrase`）、`notify` 推送配置及 `proxy_url`。

> **安全提示**：`bot_config.json`、`bot_state.json`、`bot_run.log` 均已加入 `.gitignore`，请勿将含真实 API 密钥的配置文件提交到公开仓库。建议先在 `NOTIFY_ONLY` 和 `PAPER` 模式下充分验证后再切至 `LIVE`。

3. 手动运行测试：

```bash
python3 btc_ema120_bot.py
# 如当日 UTC 日线已执行过，可加 --force 强制重跑
python3 btc_ema120_bot.py --force
```

4. 定时任务示例（Linux `crontab`，每天 UTC 00:05 / 北京时间 08:05 执行）：

```cron
5 0 * * * /usr/bin/python3 /path/to/TradeScriptToOkx/btc_ema120_bot.py >> /path/to/TradeScriptToOkx/cron.log 2>&1
```
