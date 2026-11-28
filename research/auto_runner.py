import argparse, csv, json, os, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone
from pathlib import Path

POOL_ADDRESS = "EQA-X_yo3fzzbDbJ_0bzFWKqtRuZFIRa1sJsveZJ1YpViO3r"
POOL_NAME = "USDT / TON 0.1% (DeDust)"
API_URL = f"https://api.geckoterminal.com/api/v2/networks/ton/pools/{POOL_ADDRESS}/ohlcv/hour?aggregate=1&limit=24&currency=token"
FEE_PCT, SLIP_PCT, GAS_TON = 0.10, 0.1032, 0.08

def send_telegram(text):
    cfg = json.loads(Path("research/tg.json").read_text()) if Path("research/tg.json").exists() else {}; token = os.environ.get("TG_BOT_TOKEN", cfg.get("token", "")).strip()
    chat_id = str(os.environ.get("TG_CHAT_ID", cfg.get("chat_id", ""))).strip()
    if not token or not chat_id:
        print("[TG SKIP] Missing TG_BOT_TOKEN or TG_CHAT_ID")
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text, "parse_mode": "HTML"}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, method="POST"), timeout=15) as r:
            return r.status == 200
    except Exception as e:
        print(f"[TG ERROR] {e}")
        return False

def fetch_latest_ohlcv():
    req = urllib.request.Request(API_URL, headers={"Accept": "application/json;version=20230203", "User-Agent": "Mozilla/5.0"})
    for i in range(4):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())["data"]["attributes"]["ohlcv_list"]
        except urllib.error.HTTPError as e:
            if e.code == 429 and i < 3:
                time.sleep(5 * (i + 1))
                continue
            raise
    return []

def update_csv_and_load(csv_path):
    with csv_path.open("r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames or ["timestamp", "open", "high", "low", "close", "volume"]
        rows = list(reader)
    ts_col = next((c for c in ("timestamp", "ts", "open_time") if c in fields), fields[0])
    by_ts = {}
    for r in rows:
        raw = r.get(ts_col)
        if not raw: continue
        try: ts = int(float(raw))
        except ValueError: ts = int(datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp())
        by_ts[ts] = r
    for item in fetch_latest_ohlcv():
        ts = int(item[0])
        row = {k: "" for k in fields}
        row[ts_col] = str(ts)
        if "datetime_utc" in row: row["datetime_utc"] = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if "pool_address" in row: row["pool_address"] = POOL_ADDRESS
        if "timeframe" in row: row["timeframe"] = "hour1"
        row["open"], row["high"], row["low"], row["close"] = str(item[1]), str(item[2]), str(item[3]), str(item[4])
        if "volume" in row: row["volume"] = str(item[5])
        by_ts[ts] = row
    sorted_ts = sorted(by_ts.keys())
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for ts in sorted_ts: w.writerow(by_ts[ts])
    return [{"ts": ts, "dt": datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
             "open": float(by_ts[ts]["open"]), "high": float(by_ts[ts]["high"]),
             "low": float(by_ts[ts]["low"]), "close": float(by_ts[ts]["close"])} for ts in sorted_ts]

def calc_indicators(candles, ema_p=24, atr_p=14):
    alpha, ema, trs, atr = 2.0 / (ema_p + 1), None, [], None
    for i, c in enumerate(candles):
        ema = c["close"] if ema is None else alpha * c["close"] + (1.0 - alpha) * ema
        c["ema"] = ema
        tr = c["high"] - c["low"] if i == 0 else max(c["high"] - c["low"], abs(c["high"] - candles[i-1]["close"]), abs(c["low"] - candles[i-1]["close"]))
        trs.append(tr)
        if len(trs) == atr_p: atr = sum(trs) / atr_p
        elif len(trs) > atr_p: atr = (atr * (atr_p - 1) + tr) / atr_p
        c["atr"] = atr

def load_state(state_path, deposit, latest_ts):
    if state_path.exists(): return json.loads(state_path.read_text(encoding="utf-8"))
    return {"started_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), "initial_deposit_usd": deposit,
            "cash_usd": deposit, "ton_qty": 0.0, "in_pos": False, "entry_exec_price": 0.0, "entry_atr": 0.0,
            "entry_dt": "", "pending_action": None, "pending_reason": "", "last_processed_ts": latest_ts,
            "total_gas_usd": 0.0, "trades_count": 0, "wins_count": 0}

def append_trade(trades_path, row):
    trades_path.parent.mkdir(parents=True, exist_ok=True)
    header = not trades_path.exists()
    with trades_path.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(row.keys()))
        if header: w.writeheader()
        w.writerow(row)

def run_cycle(data_dir, deposit):
    csv_path = data_dir / "ohlcv" / f"{POOL_ADDRESS}_hour1.csv"
    state_path = data_dir / "paper_state.json"
    trades_path = data_dir / "reports" / "paper_trades.csv"
    candles = update_csv_and_load(csv_path)
    calc_indicators(candles)
    now_ts = int(datetime.now(timezone.utc).timestamp())
    closed = [c for c in candles if c["ts"] < (now_ts - now_ts % 3600)]
    if not closed: return
    state = load_state(state_path, deposit, closed[-1]["ts"])
    side_cost = (FEE_PCT + SLIP_PCT) / 100.0
    events = []
    for i, bar in enumerate(closed):
        if bar["ts"] <= state["last_processed_ts"]: continue
        if state["pending_action"] == "BUY" and not state["in_pos"]:
            op = bar["open"]
            gas = GAS_TON * op
            inv = max(0.0, state["cash_usd"] - gas)
            ep = op * (1.0 + side_cost)
            state.update({"ton_qty": inv / ep, "cash_usd": 0.0, "in_pos": True, "entry_exec_price": ep,
                          "entry_atr": closed[i-1]["atr"], "entry_dt": bar["dt"], "pending_action": None})
            state["total_gas_usd"] += gas
            events.append(f"🟢 <b>BUY</b> {bar["dt"]} UTC @ <code>{ep:.6f}</code> ({state["ton_qty"]:.4f} TON)")
        elif state["pending_action"] == "SELL" and state["in_pos"]:
            op = bar["open"]
            ep = op * (1.0 - side_cost)
            gas = GAS_TON * op
            net = max(0.0, state["ton_qty"] * ep - gas)
            ret = (ep - state["entry_exec_price"]) / state["entry_exec_price"] * 100.0
            state["trades_count"] += 1
            if net > state["ton_qty"] * state["entry_exec_price"]: state["wins_count"] += 1
            append_trade(trades_path, {"pool": POOL_NAME, "entry_dt": state["entry_dt"], "exit_dt": bar["dt"],
                                       "entry_price": round(state["entry_exec_price"], 6), "exit_price": round(ep, 6),
                                       "net_ret_pct": round(ret, 4), "balance_after_usd": round(net, 4),
                                       "exit_reason": state["pending_reason"]})
            events.append(f"🔴 <b>SELL</b> ({state["pending_reason"]}) @ <code>{ep:.6f}</code> ({ret:+.2f}%) | Баланс: <b>${net:.4f}</b>")
            state.update({"cash_usd": net, "ton_qty": 0.0, "in_pos": False, "pending_action": None, "pending_reason": ""})
            state["total_gas_usd"] += gas
        if bar["atr"] is not None:
            if not state["in_pos"] and bar["close"] < bar["ema"] - 2.0 * bar["atr"]:
                state["pending_action"] = "BUY"
                events.append(f"⚡ <b>СИГНАЛ BUY</b>: закрытие {bar["dt"]} UTC по <code>{bar["close"]:.6f}</code>")
            elif state["in_pos"]:
                if bar["close"] >= bar["ema"]:
                    state.update({"pending_action": "SELL", "pending_reason": "MEAN_REVERT_EMA"})
                    events.append(f"⚡ <b>СИГНАЛ SELL (EMA24)</b>: закрытие по <code>{bar["close"]:.6f}</code>")
                elif bar["close"] <= state["entry_exec_price"] - 1.5 * float(state.get("entry_atr", 0.0)):
                    state.update({"pending_action": "SELL", "pending_reason": "STOP_LOSS_ATR"})
                    events.append(f"⚠️ <b>СИГНАЛ SELL (SL)</b>: закрытие по <code>{bar["close"]:.6f}</code>")
        state["last_processed_ts"] = bar["ts"]
    lb = closed[-1]
    trig = lb["ema"] - 2.0 * (lb["atr"] or 0.0)
    eq = state["cash_usd"] if not state["in_pos"] else state["ton_qty"] * lb["close"]
    now_utc = datetime.now(timezone.utc)
    today_str = now_utc.strftime("%Y-%m-%d")

    if now_utc.hour >= 9 and state.get("last_daily_report_date") != today_str:
        pos_status = f"В позиции ({state['ton_qty']:.4f} TON)" if state["in_pos"] else "В USDT (ожидание сигнала)"
        daily_msg = (
            f"🫀 <b>Ежедневный пульс ({POOL_NAME})</b>\n\n"
            f"• Цена TON: <code>{lb['close']:.6f}</code> USDT\n"
            f"• Уровень входа (BUY): <code>{trig:.6f}</code> USDT\n"
            f"• Статус: {pos_status}\n"
            f"• Виртуальный баланс: <b>${eq:.4f}</b>\n"
            f"• Закрыто сделок: {state['trades_count']} (в плюс: {state['wins_count']})"
        )
        if send_telegram(daily_msg):
            state["last_daily_report_date"] = today_str

    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    lb = closed[-1]
    trig = lb["ema"] - 2.0 * (lb["atr"] or 0.0)
    eq = state["cash_usd"] if not state["in_pos"] else state["ton_qty"] * lb["close"]
    print(f"[{datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")} UTC] Close={lb["close"]:.6f} | BuyTrigger={trig:.6f} | InPos={state["in_pos"]} | Equity=${eq:.4f}")
    if events:
        send_telegram(f"📊 <b>Paper Trader ({POOL_NAME})</b>\n\n" + "\n".join(events))

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--data-dir", default="data")
    p.add_argument("--deposit", type=float, default=100.0)
    p.add_argument("--once", action="store_true")
    p.add_argument("--test-tg", action="store_true")
    a = p.parse_args()
    if a.test_tg:
        print("Telegram test sent:", send_telegram("✅ <b>TON Paper Trader подключён.</b>"))
        return
    if a.once:
        run_cycle(Path(a.data_dir), a.deposit)
        return
    print("Starting hourly daemon...")
    while True:
        try: run_cycle(Path(a.data_dir), a.deposit)
        except Exception as e: print(f"[CYCLE ERROR] {e}")
        now = time.time()
        time.sleep(max(10.0, ((int(now) // 3600 + 1) * 3600 + 80) - now))

if __name__ == "__main__": main()
