import base64
import datetime
import hashlib
import hmac
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "bot_config.json")
STATE_PATH = os.path.join(BASE_DIR, "bot_state.json")
LOG_PATH = os.path.join(BASE_DIR, "bot_run.log")
OKX_BASE = "https://www.okx.com"


def log(msg: str):
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{now}] {msg}"
    print(line, flush=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def build_opener(proxy_url: str):
    if proxy_url:
        handler = urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        return urllib.request.build_opener(handler)
    return urllib.request.build_opener()


def http_json(
    opener,
    method: str,
    url: str,
    headers: Optional[Dict[str, str]] = None,
    body: Optional[str] = None,
    retries: int = 5,
    timeout: int = 15,
) -> dict:
    last_err = None
    req_headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data = body.encode("utf-8") if body is not None else None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
            with opener.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            last_err = RuntimeError(f"HTTP {e.code}: {err_body}")
            time.sleep(0.8 * (attempt + 1))
        except Exception as e:
            last_err = e
            time.sleep(0.8 * (attempt + 1))
    raise last_err


class OkxClient:
    def __init__(self, cfg: dict):
        self.mode = cfg.get("mode", "NOTIFY_ONLY").upper()
        self.opener = build_opener(cfg.get("proxy_url", ""))
        okx_cfg = cfg.get("okx", {})
        self.api_key = okx_cfg.get("api_key", "").strip()
        self.secret_key = okx_cfg.get("secret_key", "").strip()
        self.passphrase = okx_cfg.get("passphrase", "").strip()

    def _sign_headers(self, method: str, request_path: str, body: str = "") -> Dict[str, str]:
        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        prehash = f"{ts}{method.upper()}{request_path}{body}"
        mac = hmac.new(self.secret_key.encode("utf-8"), prehash.encode("utf-8"), hashlib.sha256)
        sign = base64.b64encode(mac.digest()).decode("utf-8")
        headers = {
            "OK-ACCESS-KEY": self.api_key,
            "OK-ACCESS-SIGN": sign,
            "OK-ACCESS-TIMESTAMP": ts,
            "OK-ACCESS-PASSPHRASE": self.passphrase,
            "Content-Type": "application/json",
        }
        if self.mode == "PAPER":
            headers["x-simulated-trading"] = "1"
        return headers

    def public_get(self, path: str) -> dict:
        res = http_json(self.opener, "GET", OKX_BASE + path)
        if res.get("code") != "0":
            raise RuntimeError(f"OKX public error: {res}")
        return res

    def private_req(self, method: str, path: str, payload: Optional[dict] = None) -> dict:
        if not (self.api_key and self.secret_key and self.passphrase):
            raise RuntimeError(f"Mode={self.mode} requires okx api_key / secret_key / passphrase in bot_config.json")
        body = json.dumps(payload, separators=(",", ":")) if payload is not None else ""
        headers = self._sign_headers(method, path, body)
        res = http_json(self.opener, method, OKX_BASE + path, headers=headers, body=body if body else None)
        if res.get("code") != "0":
            raise RuntimeError(f"OKX private error ({path}): {res}")
        return res

    def fetch_confirmed_daily(self, inst_id: str, min_bars: int = 260) -> List[dict]:
        by_ts: Dict[int, dict] = {}
        tz_utc = datetime.timezone.utc
        # Latest 100
        res = self.public_get(f"/api/v5/market/candles?instId={inst_id}&bar=1Dutc&limit=100")
        for r in res.get("data", []):
            if len(r) > 8 and r[8] == "1":
                ts = int(r[0])
                by_ts[ts] = {
                    "ts": ts,
                    "date": datetime.datetime.fromtimestamp(ts / 1000, tz=tz_utc).strftime("%Y-%m-%d"),
                    "open": float(r[1]),
                    "high": float(r[2]),
                    "low": float(r[3]),
                    "close": float(r[4]),
                }
        # Backfill older pages until min_bars
        pages = 0
        while len(by_ts) < min_bars and pages < 6:
            oldest = min(by_ts.keys())
            time.sleep(0.15)
            res = self.public_get(f"/api/v5/market/history-candles?instId={inst_id}&bar=1Dutc&limit=100&after={oldest}")
            batch = res.get("data", [])
            if not batch:
                break
            added = 0
            for r in batch:
                if len(r) > 8 and r[8] == "1":
                    ts = int(r[0])
                    if ts not in by_ts:
                        by_ts[ts] = {
                            "ts": ts,
                            "date": datetime.datetime.fromtimestamp(ts / 1000, tz=tz_utc).strftime("%Y-%m-%d"),
                            "open": float(r[1]),
                            "high": float(r[2]),
                            "low": float(r[3]),
                            "close": float(r[4]),
                        }
                        added += 1
            pages += 1
            if added == 0:
                break
        return [by_ts[k] for k in sorted(by_ts.keys())]

    def get_ct_val(self, inst_id: str) -> float:
        res = self.public_get(f"/api/v5/public/instruments?instType=SWAP&instId={inst_id}")
        return float(res["data"][0]["ctVal"])  # BTC-USDT-SWAP -> 0.01 BTC per contract

    def get_usdt_equity(self) -> float:
        res = self.private_req("GET", "/api/v5/account/balance?ccy=USDT")
        details = res["data"][0].get("details", [])
        if not details:
            return float(res["data"][0].get("totalEq", 0.0))
        return float(details[0].get("eq", 0.0))

    def get_swap_long_pos(self, inst_id: str) -> Tuple[float, float]:
        """Returns (contracts_sz, avg_px) for net/long position."""
        res = self.private_req("GET", f"/api/v5/account/positions?instType=SWAP&instId={inst_id}")
        for p in res.get("data", []):
            pos_sz = float(p.get("pos", "0") or 0)
            pos_side = p.get("posSide", "net")
            if pos_sz > 0 and pos_side in ("net", "long"):
                return pos_sz, float(p.get("avgPx", "0") or 0)
        return 0.0, 0.0

    def ensure_leverage(self, inst_id: str, leverage: int, td_mode: str):
        self.private_req(
            "POST",
            "/api/v5/account/set-leverage",
            {"instId": inst_id, "lever": str(leverage), "mgnMode": td_mode},
        )

    def place_market_buy(self, inst_id: str, sz_contracts: int, td_mode: str) -> dict:
        payload = {
            "instId": inst_id,
            "tdMode": td_mode,
            "side": "buy",
            "ordType": "market",
            "sz": str(sz_contracts),
        }
        return self.private_req("POST", "/api/v5/trade/order", payload)

    def close_all_long(self, inst_id: str, td_mode: str) -> dict:
        payload = {
            "instId": inst_id,
            "mgnMode": td_mode,
            "autoCxl": True,
        }
        return self.private_req("POST", "/api/v5/trade/close-position", payload)

    def cancel_all_conditional_sl(self, inst_id: str):
        res = self.private_req(
            "GET",
            f"/api/v5/trade/orders-algo-pending?instType=SWAP&instId={inst_id}&ordType=conditional",
        )
        pending = res.get("data", [])
        if not pending:
            return
        cancel_list = [{"algoId": p["algoId"], "instId": inst_id} for p in pending if p.get("algoId")]
        if cancel_list:
            self.private_req("POST", "/api/v5/trade/cancel-algos", cancel_list)

    def sync_exchange_hard_sl(self, inst_id: str, td_mode: str, hard_sl_pct: float) -> str:
        """Cancel old conditional SL and place a fresh server-side reduceOnly mark-price SL for full position."""
        if hard_sl_pct <= 0:
            return ""
        self.cancel_all_conditional_sl(inst_id)
        pos_sz, avg_px = self.get_swap_long_pos(inst_id)
        if pos_sz <= 0 or avg_px <= 0:
            return ""
        sl_px = round(avg_px * (1.0 - hard_sl_pct), 1)
        payload = {
            "instId": inst_id,
            "tdMode": td_mode,
            "side": "sell",
            "ordType": "conditional",
            "reduceOnly": True,
            "sz": str(int(pos_sz)) if pos_sz == int(pos_sz) else str(pos_sz),
            "slTriggerPx": str(sl_px),
            "slTriggerPxType": "mark",
            "slOrdPx": "-1",
        }
        self.private_req("POST", "/api/v5/trade/order-algo", payload)
        return f"已更新OKX端硬止损 @ {sl_px:,.1f} (均价-{hard_sl_pct*100:.0f}%, 数量{pos_sz}张)"

    def get_funding_usdt(self) -> float:
        res = self.private_req("GET", "/api/v5/asset/balances?ccy=USDT")
        data = res.get("data", [])
        return float(data[0].get("availBal", "0") or 0) if data else 0.0

    def get_savings_usdt(self) -> float:
        res = self.private_req("GET", "/api/v5/finance/savings/balance?ccy=USDT")
        data = res.get("data", [])
        return float(data[0].get("amt", "0") or 0) if data else 0.0

    def transfer_usdt(self, amt: float, from_acct: str, to_acct: str):
        """acct: '6'=Funding, '18'=Trading"""
        if amt < 1.0:
            return
        self.private_req(
            "POST",
            "/api/v5/asset/transfer",
            {"ccy": "USDT", "amt": f"{amt:.2f}", "from": from_acct, "to": to_acct},
        )

    def savings_op(self, amt: float, side: str, rate: str = "0.01"):
        """side: 'purchase' or 'redempt'"""
        if amt < 1.0:
            return
        payload = {"ccy": "USDT", "amt": f"{amt:.2f}", "side": side}
        if side == "purchase":
            payload["rate"] = rate
        self.private_req("POST", "/api/v5/finance/savings/purchase-redempt", payload)

    def park_idle_usdt_to_earn(self) -> str:
        """Move idle trading USDT -> Funding -> Simple Earn."""
        try:
            tr_eq = self.get_usdt_equity()
            move_amt = math.floor(max(0.0, tr_eq - 5.0))
            if move_amt >= 10.0:
                self.transfer_usdt(move_amt, "18", "6")
                time.sleep(1.0)
            fund_avail = math.floor(self.get_funding_usdt())
            if fund_avail >= 10.0:
                self.savings_op(fund_avail, "purchase")
                return f"已自动申购简单赚币 {fund_avail:,.0f} U"
            return "无多余闲置U需申购赚币"
        except Exception as e:
            return f"自动转赚币跳过(不影响交易): {e}"

    def recall_usdt_from_earn(self) -> str:
        """Redeem Simple Earn -> Funding -> Trading account before opening position."""
        try:
            sav_amt = self.get_savings_usdt()
            if sav_amt >= 1.0:
                self.savings_op(sav_amt, "redempt")
                time.sleep(2.0)
            fund_avail = self.get_funding_usdt()
            if fund_avail >= 1.0:
                self.transfer_usdt(fund_avail, "6", "18")
                time.sleep(1.0)
                return f"已自动从赚币/资金账户召回 {fund_avail:,.2f} U 至交易账户"
            return "无需从赚币召回"
        except Exception as e:
            return f"自动召回赚币异常: {e}"


def ema_last(vals: List[float], period: int) -> float:
    k = 2.0 / (period + 1)
    e = vals[0]
    for v in vals[1:]:
        e = v * k + e * (1.0 - k)
    return e


def send_notifications(cfg: dict, title: str, content: str):
    nc = cfg.get("notify", {})
    opener = build_opener(cfg.get("proxy_url", ""))
    full_text = f"{title}\n{content}"

    if nc.get("feishu_webhook"):
        try:
            body = json.dumps({"msg_type": "text", "content": {"text": full_text}})
            http_json(opener, "POST", nc["feishu_webhook"], {"Content-Type": "application/json"}, body, retries=2)
        except Exception as e:
            log(f"Feishu notify failed: {e}")

    if nc.get("wecom_webhook"):
        try:
            body = json.dumps({"msgtype": "text", "text": {"content": full_text}})
            http_json(opener, "POST", nc["wecom_webhook"], {"Content-Type": "application/json"}, body, retries=2)
        except Exception as e:
            log(f"WeCom notify failed: {e}")

    if nc.get("serverchan_sendkey"):
        try:
            url = f"https://sctapi.ftqq.com/{nc['serverchan_sendkey']}.send"
            body = urllib.parse.urlencode({"title": title, "desp": content})
            http_json(opener, "POST", url, {"Content-Type": "application/x-www-form-urlencoded"}, body, retries=2)
        except Exception as e:
            log(f"ServerChan notify failed: {e}")

    if nc.get("telegram_bot_token") and nc.get("telegram_chat_id"):
        try:
            url = f"https://api.telegram.org/bot{nc['telegram_bot_token']}/sendMessage"
            body = json.dumps({"chat_id": nc["telegram_chat_id"], "text": full_text})
            http_json(opener, "POST", url, {"Content-Type": "application/json"}, body, retries=2)
        except Exception as e:
            log(f"Telegram notify failed: {e}")


def load_state() -> dict:
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {
        "last_done_bar_date": "",
        "in_position": False,
        "layers": 0,
        "init_notional_usdt": 0.0,
        "last_fill_px": 0.0,
    }


def save_state(state: dict):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


def main():
    force_run = "--force" in sys.argv
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    mode = cfg.get("mode", "NOTIFY_ONLY").upper()
    inst_id = cfg.get("inst_id", "BTC-USDT-SWAP")
    td_mode = cfg.get("td_mode", "cross")
    leverage = int(cfg.get("leverage", 3))
    base_mult = float(cfg.get("base_notional_mult", 1.0))
    roll_step = float(cfg.get("roll_step_pct", 0.15))
    roll_mult = float(cfg.get("roll_add_mult", 0.50))
    max_layers = int(cfg.get("max_layers", 3))
    max_total_lev = float(cfg.get("max_total_leverage", 2.5))
    hard_sl_pct = float(cfg.get("exchange_hard_sl_pct", 0.18))
    auto_earn = bool(cfg.get("auto_earn", False))

    client = OkxClient(cfg)
    state = load_state()

    bars = client.fetch_confirmed_daily(inst_id, min_bars=260)
    if len(bars) < 130:
        raise RuntimeError(f"K线数量不足 ({len(bars)} < 130)，中止执行以防误判")
    last_bar = bars[-1]
    prev_bar = bars[-2]
    # Data sanity guard: abort if single-day move > 50% (likely bad feed)
    day_chg = abs(last_bar["close"] / prev_bar["close"] - 1.0)
    if day_chg > 0.50:
        raise RuntimeError(f"检测到异常日涨跌幅 {day_chg*100:.1f}% ({prev_bar['close']} -> {last_bar['close']})，触发熔断中止下单")
    bar_date = last_bar["date"]

    if state.get("last_done_bar_date") == bar_date and not force_run:
        log(f"[SKIP] Daily bar {bar_date} already processed. Exiting cleanly.")
        return

    closes = [b["close"] for b in bars]
    c = last_bar["close"]
    e10 = ema_last(closes, 10)
    e30 = ema_last(closes, 30)
    e120 = ema_last(closes, 120)

    is_bull = c > e120
    is_golden = e10 > e30
    want_long = is_bull and is_golden

    # Sync real equity / position if in PAPER or LIVE (self-healing if bot_state.json was lost)
    ct_val = client.get_ct_val(inst_id)
    earn_note = ""
    if mode in ("PAPER", "LIVE"):
        pos_sz, avg_px = client.get_swap_long_pos(inst_id)
        in_pos = pos_sz > 0
        if not in_pos and state["in_position"]:
            state["in_position"] = False
            state["layers"] = 0
            state["init_notional_usdt"] = 0.0
            state["last_fill_px"] = 0.0
        elif in_pos and not state["in_position"]:
            # Self-heal: exchange has a live long position but local state was missing
            est_notional = pos_sz * ct_val * avg_px
            state["in_position"] = True
            state["layers"] = max(1, int(state.get("layers", 1)))
            state["init_notional_usdt"] = est_notional
            state["last_fill_px"] = avg_px
            log(f"[SELF-HEAL] 检测到交易所已有 {pos_sz} 张多单 (均价 {avg_px:,.1f})，已自动恢复本地状态")
        if auto_earn and not in_pos and want_long:
            earn_note = client.recall_usdt_from_earn()
        equity = client.get_usdt_equity()
        if not in_pos and auto_earn:
            equity += client.get_funding_usdt() + client.get_savings_usdt()
    else:
        equity = float(cfg.get("virtual_equity_usdt", 10000.0))
        in_pos = bool(state["in_position"])
        pos_sz, avg_px = 0.0, state.get("last_fill_px", 0.0)

    action_summary = "今日无交易操作（继续保持当前状态）"

    if not in_pos:
        if want_long:
            notional = equity * base_mult
            contracts = int(math.floor(notional / (c * ct_val)))
            if contracts >= 1:
                sl_note = ""
                if mode in ("PAPER", "LIVE"):
                    client.ensure_leverage(inst_id, leverage, td_mode)
                    client.place_market_buy(inst_id, contracts, td_mode)
                    time.sleep(1.5)
                    sl_note = " | " + client.sync_exchange_hard_sl(inst_id, td_mode, hard_sl_pct)
                elif hard_sl_pct > 0:
                    sl_note = f" | 建议OKX端挂硬止损 @ {c*(1-hard_sl_pct):,.1f} (-{hard_sl_pct*100:.0f}%)"
                state["in_position"] = True
                state["layers"] = 1
                state["init_notional_usdt"] = notional
                state["last_fill_px"] = c
                action_summary = (
                    f"【触发开多 - 第1层底仓】买入 {contracts} 张 ({contracts * ct_val:.4f} BTC, "
                    f"名义约 {contracts * ct_val * c:,.0f} U) @ ~{c:,.1f}{sl_note}"
                )
            else:
                action_summary = f"【信号开多但余额不足 1 张】当前权益 {equity:,.2f} U"
        else:
            if mode in ("PAPER", "LIVE") and auto_earn:
                earn_note = client.park_idle_usdt_to_earn()
            regime_str = "熊市(收盘<EMA120)" if not is_bull else "牛市回调(EMA10<EMA30)"
            action_summary = f"【保持空仓吃U理财】当前处于 {regime_str}"
    else:
        if not want_long:
            if mode in ("PAPER", "LIVE"):
                client.cancel_all_conditional_sl(inst_id)
                client.close_all_long(inst_id, td_mode)
                if auto_earn:
                    time.sleep(1.5)
                    earn_note = client.park_idle_usdt_to_earn()
            old_layers = state.get("layers", 1)
            state["in_position"] = False
            state["layers"] = 0
            state["init_notional_usdt"] = 0.0
            state["last_fill_px"] = 0.0
            reason = "跌破EMA120转熊" if not is_bull else "EMA10死叉EMA30"
            action_summary = f"【触发全平离场】原因: {reason}，已平掉全部 {old_layers} 层多仓"
        else:
            layers = int(state.get("layers", 1))
            last_px = float(state.get("last_fill_px", c))
            gain_since_last = (c - last_px) / last_px if last_px > 0 else 0.0
            if layers < max_layers and gain_since_last >= roll_step:
                add_notional = float(state.get("init_notional_usdt", equity * base_mult)) * roll_mult
                # Hard leverage cap guard (never exceed max_total_lev)
                cur_notional = pos_sz * ct_val * c if mode in ("PAPER", "LIVE") else float(state.get("init_notional_usdt", 0.0)) * layers
                room = max(0.0, equity * max_total_lev - cur_notional)
                add_notional = min(add_notional, room)
                contracts = int(math.floor(add_notional / (c * ct_val)))
                if contracts >= 1:
                    sl_note = ""
                    if mode in ("PAPER", "LIVE"):
                        client.ensure_leverage(inst_id, leverage, td_mode)
                        client.place_market_buy(inst_id, contracts, td_mode)
                        time.sleep(1.5)
                        sl_note = " | " + client.sync_exchange_hard_sl(inst_id, td_mode, hard_sl_pct)
                    elif hard_sl_pct > 0:
                        sl_note = f" | 建议更新OKX端硬止损(按新均价-{hard_sl_pct*100:.0f}%)"
                    state["layers"] = layers + 1
                    state["last_fill_px"] = c
                    action_summary = (
                        f"【触发浮盈滚仓 - 第{layers+1}层】较上次加仓涨 {gain_since_last*100:+.1f}% >= {roll_step*100:.0f}%，"
                        f"追加 {contracts} 张 ({contracts * ct_val:.4f} BTC, 约 {contracts * ct_val * c:,.0f} U) @ ~{c:,.1f}{sl_note}"
                    )
            else:
                next_px = last_px * (1.0 + roll_step)
                next_info = f"下次滚仓价: {next_px:,.1f}" if layers < max_layers else "已满3层封顶"
                action_summary = f"【继续持有多单({layers}层)】较上次入场 {gain_since_last*100:+.1f}% | {next_info}"

    if earn_note:
        action_summary += f" | 理财: {earn_note}"
    state["last_done_bar_date"] = bar_date
    save_state(state)

    report = (
        f"模式: {mode} | 日线日期(UTC): {bar_date}\n"
        f"BTC 收盘: {c:,.1f} | EMA10: {e10:,.1f} | EMA30: {e30:,.1f} | EMA120: {e120:,.1f}\n"
        f"牛熊判定: {'牛市(>EMA120)' if is_bull else '熊市(<EMA120)'} | 均线: {'金叉' if is_golden else '死叉'}\n"
        f"账户权益: {equity:,.2f} U | 当前持仓层数: {state['layers']} 层\n"
        f"执行结果: {action_summary}"
    )
    log("\n" + report)
    send_notifications(cfg, f"[BTC日线滚仓-{mode}] {bar_date}", report)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        err_msg = f"脚本运行异常: {exc}"
        log(err_msg)
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                send_notifications(json.load(f), "[BTC日线滚仓-告警]", err_msg)
        sys.exit(1)
