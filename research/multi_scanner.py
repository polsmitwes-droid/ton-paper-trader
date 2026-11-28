import json, os, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE_POOLS = [
    {"id": "EQA-X_yo3fzzbDbJ_0bzFWKqtRuZFIRa1sJsveZJ1YpViO3r", "name": "DeDust TON/USDT 0.1%", "fee": 0.001},
    {"id": "EQD8TJ8xEWB1SpnRE4d89YO3jl0W0EiBnNS4IBaHaUmdfizE", "name": "STON.fi TON/USDT", "fee": 0.002},
]

def api_get(url: str) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "TONMultiScanner/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())

def send_tg(text: str) -> None:
    tok = os.environ.get("TG_BOT_TOKEN", "").strip()
    cid = os.environ.get("TG_CHAT_ID", "").strip()
    if not tok or not cid:
        return
    data = urllib.parse.urlencode({"chat_id": cid, "text": text[:4000], "parse_mode": "HTML"}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{tok}/sendMessage", data=data), timeout=15)
    except Exception as e:
        print(f"[TG ERR] {e}")

def discover_top_pools() -> list[dict]:
    pools = {p["id"]: p for p in BASE_POOLS}
    try:
        data = api_get("https://api.geckoterminal.com/api/v2/networks/ton/pools?page=1")
        for item in data.get("data", [])[:12]:
            pid = item.get("attributes", {}).get("address", "")
            name = item.get("attributes", {}).get("name", "")
            liq = float(item.get("attributes", {}).get("reserve_in_usd") or 0)
            if pid and pid not in pools and liq >= 250_000 and ("USDT" in name or "TON" in name):
                dex = item.get("relationships", {}).get("dex", {}).get("data", {}).get("id", "DEX")
                pools[pid] = {"id": pid, "name": f"{dex} {name}", "fee": 0.002}
            if len(pools) >= 5:
                break
    except Exception as e:
        print(f"[DISCOVER WARN] {e}")
    return list(pools.values())

def fetch_ohlcv(pool_id: str) -> list[dict]:
    url = f"https://api.geckoterminal.com/api/v2/networks/ton/pools/{pool_id}/ohlcv/hour?aggregate=1&limit=100&currency=usd"
    raw = api_get(url).get("data", {}).get("attributes", {}).get("ohlcv_list", [])
    rows = [{"ts": int(r[0]), "o": float(r[1]), "h": float(r[2]), "l": float(r[3]), "c": float(r[4])} for r in raw]
    rows.sort(key=lambda x: x["ts"])
    return rows[:-1] if len(rows) > 1 else rows

def calc_indicators(rows: list[dict]) -> dict | None:
    if len(rows) < 30:
        return None
    ema, trs, atr, alpha = None, [], None, 2.0 / 25.0
    for i, r in enumerate(rows):
        ema = r["c"] if ema is None else alpha * r["c"] + (1.0 - alpha) * ema
        tr = (r["h"] - r["l"]) if i == 0 else max(r["h"] - r["l"], abs(r["h"] - rows[i - 1]["c"]), abs(r["l"] - rows[i - 1]["c"]))
        trs.append(tr)
        if len(trs) == 14:
            atr = sum(trs) / 14.0
        elif len(trs) > 14:
            atr = (atr * 13.0 + tr) / 14.0
    last = rows[-1]
    trig = ema - 2.0 * atr
    return {"close": last["c"], "ema": ema, "atr": atr, "trig": trig, "ts": last["ts"]}

def main() -> None:
    state_path = Path("data/multi_state.json")
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {
        "cash_usd": 100.0,
        "positions": {},
        "trades_count": 0,
        "wins_count": 0,
        "total_gas_usd": 0.0
    }
    pools = discover_top_pools()
    snapshots, alerts = [], []
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    for p in pools:
        pid = p["id"]
        try:
            rows = fetch_ohlcv(pid)
            ind = calc_indicators(rows)
            time.sleep(0.4)
        except Exception as e:
            print(f"[POOL ERR] {p['name']}: {e}")
            continue
        if not ind:
            continue

        pos = state["positions"].get(pid)
        price = ind["close"]

        if pos:
            tp = pos["entry"] + 1.5 * pos["atr"]
            sl = pos["entry"] - 2.0 * pos["atr"]
            if price >= tp or price <= sl:
                proceeds = pos["qty"] * price * (1.0 - p["fee"]) - 0.08
                pnl_usd = proceeds - pos["cost_usd"]
                state["cash_usd"] += proceeds
                state["trades_count"] += 1
                state["total_gas_usd"] += 0.08
                if pnl_usd > 0:
                    state["wins_count"] += 1
                del state["positions"][pid]
                tag = "TAKE PROFIT" if price >= tp else "STOP LOSS"
                alerts.append(f"🔴 <b>SELL ({tag})</b> · {p['name']}\nЦена: <code>{price:.6f}</code> | PnL: <b>{pnl_usd:+.2f}$</b>")
                pos = None
        elif price < ind["trig"] and state["cash_usd"] >= 25.0 and len(state["positions"]) < 4:
            alloc = 25.0
            qty = ((alloc - 0.08) * (1.0 - p["fee"])) / price
            state["cash_usd"] -= alloc
            state["total_gas_usd"] += 0.08
            pos = {"name": p["name"], "entry": price, "qty": qty, "cost_usd": alloc, "atr": ind["atr"]}
            state["positions"][pid] = pos
            alerts.append(f"🟢 <b>BUY</b> · {p['name']}\nВход: <code>{price:.6f}</code> (порог {ind['trig']:.6f}) | Сумма: $25")

        gap_pct = ((price - ind["trig"]) / price) * 100.0
        snapshots.append({
            "id": pid,
            "name": p["name"],
            "price": round(price, 6),
            "trig": round(ind["trig"], 6),
            "gap_pct": round(gap_pct, 2),
            "in_pos": bool(pos),
            "pos_val": round(pos["qty"] * price, 4) if pos else 0.0
        })
        print(f"[{p['name']}] price={price:.6f} trig={ind['trig']:.6f} gap={gap_pct:.2f}% in_pos={bool(pos)}")

    total_eq = state["cash_usd"] + sum(s["pos_val"] for s in snapshots)
    state["updated_at"] = now_str
    state["total_equity_usd"] = round(total_eq, 4)
    state["snapshots"] = snapshots
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    if alerts:
        send_tg("📡 <b>TON Multi-Pool Scanner</b>\n\n" + "\n\n".join(alerts) + f"\n\nПортфель: <b>${total_eq:.2f}</b>")

if __name__ == "__main__":
    main()
