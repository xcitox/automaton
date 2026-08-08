#!/usr/bin/env python3
"""
BTC Paper Bot — forward-testing en vivo (dinero ficticio, cero riesgo)
======================================================================

A diferencia del backtest (btc_paper_trading.py), este bot NO mira el pasado:
corre de a un "tick" a la vez contra el precio REAL del momento, y persiste
su estado entre corridas. Así se prueba la estrategia contra el futuro,
que es lo único que un backtest no puede hacer.

Estrategias (cada una con su propio capital ficticio):
    1) Buy & Hold  — compra todo en el primer tick y no toca más (la vara).
    2) DCA         — compra 1/12 del capital por semana hasta agotarlo.
    3) Grid        — compra en caídas de 3%, vende lotes en subidas de 3%.

Persistencia:
    data/paper_state.json    estado vivo del bot (posiciones, cash, métricas)
    data/paper_history.csv   una fila por tick (para graficar/analizar luego)

Uso:
    python3 tools/btc_paper_bot.py init --capital 500   # una sola vez
    python3 tools/btc_paper_bot.py tick                 # cada corrida (cron)
    python3 tools/btc_paper_bot.py report               # tabla de resultados

CERO dinero real. Pensado para correr solo (GitHub Action cada 4h).
"""

import argparse
import csv
import json
import os
import sys
import urllib.request
from datetime import datetime, timezone

FEE = 0.001            # 0.1% por operación (comisión típica de exchange)
GRID_STEP = 0.03       # 3% de caída para comprar / subida para vender
GRID_SLOTS = 10        # el capital del grid se divide en 10 lotes
DCA_BUYS = 12          # número total de compras DCA
DCA_EVERY_DAYS = 7.0   # días entre compras DCA

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(os.path.dirname(HERE), "data")
STATE_PATH = os.path.join(DATA_DIR, "paper_state.json")
HISTORY_PATH = os.path.join(DATA_DIR, "paper_history.csv")


# ----------------------------------------------------------------------------
# 1) PRECIO SPOT — varias fuentes; Binance bloquea IPs de USA, así que no está
# ----------------------------------------------------------------------------

def _get_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "paper-bot/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def spot_coingecko():
    j = _get_json("https://api.coingecko.com/api/v3/simple/price"
                  "?ids=bitcoin&vs_currencies=usd")
    return float(j["bitcoin"]["usd"])


def spot_coinbase():
    j = _get_json("https://api.coinbase.com/v2/prices/BTC-USD/spot")
    return float(j["data"]["amount"])


def spot_kraken():
    j = _get_json("https://api.kraken.com/0/public/Ticker?pair=XBTUSD")
    pair = next(iter(j["result"].values()))
    return float(pair["c"][0])


def fetch_spot():
    """Devuelve (precio, nombre_fuente). Lanza RuntimeError si ninguna responde."""
    errors = []
    for name, fn in (("CoinGecko", spot_coingecko),
                     ("Coinbase", spot_coinbase),
                     ("Kraken", spot_kraken)):
        try:
            p = fn()
            if p > 0:
                return p, name
            errors.append(f"{name}: precio invalido ({p})")
        except Exception as e:
            errors.append(f"{name}: {type(e).__name__}: {e}")
    raise RuntimeError("ninguna fuente de precio respondio -> " + "; ".join(errors))


# ----------------------------------------------------------------------------
# 2) ESTADO
# ----------------------------------------------------------------------------

def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def load_state():
    if not os.path.exists(STATE_PATH):
        sys.exit(f"No hay estado en {STATE_PATH}. Corre primero: "
                 f"python3 tools/btc_paper_bot.py init --capital 500")
    with open(STATE_PATH) as f:
        return json.load(f)


def save_state(state):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(STATE_PATH, "w") as f:
        json.dump(state, f, indent=2)


def append_history(row):
    os.makedirs(DATA_DIR, exist_ok=True)
    new = not os.path.exists(HISTORY_PATH)
    with open(HISTORY_PATH, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["timestamp", "price", "source",
                        "buy_hold", "dca", "grid"])
        w.writerow(row)


# ----------------------------------------------------------------------------
# 3) ESTRATEGIAS (un paso por tick, con estado persistente)
# ----------------------------------------------------------------------------

def equity_of(s, price):
    btc = s.get("btc", 0.0) + sum(q for _, q in s.get("lots", []))
    return s["cash"] + btc * price


def step_buy_hold(s, price):
    if s["btc"] == 0.0 and s["cash"] > 0:   # primer tick: compra todo
        fee = s["cash"] * FEE
        s["btc"] = (s["cash"] - fee) / price
        s["fees"] += fee
        s["trades"] += 1
        s["cash"] = 0.0


def step_dca(s, price, ts):
    due = (s["next_buy"] is None
           or (ts - parse_iso(s["next_buy"])).total_seconds() >= 0)
    if due and s["cash"] > 1e-9:
        spend = min(s["chunk"], s["cash"])
        fee = spend * FEE
        s["btc"] += (spend - fee) / price
        s["cash"] -= spend
        s["fees"] += fee
        s["trades"] += 1
        nxt = ts.timestamp() + DCA_EVERY_DAYS * 86400
        s["next_buy"] = datetime.fromtimestamp(nxt, timezone.utc)\
            .strftime("%Y-%m-%dT%H:%M:%SZ")


def step_grid(s, price):
    slot = s["slot_cash"]
    # ¿comprar? cayó >= step desde la referencia y queda cash para un lote
    if price <= s["ref"] * (1 - GRID_STEP) and s["cash"] >= slot - 1e-9:
        fee = slot * FEE
        s["lots"].append([price, (slot - fee) / price])
        s["cash"] -= slot
        s["fees"] += fee
        s["trades"] += 1
        s["ref"] = price
    else:
        # ¿vender? algún lote subió >= step -> tomar ganancia
        for i, (bp, qty) in enumerate(s["lots"]):
            if price >= bp * (1 + GRID_STEP):
                proceeds = qty * price
                fee = proceeds * FEE
                s["cash"] += proceeds - fee
                s["fees"] += fee
                s["trades"] += 1
                s["lots"].pop(i)
                s["ref"] = price
                break


def update_drawdown(s, equity):
    s["peak"] = max(s.get("peak", equity), equity)
    dd = (s["peak"] - equity) / s["peak"] * 100 if s["peak"] > 0 else 0.0
    s["max_dd"] = max(s.get("max_dd", 0.0), dd)


# ----------------------------------------------------------------------------
# 4) COMANDOS
# ----------------------------------------------------------------------------

def cmd_init(capital, force):
    if os.path.exists(STATE_PATH) and not force:
        sys.exit(f"Ya existe {STATE_PATH}. Usa --force para reiniciar "
                 f"(se pierde el forward test acumulado).")
    base = {"fees": 0.0, "trades": 0, "peak": capital, "max_dd": 0.0}
    state = {
        "started": now_iso(),
        "capital": capital,
        "ticks": 0,
        "strategies": {
            "buy_hold": {"cash": capital, "btc": 0.0, **base},
            "dca": {"cash": capital, "btc": 0.0, "chunk": capital / DCA_BUYS,
                    "next_buy": None, **base},
            "grid": {"cash": capital, "lots": [], "ref": None,
                     "slot_cash": capital / GRID_SLOTS, **base},
        },
    }
    if force and os.path.exists(HISTORY_PATH):
        os.remove(HISTORY_PATH)
    save_state(state)
    print(f"Bot inicializado con ${capital:.2f} ficticios por estrategia.")
    print(f"Estado: {STATE_PATH}")
    print("Ahora corre ticks:  python3 tools/btc_paper_bot.py tick")


def cmd_tick():
    state = load_state()
    price, source = fetch_spot()      # si falla, el tick aborta y no toca estado
    ts = datetime.now(timezone.utc)

    st = state["strategies"]
    if st["grid"]["ref"] is None:
        st["grid"]["ref"] = price     # primer tick: fija la referencia del grid

    step_buy_hold(st["buy_hold"], price)
    step_dca(st["dca"], price, ts)
    step_grid(st["grid"], price)

    equities = {}
    for name, s in st.items():
        eq = equity_of(s, price)
        update_drawdown(s, eq)
        equities[name] = eq

    state["ticks"] += 1
    state["last_tick"] = now_iso()
    state["last_price"] = price
    state["last_source"] = source
    save_state(state)
    append_history([now_iso(), f"{price:.2f}", source] +
                   [f"{equities[k]:.2f}" for k in ("buy_hold", "dca", "grid")])

    print(f"[tick {state['ticks']}] BTC ${price:,.2f} ({source})  "
          + "  ".join(f"{k}=${equities[k]:.2f}" for k in equities))


def cmd_report():
    state = load_state()
    cap = state["capital"]
    price = state.get("last_price")
    if price is None:
        sys.exit("Aún no hay ticks. Corre: python3 tools/btc_paper_bot.py tick")
    started = state["started"]
    days = (datetime.now(timezone.utc) - parse_iso(started)).total_seconds() / 86400

    print("=" * 78)
    print(f"  BTC PAPER BOT — forward test EN VIVO  (DINERO FICTICIO)")
    print("=" * 78)
    print(f"  Inicio: {started}   corriendo {days:.1f} días   "
          f"ticks: {state['ticks']}")
    print(f"  Último precio: ${price:,.2f} ({state.get('last_source', '?')}, "
          f"{state.get('last_tick', '?')})")
    print(f"  Capital inicial por estrategia: ${cap:.2f}   "
          f"comisión {FEE*100:.1f}%/op")
    print("-" * 78)
    labels = {"buy_hold": "Buy & Hold", "dca": "DCA", "grid": "Grid"}
    rows = []
    for key, s in state["strategies"].items():
        eq = equity_of(s, price)
        pnl = eq - cap
        pct = pnl / cap * 100
        sign = "+" if pnl >= 0 else ""
        extra = ""
        if key == "dca":
            extra = f"   cash ${s['cash']:.0f}"
        if key == "grid":
            extra = f"   lotes {len(s['lots'])}  cash ${s['cash']:.0f}"
        print(f"  {labels[key]:<12} equity ${eq:8.2f}   "
              f"P&L {sign}${pnl:7.2f} ({sign}{pct:5.1f}%)   "
              f"maxDD -{s['max_dd']:4.1f}%   trades {s['trades']:>3}   "
              f"fees ${s['fees']:.2f}{extra}")
        rows.append((labels[key], eq))
    print("-" * 78)
    best = max(rows, key=lambda r: r[1])
    print(f"  Mejor hasta ahora: {best[0]} (${best[1]:.2f}).")
    print()
    print("  LECTURA HONESTA: esto es un forward test — la única prueba que no")
    print("  se puede maquillar. Dale semanas antes de sacar conclusiones, y")
    print("  recuerda que la vara es Buy & Hold: si el bot no la supera,")
    print("  no aportó valor. Historial completo: data/paper_history.csv")
    print("=" * 78)


def main():
    ap = argparse.ArgumentParser(description="BTC paper bot (forward test, sin dinero real)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_init = sub.add_parser("init", help="crear estado inicial")
    p_init.add_argument("--capital", type=float, default=500.0)
    p_init.add_argument("--force", action="store_true")
    sub.add_parser("tick", help="ejecutar un paso (para cron)")
    sub.add_parser("report", help="mostrar tabla de resultados")
    args = ap.parse_args()

    if args.cmd == "init":
        cmd_init(args.capital, args.force)
    elif args.cmd == "tick":
        cmd_tick()
    elif args.cmd == "report":
        cmd_report()


if __name__ == "__main__":
    main()
