"""Selección de candidatas y señal de pumps.

FASE 3: los indicadores y la puntuación viven en strategy.py como funciones
puras sobre velas CERRADAS (mismo código en vivo y en backtest, fix C2).
Este módulo las reexporta por compatibilidad y analyze() delega en
strategy.compute_signal.
"""
import time
from collections import defaultdict, deque

import exchange
import onchain
import strategy
from config import (
    FUTURES_SPOT_RATIO,
    MAX_CANDIDATES,
    MIN_CHANGE_24H,
    MIN_CHANGE_SHORT,
    MIN_VOLUME_USD,
    ONCHAIN_ENABLED,
    SHORT_WINDOW_MINUTES,
)


class PriceHistory:
    """Recuerda precios recientes para cazar arrancadas antes de que el cambio 24h sea grande."""

    def __init__(self):
        self._data = defaultdict(deque)

    def move(self, t, now: float) -> float:
        q = self._data[(t.exchange, t.market, t.symbol)]
        q.append((now, t.price))
        while now - q[0][0] > SHORT_WINDOW_MINUTES * 60:
            q.popleft()
        return (t.price / q[0][1] - 1) * 100

def select_candidates(tickers: list, history: PriceHistory, now: float = None) -> list:
    """Devuelve (base, mercado principal, mercados del mismo token, movimiento corto %)."""
    now = now or time.time()
    groups, moves = defaultdict(list), {}
    for t in tickers:
        moves[id(t)] = history.move(t, now)
        groups[t.base].append(t)
    found = []
    for base, group in groups.items():
        main = max(group, key=lambda t: t.volume_usd)
        move = moves[id(main)]
        if main.volume_usd >= MIN_VOLUME_USD and (main.change_24h >= MIN_CHANGE_24H or move >= MIN_CHANGE_SHORT):
            same = [t for t in group if abs(t.price / main.price - 1) < 0.05]  # descarta homónimos
            found.append((base, main, same, move))
    found.sort(key=lambda c: max(c[1].change_24h, c[3] * 4), reverse=True)
    return found[:MAX_CANDIDATES]

# FASE 3 (fix C2): indicators/evaluate/_clamp se movieron a strategy.py como
# funciones puras sobre velas CERRADAS (mismo código en vivo y en backtest).
# Se reexportan arriba por compatibilidad (from strategy import evaluate, indicators).

def apply_onchain(sig: dict):
    """Añade liquidez DEX y seguridad del contrato. Un riesgo grave convierte el PUMP en TRAMPA."""
    oc = onchain.lookup(sig["base"], sig["main"].price, sig["market_cap"])
    sig["onchain"] = oc
    if not oc:
        return
    sig["trust_score"] = oc["trust_score"]
    risks, warnings, sig["critical"] = onchain.assess(oc)
    sig["risks"] += risks
    sig["warnings"] += warnings
    if risks:
        sig["kind"] = "TRAMPA"

def severity(sig: dict) -> str:
    """LOW / MEDIUM / HIGH / CRITICAL según riesgos, avisos y Trust Score."""
    trust = sig.get("trust_score")
    if sig.get("critical"):
        return "CRITICAL"
    if sig["risks"] or (trust is not None and trust < 50):
        return "HIGH"
    if len(sig["warnings"]) >= 2 or (trust is not None and trust < 70):
        return "MEDIUM"
    return "LOW"

def analyze(clients: dict, candidate: tuple, market_cap=None):
    base, main, same, move = candidate
    client = clients[main.exchange]
    # FASE 3 (fix C2): SOLO velas CERRADAS. ccxt devuelve la vela en formación
    # como último elemento; se pide una extra y se descarta, así la señal no
    # repinta y es idéntica a la que calcula el backtest (strategy.compute_signal).
    m5 = exchange.candles(client, main.symbol, "5m", 37)[:-1]
    h1 = exchange.candles(client, main.symbol, "1h", 201)[:-1]
    if len(m5) < 13 or len(h1) < 2:
        return None
    book = exchange.order_book(client, main.symbol)
    if not book:
        return None
    swap = main if main.market == "swap" else next((t for t in same if t.market == "swap"), None)
    funding = exchange.funding_rate(clients[swap.exchange], swap.symbol) if swap else None
    confirmed = len({t.exchange for t in same if t.volume_usd >= MIN_VOLUME_USD / 4}) > 1
    result = strategy.compute_signal(m5, h1, book=book, confirmed=confirmed,
                                     change_24h=main.change_24h, volume_usd=main.volume_usd,
                                     funding=funding)
    if result is None:
        return None
    ind = result["ind"]
    score, kind = result["score"], result["kind"]
    risks, warnings = result["risks"], result["warnings"]
    spot_vol = sum(t.volume_usd for t in same if t.market == "spot")
    swap_vol = sum(t.volume_usd for t in same if t.market == "swap")
    fut_ratio = swap_vol / spot_vol if spot_vol and swap_vol else None
    if fut_ratio and fut_ratio > FUTURES_SPOT_RATIO:
        warnings.append(f"Futuros mueven {fut_ratio:.0f}x el volumen spot: subida muy apalancada")
    sig = {**ind, **book, "base": base, "main": main, "markets": same, "move": move,
           "change_24h": main.change_24h, "volume_usd": main.volume_usd, "funding": funding,
           "market_cap": market_cap, "confirmed": confirmed, "score": score, "kind": kind,
           "risks": risks, "warnings": warnings, "fut_ratio": fut_ratio,
           "onchain": None, "trust_score": None, "critical": False}
    if ONCHAIN_ENABLED and kind in ("PUMP", "TRAMPA"):  # solo las que pueden generar aviso
        apply_onchain(sig)
    sig["severity"] = severity(sig)
    return sig
