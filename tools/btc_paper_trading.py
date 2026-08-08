#!/usr/bin/env python3
"""
BTC Paper Trading — simulador honesto (sin dinero real)
========================================================

Qué hace:
  - Baja precios REALES de BTC (Binance, con fallback a Coinbase).
  - Si no hay internet, genera una serie sintética REALISTA (volatilidad tipo BTC).
  - Simula 3 estrategias sobre $500 de capital ficticio:
        1) Buy & Hold   (comprar y no tocar — la vara a superar)
        2) DCA          (comprar un poco cada N días)
        3) Grid         (compra en caídas, vende en subidas — conservador)
  - Cobra comisiones reales (0.1% por operación) como un exchange de verdad.
  - Reporta: resultado final, ganancia/pérdida, drawdown máximo (cuánto llegó
    a caer), número de operaciones y comisiones pagadas.

CERO dinero real. Es un backtest: prueba la estrategia contra el pasado.

Uso:
    python3 btc_paper_trading.py                  # último año, datos reales si hay red
    python3 btc_paper_trading.py --capital 500    # capital inicial
    python3 btc_paper_trading.py --days 365        # cuántos días simular
    python3 btc_paper_trading.py --offline         # forzar datos sintéticos
    python3 btc_paper_trading.py --interval 1d     # velas: 1d, 4h, 1h
"""

import argparse
import json
import math
import random
import sys
import urllib.request
from datetime import datetime, timedelta

FEE = 0.001  # 0.1% por operación (comisión típica de exchange)


# ----------------------------------------------------------------------------
# 1) DATOS DE PRECIO
# ----------------------------------------------------------------------------

def _get_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "paper-trader/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def fetch_coingecko(interval: str, limit: int):
    """
    CoinGecko — funciona globalmente (NO bloquea IPs de USA). Solo diario.
    days>90 devuelve velas diarias automáticamente.
    """
    days = max(2, limit)
    url = (f"https://api.coingecko.com/api/v3/coins/bitcoin/market_chart"
           f"?vs_currency=usd&days={days}")
    prices = _get_json(url).get("prices", [])
    return [(int(ts), float(p)) for ts, p in prices][-limit:]


def fetch_coinbase(interval: str, limit: int):
    """Coinbase Exchange — funciona desde USA. Max ~300 velas por llamada."""
    gran = {"1d": 86400, "4h": 14400, "1h": 3600}.get(interval, 86400)
    url = (f"https://api.exchange.coinbase.com/products/BTC-USD/candles"
           f"?granularity={gran}")
    raw = _get_json(url)
    raw = sorted(raw, key=lambda c: c[0])[-limit:]
    return [(int(c[0]) * 1000, float(c[4])) for c in raw]


def fetch_kraken(interval: str, limit: int):
    """Kraken — funciona desde USA. Devuelve OHLC."""
    mins = {"1d": 1440, "4h": 240, "1h": 60}.get(interval, 1440)
    url = f"https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval={mins}"
    res = _get_json(url).get("result", {})
    rows = next((v for k, v in res.items() if k != "last"), [])
    return [(int(c[0]) * 1000, float(c[4])) for c in rows][-limit:]


def fetch_binance(interval: str, limit: int):
    """Binance.com — BLOQUEA IPs de USA (última opción)."""
    url = (f"https://api.binance.com/api/v3/klines"
           f"?symbol=BTCUSDT&interval={interval}&limit={limit}")
    raw = _get_json(url)
    return [(int(k[0]), float(k[4])) for k in raw]


def synthetic_series(days: int, start_price: float = 60000.0, seed: int = 42):
    """
    Serie sintética con estadísticas parecidas a BTC:
    deriva ligera + volatilidad ~55% anual (movimiento browniano geométrico).
    Determinista (seed fija) para que el resultado sea reproducible.
    """
    rng = random.Random(seed)
    mu = 0.25 / 365.0          # deriva diaria (~+25% anual, optimista)
    sigma = 0.55 / math.sqrt(365)  # vol diaria (~55% anual, realista para BTC)
    price = start_price
    now = datetime.utcnow()
    out = []
    for i in range(days):
        shock = rng.gauss(0, 1)
        price *= math.exp((mu - 0.5 * sigma ** 2) + sigma * shock)
        ts = int((now - timedelta(days=days - i)).timestamp() * 1000)
        out.append((ts, round(price, 2)))
    return out


def load_prices(interval: str, days: int, offline: bool):
    limit = min(days, 1000)
    if not offline:
        # Orden: fuentes que funcionan desde USA primero (CoinGecko/Coinbase/Kraken),
        # Binance de ultimo porque bloquea IPs de USA.
        if interval == "1d":
            sources = [("CoinGecko", fetch_coingecko), ("Coinbase", fetch_coinbase),
                       ("Kraken", fetch_kraken), ("Binance", fetch_binance)]
        else:  # intradia: CoinGecko solo da diario, va al final
            sources = [("Coinbase", fetch_coinbase), ("Kraken", fetch_kraken),
                       ("Binance", fetch_binance), ("CoinGecko", fetch_coingecko)]
        errors = []
        for name, fn in sources:
            try:
                data = fn(interval, limit)
                if data and len(data) >= 2:
                    return data, f"REALES ({name})"
                errors.append(f"{name}: sin datos")
            except Exception as e:
                errors.append(f"{name}: {type(e).__name__}")
        print(f"  [aviso] ninguna fuente respondio -> {'; '.join(errors)}")
    return synthetic_series(limit), "SINTÉTICOS (sin red — solo demostración)"


# ----------------------------------------------------------------------------
# 2) ESTRATEGIAS  (cada una devuelve la curva de patrimonio + métricas)
# ----------------------------------------------------------------------------

def buy_and_hold(prices, capital):
    p0 = prices[0][1]
    btc = (capital * (1 - FEE)) / p0
    equity = [btc * p for _, p in prices]
    return equity, {"trades": 1, "fees": capital * FEE}


def dca(prices, capital, every=7):
    """Compra una porción cada `every` velas hasta agotar el capital."""
    n_buys = max(1, len(prices) // every)
    chunk = capital / n_buys
    cash, btc, fees, trades = capital, 0.0, 0.0, 0
    equity = []
    for i, (_, p) in enumerate(prices):
        if i % every == 0 and cash >= chunk - 1e-9:
            spend = min(chunk, cash)
            fee = spend * FEE
            btc += (spend - fee) / p
            cash -= spend
            fees += fee
            trades += 1
        equity.append(cash + btc * p)
    return equity, {"trades": trades, "fees": fees}


def grid(prices, capital, step=0.03, slots=10):
    """
    Grid conservador: divide el capital en `slots`. Compra cuando el precio
    cae `step` (3%) desde la última compra; vende un slot cuando sube `step`
    desde esa compra. Gana el vaivén, sin apalancamiento.
    """
    slot_cash = capital / slots
    cash = capital
    lots = []           # lista de (precio_compra, cantidad_btc)
    fees, trades = 0.0, 0
    ref = prices[0][1]  # precio de referencia para la próxima compra
    equity = []
    for _, p in prices:
        # ¿comprar? precio cayó >= step desde la referencia y hay cash/slot
        if p <= ref * (1 - step) and cash >= slot_cash - 1e-9:
            fee = slot_cash * FEE
            qty = (slot_cash - fee) / p
            lots.append((p, qty))
            cash -= slot_cash
            fees += fee
            trades += 1
            ref = p
        # ¿vender? algún lote subió >= step -> tomar ganancia
        else:
            for idx, (bp, qty) in enumerate(lots):
                if p >= bp * (1 + step):
                    proceeds = qty * p
                    fee = proceeds * FEE
                    cash += proceeds - fee
                    fees += fee
                    trades += 1
                    lots.pop(idx)
                    ref = p
                    break
        held = sum(q * p for _, q in lots)
        equity.append(cash + held)
    return equity, {"trades": trades, "fees": fees}


# ----------------------------------------------------------------------------
# 3) MÉTRICAS Y REPORTE
# ----------------------------------------------------------------------------

def max_drawdown(equity):
    """Peor caída desde un pico (en %). Mide el 'dolor' de la estrategia."""
    peak, mdd = equity[0], 0.0
    for v in equity:
        peak = max(peak, v)
        mdd = max(mdd, (peak - v) / peak)
    return mdd * 100


def report(name, equity, meta, capital):
    final = equity[-1]
    pnl = final - capital
    pct = pnl / capital * 100
    mdd = max_drawdown(equity)
    sign = "+" if pnl >= 0 else ""
    print(f"  {name:<12} final ${final:8.2f}   "
          f"P&L {sign}${pnl:7.2f} ({sign}{pct:5.1f}%)   "
          f"drawdown -{mdd:4.1f}%   "
          f"trades {meta['trades']:>3}   fees ${meta['fees']:.2f}")
    return {"name": name, "final": final, "pnl": pnl, "pct": pct, "mdd": mdd}


def main():
    ap = argparse.ArgumentParser(description="BTC paper trading (sin dinero real)")
    ap.add_argument("--capital", type=float, default=500.0)
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--interval", default="1d", choices=["1d", "4h", "1h"])
    ap.add_argument("--offline", action="store_true")
    args = ap.parse_args()

    prices, source = load_prices(args.interval, args.days, args.offline)
    p_start, p_end = prices[0][1], prices[-1][1]
    move = (p_end / p_start - 1) * 100

    print("=" * 78)
    print(f"  BTC PAPER TRADING  —  capital inicial ${args.capital:.2f}  (DINERO FICTICIO)")
    print("=" * 78)
    print(f"  Datos: {source}")
    print(f"  Periodo: {len(prices)} velas de {args.interval}   "
          f"BTC ${p_start:,.0f} -> ${p_end:,.0f}  ({'+' if move>=0 else ''}{move:.1f}%)")
    print(f"  Comisión aplicada: {FEE*100:.1f}% por operación")
    print("-" * 78)

    results = []
    results.append(report("Buy & Hold", *buy_and_hold(prices, args.capital), args.capital))
    results.append(report("DCA", *dca(prices, args.capital), args.capital))
    results.append(report("Grid", *grid(prices, args.capital), args.capital))

    print("-" * 78)
    best = max(results, key=lambda r: r["final"])
    worst = min(results, key=lambda r: r["final"])
    print(f"  Mejor: {best['name']} (${best['final']:.2f}).  "
          f"Peor: {worst['name']} (${worst['final']:.2f}).")
    print()
    print("  LECTURA HONESTA:")
    print("  - Si una estrategia no le gana a 'Buy & Hold', el bot no aportó valor:")
    print("    habrías ganado lo mismo comprando y sin hacer nada.")
    print("  - 'drawdown' = cuánto llegó a caer tu cuenta en el peor momento.")
    print("    Un -40% significa que $500 llegaron a valer $300 en el camino.")
    print("  - Esto es UN periodo. Cámbialo (--days, --interval) y verás que el")
    print("    resultado cambia mucho: eso ES el riesgo, no un error del bot.")
    if "SINTÉTICOS" in source:
        print("  - OJO: datos sintéticos (no había red). Corre esto en tu máquina")
        print("    con internet para usar precios reales de BTC.")
    print("=" * 78)


if __name__ == "__main__":
    main()
