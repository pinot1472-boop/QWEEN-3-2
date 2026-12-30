"""Backtest honesto (FASE 3).

Principios (reglas 2, 7 y 10 del encargo; defectos C2/C3 de AUDITORIA.md):
- La señal es strategy.compute_signal sobre velas CERRADAS: exactamente el mismo
  código que el vivo. Sin lookahead: la señal de la vela t solo usa velas <= t
  y la entrada se ejecuta en el OPEN de la vela t+1 (más slippage).
- Costes: comisión taker en entrada y salida, slippage en bps a ambos lados y
  funding cada 8h mientras hay posición (los longs pagan si es positivo; si el
  histórico de funding no está disponible, costo constante configurable). Si SL
  y TP caen en la misma vela, cuenta SL (conservador).
- Sizing idéntico al vivo: riesgo RISK_PER_TRADE_PCT del equity por operación
  según la distancia al SL, con los caps de posiciones/exposición de FASE 2.
- Símbolos y regímenes elegidos A PRIORI sin mirar resultados de la estrategia:
  símbolos = top volumen 24h en el momento de ejecutar (se documenta);
  regímenes = BTC clasificado por su SMA de 30 días (criterio exógeno).
- IS/OOS por tiempo (70/30) y arnés walk-forward (parámetros fijos en FASE 3;
  la FASE 4 enchufará sobre él la selección de parámetros).
- Informe honesto (BACKTEST_REPORT.md): si la estrategia pierde dinero o no
  cumple los mínimos de la FASE 4, lo dice sin maquillar.

Uso:
  python backtest.py --probe                 # profundidad de histórico disponible
  python backtest.py                         # selección a priori + 3 regímenes + informe
  python backtest.py --offline               # solo caché (sin red)
  python backtest.py --symbols BTC/USDT:USDT,ETH/USDT:USDT --days-per-regime 60
"""
import argparse
import bisect
import logging
import os
import random
import sqlite3
import statistics
import time
from contextlib import closing

import ccxt

import lsr_strategy
import strategy
from config import (
    BACKTEST_DAYS_PER_REGIME,
    BACKTEST_EQUITY_START,
    BACKTEST_FUNDING_FALLBACK_PCT,
    BACKTEST_MIN_REGIME_DAYS,
    BACKTEST_MONTE_CARLO_N,
    BACKTEST_SEED,
    BACKTEST_SLIPPAGE_BPS,
    BACKTEST_SYMBOLS,
    BACKTEST_TAKER_FEE_PCT,
    BACKTEST_TOP_SYMBOLS,
    BACKTEST_WALK_FORWARD_STEP_DAYS,
    BACKTEST_WALK_FORWARD_WINDOW_DAYS,
    DB_PATH,
    MAX_DIRECTION_EXPOSURE_PCT,
    MAX_OPEN_POSITIONS,
    MAX_TOTAL_EXPOSURE_PCT,
    MIN_CHANGE_24H,
    MIN_CHANGE_SHORT,
    MIN_VOLUME_USD,
    RISK_PER_TRADE_PCT,
    STOP_LOSS_PCT,
    TAKE_PROFIT_PCT,
)

logger = logging.getLogger("backtest")

MS_5M = 300_000
MS_1H = 3_600_000
MS_8H = 28_800_000
MS_DAY = 86_400_000
TF_STEP = {"5m": MS_5M, "1h": MS_1H}


# ---------- caché de histórico (SQLite) ----------

def cache_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "backtest_cache.db")


def _connect():
    return sqlite3.connect(cache_path(), timeout=30)


def init_cache():
    with closing(_connect()) as conn, conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS candles (
            symbol TEXT NOT NULL, timeframe TEXT NOT NULL, ts INTEGER NOT NULL,
            open REAL, high REAL, low REAL, close REAL, volume REAL,
            PRIMARY KEY (symbol, timeframe, ts))""")


def save_candles(symbol: str, timeframe: str, candles: list) -> None:
    if not candles:
        return
    with closing(_connect()) as conn, conn:
        conn.executemany(
            "INSERT OR REPLACE INTO candles (symbol, timeframe, ts, open, high, low, close, volume) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [(symbol, timeframe, c[0], c[1], c[2], c[3], c[4], c[5]) for c in candles])


def load_candles(symbol: str, timeframe: str, start_ms: int, end_ms: int) -> list:
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT ts, open, high, low, close, volume FROM candles "
            "WHERE symbol=? AND timeframe=? AND ts>=? AND ts<=? ORDER BY ts",
            (symbol, timeframe, start_ms, end_ms)).fetchall()
    return [list(r) for r in rows]


def fetch_history(client, symbol: str, timeframe: str, start_ms: int, end_ms: int,
                  limit: int = 1000) -> list:
    """Paginado desde BingX (necesita el parámetro 'until', como exchange.candles).
    Guarda en caché y devuelve todo lo descargado."""
    downloaded: list = []
    cursor = start_ms
    step = limit * TF_STEP[timeframe]
    while cursor < end_ms:
        until = min(cursor + step, end_ms)
        try:
            batch = client.fetch_ohlcv(symbol, timeframe, since=cursor,
                                       params={"until": until}, limit=limit)
        except Exception as e:
            logger.warning("%s %s: fetch falló (%s); se deja de paginar", symbol, timeframe, type(e).__name__)
            break
        batch = [c for c in batch if cursor <= c[0] <= until]
        if not batch:
            break
        downloaded.extend(batch)
        save_candles(symbol, timeframe, batch)
        if batch[-1][0] <= cursor:  # sin progreso: evitar bucle infinito
            break
        cursor = batch[-1][0] + 1
        time.sleep(0.12)
    return downloaded


def load_or_fetch(client, symbol: str, timeframe: str, start_ms: int, end_ms: int,
                  offline: bool = False) -> list:
    expected = max(1, int((end_ms - start_ms) / TF_STEP[timeframe]) - 2)
    candles = load_candles(symbol, timeframe, start_ms, end_ms)
    if len(candles) >= expected * 0.9:
        return candles
    if offline or client is None:
        raise SystemExit(f"histórico cacheado insuficiente para {symbol} {timeframe} "
                         f"({len(candles)}/{expected} velas); ejecuta con red o amplía el caché")
    logger.info("%s %s: descargando %d velas (%d/%d cacheadas)", symbol, timeframe,
                expected, len(candles), expected)
    fetch_history(client, symbol, timeframe, start_ms, end_ms)
    return load_candles(symbol, timeframe, start_ms, end_ms)


# ---------- selección a priori de símbolos y regímenes ----------

STABLE_BASES = {"USDC", "FDUSD", "TUSD", "DAI", "USDE", "USD1", "PYUSD", "USDD", "BUSD",
                "USDP", "USDG", "USDS", "RLUSD", "EUR", "EURC", "GBP"}


def select_symbols(client, n: int):
    """Selección A PRIORI (sin mirar resultados de la estrategia): top N por
    volumen 24h en perpetuos USDT de BingX en el momento de ejecutar, excluyendo
    stables. Devuelve (símbolos, info). Sesgo de supervivencia documentado en el
    informe: los símbolos de hoy no son los de hace un año."""
    tickers = client.fetch_tickers(params={"type": "swap"})
    candidates = []
    for symbol, t in tickers.items():
        if not symbol.endswith("/USDT:USDT"):
            continue
        base = symbol.split("/")[0]
        if base in STABLE_BASES:
            continue
        volume = t.get("quoteVolume")
        if volume and volume > 0:
            candidates.append((float(volume), symbol))
    candidates.sort(reverse=True)
    selected = [symbol for _, symbol in candidates[:n]]
    info = {"criterio": f"top {n} por volumen 24h en swap USDT de BingX (excluidas stables)",
            "timestamp": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
            "volumenes": {symbol: round(volume, 0) for volume, symbol in candidates[:n]}}
    return selected, info


def classify_regimes(btc_h1: list, min_run_days: int, window_days: int,
                     focus_start: int = None, focus_end: int = None):
    """Clasificación EXÓGENA por BTC (criterio sin mirar la estrategia):
    alcista = cierre > SMA30d y SMA subiendo; bajista = cierre < SMA30d y SMA
    bajando; lateral = el resto.

    Sin lookahead (fix 2026-12-29): sma[i] = media de closes[i-30:i] (días hasta
    i-1); la pendiente compara sma[i-1] vs sma[i-2], ambas atrasadas respecto a
    i. Antes la pendiente usaba cierres futuros (bug) y reventaba con IndexError
    si había >62 días (bug).

    Devuelve {régimen: (inicio_ms, fin_ms)} con la racha continua más larga de
    cada clase (empate: la más temprana), recortada a window_days. Si
    focus_start/focus_end se indican, solo se consideran rachas que intersectan
    ese intervalo (recortadas a él)."""
    daily_close = {}
    for candle in btc_h1:
        daily_close[candle[0] // MS_DAY] = candle[4]  # último cierre de cada día UTC
    days = sorted(daily_close)
    closes = [daily_close[d] for d in days]
    regimes = {}
    if len(closes) < 33:
        return regimes
    sma = [None] * 30 + [sum(closes[i - 30:i]) / 30 for i in range(30, len(closes))]
    runs = {"bull": [], "bear": [], "side": []}
    current = None
    run_start = None
    for i in range(30, len(closes)):
        if i >= 32:
            rising = sma[i - 1] > sma[i - 2]
            falling = sma[i - 1] < sma[i - 2]
        else:
            rising, falling = True, False
        if closes[i] > sma[i] and rising:
            kind = "bull"
        elif closes[i] < sma[i] and falling:
            kind = "bear"
        else:
            kind = "side"
        if kind != current:
            if current is not None:
                runs[current].append((run_start, i - 1))
            current, run_start = kind, i
    if current is not None:
        runs[current].append((run_start, len(closes) - 1))
    for kind, segments in runs.items():
        best = None
        for start_day, end_day in segments:
            s, e = days[start_day] * MS_DAY, (days[end_day] + 1) * MS_DAY - 1
            if focus_start is not None:
                s = max(s, focus_start)
                e = min(e, focus_end)
                if e < s:
                    continue
            e = min(e, s + window_days * MS_DAY - 1)
            if (e - s) // MS_DAY + 1 < min_run_days:
                continue
            if best is None or (e - s) > (best[1] - best[0]) or (
                    (e - s) == (best[1] - best[0]) and s < best[0]):
                best = (s, e)
        if best is not None:
            regimes[kind] = best
    return regimes


# ---------- preparación de series por símbolo ----------

def precompute_candidates(m5: list, h1: list, h1_ts: list):
    """Flags de candidatas precalculados O(1) por vela (mismas semánticas que
    strategy.candidate_from_candles, verificado en test_backtest.py).
    Devuelve (flags, chg24, vol24) alineados con m5."""
    n = len(m5)
    flags = [False] * n
    chg24 = [0.0] * n
    vol24 = [0.0] * n
    usd_prefix = [0.0] * (n + 1)
    for i, candle in enumerate(m5):
        usd_prefix[i + 1] = usd_prefix[i] + candle[5] * candle[4]
    for i in range(n):
        lo = max(0, i + 1 - 288)
        vol24[i] = usd_prefix[i + 1] - usd_prefix[lo]
        close = m5[i][4]
        j = bisect.bisect_right(h1_ts, m5[i][0]) - 1
        if j - 24 >= 0 and h1[j - 24][4]:
            chg24[i] = (close / h1[j - 24][4] - 1) * 100
        move = 0.0
        if i >= 2 and m5[i - 2][4]:
            move = (close / m5[i - 2][4] - 1) * 100
        flags[i] = (vol24[i] >= MIN_VOLUME_USD
                    and (chg24[i] >= MIN_CHANGE_24H or move >= MIN_CHANGE_SHORT))
    return flags, chg24, vol24


def load_symbol_series(client, symbol: str, start_ms: int, end_ms: int, offline: bool):
    """Carga 5m y 1h con warmup suficiente para la señal y precalcula candidatas.
    El warmup 1h (3 días) alimenta la ventana de 200 velas de 1h del indicador
    (que solo usa ~25-49 velas: baseline, from_high y chg24 de 24h)."""
    m5 = load_or_fetch(client, symbol, "5m", start_ms - MS_DAY, end_ms, offline)
    h1 = load_or_fetch(client, symbol, "1h", start_ms - 3 * MS_DAY, end_ms, offline)
    if len(m5) < 300 or len(h1) < 250:
        raise SystemExit(f"{symbol}: histórico insuficiente (5m={len(m5)}, 1h={len(h1)})")
    h1_ts = [c[0] for c in h1]
    flags, chg24, vol24 = precompute_candidates(m5, h1, h1_ts)
    ts_index = {c[0]: i for i, c in enumerate(m5)}
    return {"symbol": symbol, "m5": m5, "h1": h1, "h1_ts": h1_ts, "ts_index": ts_index,
            "flags": flags, "chg24": chg24, "vol24": vol24}


# ---------- motor de ejecución ----------

class BacktestConfig:
    """Parámetros del backtest (mismos de riesgo que el vivo, FASE 2)."""

    def __init__(self, equity_start=BACKTEST_EQUITY_START, risk_per_trade_pct=RISK_PER_TRADE_PCT,
                 taker_fee_pct=BACKTEST_TAKER_FEE_PCT, slippage_bps=BACKTEST_SLIPPAGE_BPS,
                 funding_fallback_pct=BACKTEST_FUNDING_FALLBACK_PCT,
                 stop_loss_pct=STOP_LOSS_PCT, take_profit_pct=TAKE_PROFIT_PCT,
                 max_open_positions=MAX_OPEN_POSITIONS,
                 max_total_exposure_pct=MAX_TOTAL_EXPOSURE_PCT,
                 max_direction_exposure_pct=MAX_DIRECTION_EXPOSURE_PCT):
        self.equity_start = float(equity_start)
        self.risk_per_trade_pct = float(risk_per_trade_pct)
        self.taker_fee_pct = float(taker_fee_pct)
        self.slippage_bps = float(slippage_bps)
        self.funding_fallback_pct = float(funding_fallback_pct)
        self.stop_loss_pct = float(stop_loss_pct)
        self.take_profit_pct = float(take_profit_pct)
        self.max_open_positions = int(max_open_positions)
        self.max_total_exposure_pct = float(max_total_exposure_pct)
        self.max_direction_exposure_pct = float(max_direction_exposure_pct)


class Position:
    __slots__ = ("symbol", "qty", "entry", "entry_ts", "sl", "tp", "fees", "funding",
                 "notional", "risk_usd", "side")

    def __init__(self, symbol, qty, entry, entry_ts, sl, tp, risk_usd, side="long"):
        self.symbol = symbol
        self.qty = qty
        self.entry = entry
        self.entry_ts = entry_ts
        self.sl = sl
        self.tp = tp
        self.side = side            # "long" | "short"
        self.fees = 0.0
        self.funding = 0.0          # coste acumulado (negativo = income, p.ej. short con funding+)
        self.notional = qty * entry
        self.risk_usd = risk_usd


class Backtester:
    """Motor de ejecución sobre velas 5m CERRADAS.

    Garantías de honestidad (testeadas en test_backtest.py):
    - La señal de la vela t usa solo velas <= t y la entrada es el OPEN de t+1.
    - SL y TP en la misma vela: cuenta SL. Gap adversa en el open: se ejecuta
      al open (peor que el nivel), nunca mejor.
    - Comisión taker en entrada y salida, slippage en ambos lados, funding
      cada 8h (histórico si existe; si no, constante configurable).
    - Caps de posiciones y exposición idénticos a risk.py (FASE 2).
    """

    def __init__(self, data: dict, cfg: BacktestConfig = None, funding_rates: dict = None,
                 strategy: str = "pump", lsr_signals: dict = None):
        self.data = data                      # symbol -> serie de load_symbol_series
        self.cfg = cfg or BacktestConfig()
        self.funding_rates = funding_rates or {}   # symbol -> [(ts, rate)] ordenado
        self.strategy = strategy              # "pump" (LONG) | "lsr" (LONG+SHORT)
        # symbol -> {ts: "BUY"|"SELL"} para LSR (precalculado con lsr_strategy)
        self.lsr_signals = lsr_signals or {}
        self.equity = self.cfg.equity_start
        self.trades: list = []
        self.positions: dict = {}
        self.pending: dict = {}
        self.equity_curve: list = []
        self.last_close: dict = {}

    def run(self, win_start: int, win_end: int, regime: str):
        symbols = list(self.data)
        timeline = sorted({ts for s in symbols
                           for ts in self.data[s]["ts_index"] if win_start <= ts <= win_end})
        at_ts = {ts: [s for s in symbols if ts in self.data[s]["ts_index"]] for ts in timeline}
        current_day = None
        for ts in timeline:
            day = ts // MS_DAY
            if current_day is not None and day != current_day:
                self._mark_day(day * MS_DAY - 1)
            current_day = day
            for symbol in at_ts[ts]:
                self._process_bar(symbol, ts, regime)
        for symbol in list(self.positions):  # cerrar lo abierto al final de la ventana
            self._exit(symbol, self.last_close.get(symbol), "fin_de_ventana",
                       timeline[-1] if timeline else win_end, regime)
        self._mark_day(win_end)
        return self.trades, self.equity_curve

    def _process_bar(self, symbol: str, ts: int, regime: str):
        series = self.data[symbol]
        idx = series["ts_index"][ts]
        candle = series["m5"][idx]
        self.last_close[symbol] = candle[4]
        if ts % MS_8H == 0 and symbol in self.positions:   # 1) funding cada 8h
            self._apply_funding(symbol, ts)
        if symbol in self.pending:                          # 2) entrada en el open actual
            self._enter(symbol, ts, candle, regime)
        if symbol in self.positions:                        # 3) SL/TP de esta vela
            self._check_sl_tp(symbol, ts, candle, regime)
        # 4) señal de la vela CERRADA t -> entrada en el open de t+1
        if symbol not in self.positions and symbol not in self.pending:
            if self.strategy == "lsr":
                side = self.lsr_signals.get(symbol, {}).get(ts)
                if side:
                    self.pending[symbol] = (ts, {"kind": "LSR", "side": side})
            elif series["flags"][idx]:
                self._evaluate_signal(symbol, idx, ts)

    def _evaluate_signal(self, symbol: str, idx: int, ts: int):
        series = self.data[symbol]
        m5_win = series["m5"][max(0, idx - 35):idx + 1]
        j = bisect.bisect_right(series["h1_ts"], ts)
        h1_win = series["h1"][max(0, j - 200):j]
        sig = strategy.compute_signal(m5_win, h1_win, book=None, confirmed=False,
                                      change_24h=series["chg24"][idx],
                                      volume_usd=series["vol24"][idx], funding=None)
        if sig and sig["kind"] == "PUMP":
            self.pending[symbol] = (ts, sig)

    def _enter(self, symbol: str, ts: int, candle: list, regime: str):
        cfg = self.cfg
        sig = self.pending.pop(symbol, (None, {}))[1]
        side = "short" if sig.get("side") == "SELL" else "long"
        slip = cfg.slippage_bps / 10000.0
        if side == "short":   # venta al open + slippage adverso (más bajo)
            entry = candle[1] * (1 - slip)
            sl = entry * (1 + cfg.stop_loss_pct / 100.0)
            tp = entry * (1 - cfg.take_profit_pct / 100.0)
        else:                 # compra al open + slippage adverso (más alto)
            entry = candle[1] * (1 + slip)
            sl = entry * (1 - cfg.stop_loss_pct / 100.0)
            tp = entry * (1 + cfg.take_profit_pct / 100.0)
        if len(self.positions) >= cfg.max_open_positions:
            return
        risk_usd = self.equity * cfg.risk_per_trade_pct / 100.0
        qty = risk_usd / abs(entry - sl)
        open_notional = sum(p.qty * p.entry for p in self.positions.values())
        headroom = self.equity * cfg.max_total_exposure_pct / 100.0 - open_notional
        qty = min(qty, headroom / entry)
        if qty <= 0:
            return
        position = Position(symbol, qty, entry, ts, sl, tp, risk_usd, side)
        position.fees = qty * entry * cfg.taker_fee_pct / 100.0
        self.positions[symbol] = position

    def _check_sl_tp(self, symbol: str, ts: int, candle: list, regime: str):
        position = self.positions[symbol]
        # SL primero: misma vela con SL y TP -> cuenta SL (conservador).
        if position.side == "short":
            if candle[1] >= position.sl:      # gap: abre por encima del SL -> sale al open
                self._exit(symbol, candle[1], "sl_gap", ts, regime)
            elif candle[2] >= position.sl:    # high toca el SL
                self._exit(symbol, position.sl, "sl", ts, regime)
            elif candle[1] <= position.tp:    # gap bajista bajo el TP
                self._exit(symbol, candle[1], "tp_gap", ts, regime)
            elif candle[3] <= position.tp:    # low toca el TP
                self._exit(symbol, position.tp, "tp", ts, regime)
        else:
            if candle[1] <= position.sl:      # gap: abre por debajo del SL -> sale al open
                self._exit(symbol, candle[1], "sl_gap", ts, regime)
            elif candle[3] <= position.sl:    # low toca el SL
                self._exit(symbol, position.sl, "sl", ts, regime)
            elif candle[1] >= position.tp:    # gap alcista sobre el TP
                self._exit(symbol, candle[1], "tp_gap", ts, regime)
            elif candle[2] >= position.tp:    # high toca el TP
                self._exit(symbol, position.tp, "tp", ts, regime)

    def _exit(self, symbol: str, price, reason: str, ts: int, regime: str):
        position = self.positions.pop(symbol, None)
        if position is None:
            return
        cfg = self.cfg
        slip = cfg.slippage_bps / 10000.0
        if position.side == "short":   # recompra: slippage adverso (más alto)
            exit_price = (price if price else position.entry) * (1 + slip)
            gross = position.qty * (position.entry - exit_price)
        else:                          # venta: slippage adverso (más bajo)
            exit_price = (price if price else position.entry) * (1 - slip)
            gross = position.qty * (exit_price - position.entry)
        fees = position.fees + position.qty * exit_price * cfg.taker_fee_pct / 100.0
        pnl = gross - fees - position.funding
        self.equity += pnl
        self.trades.append({
            "symbol": symbol, "regime": regime, "side": position.side,
            "entry_ts": position.entry_ts, "exit_ts": ts,
            "entry": position.entry, "exit": exit_price, "qty": position.qty,
            "fees": fees, "funding": position.funding, "pnl": pnl,
            "risk_usd": position.risk_usd,
            "r": pnl / position.risk_usd if position.risk_usd > 0 else 0.0,
            "reason": reason})

    def _apply_funding(self, symbol: str, ts: int):
        rate = self._funding_rate(symbol, ts)
        if rate is None:
            return
        position = self.positions[symbol]
        if position.side == "short":
            position.funding -= position.notional * rate   # el short COBRA funding positivo
        else:
            position.funding += position.notional * rate   # el long paga funding positivo

    def _funding_rate(self, symbol: str, ts: int):
        history = self.funding_rates.get(symbol)
        if history:
            idx = bisect.bisect_right([r[0] for r in history], ts) - 1
            if idx >= 0:
                return history[idx][1]
        return self.cfg.funding_fallback_pct / 100.0   # constante configurable (0.01%/8h)

    def _mark_day(self, ts_point: int):
        unrealized = 0.0
        for p in self.positions.values():
            last = self.last_close.get(p.symbol, p.entry)
            unrealized += p.qty * ((last - p.entry) if p.side == "long" else (p.entry - last))
        self.equity_curve.append((ts_point, self.equity + unrealized))


# ---------- métricas y estadística ----------

def max_drawdown_pct(curve):
    """Máximo drawdown (%) de una curva de equity [(ts, equity)]."""
    peak = None
    max_dd = 0.0
    for _, equity in curve:
        if peak is None or equity > peak:
            peak = equity
        if peak and peak > 0:
            max_dd = max(max_dd, (peak - equity) / peak * 100.0)
    return max_dd


def sharpe_ratio(curve):
    """Sharpe anualizado (rf=0) desde los puntos diarios de la curva."""
    equities = [e for _, e in curve]
    if len(equities) < 3:
        return None
    returns = [equities[i] / equities[i - 1] - 1
               for i in range(1, len(equities)) if equities[i - 1] > 0]
    if len(returns) < 2:
        return None
    std = statistics.pstdev(returns)
    if std == 0:
        return None
    return statistics.mean(returns) / std * (365 ** 0.5)


def compute_metrics(trades, curve, equity_start):
    n = len(trades)
    base = {"trades": n, "net_pnl": 0.0, "net_pct": 0.0, "expectancy_r": 0.0,
            "profit_factor": None, "max_dd_pct": max_drawdown_pct(curve) if curve else None,
            "sharpe": sharpe_ratio(curve), "win_rate": 0.0, "avg_win": 0.0,
            "avg_loss": 0.0, "avg_hold_hours": 0.0, "final_equity": equity_start}
    if n == 0:
        return base
    pnls = [t["pnl"] for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    gross_win = sum(wins)
    gross_loss = -sum(losses)
    rs = [t["r"] for t in trades if t["risk_usd"] > 0]
    base.update({
        "net_pnl": sum(pnls),
        "net_pct": (sum(pnls) / equity_start * 100.0) if equity_start else 0.0,
        "expectancy_r": statistics.mean(rs) if rs else 0.0,
        "profit_factor": (gross_win / gross_loss) if gross_loss > 0
                         else (float("inf") if gross_win > 0 else None),
        "win_rate": len(wins) / n * 100.0,
        "avg_win": (gross_win / len(wins)) if wins else 0.0,
        "avg_loss": (sum(losses) / len(losses)) if losses else 0.0,
        "avg_hold_hours": statistics.mean([(t["exit_ts"] - t["entry_ts"]) / 3_600_000
                                           for t in trades]),
        "final_equity": equity_start + sum(pnls)})
    return base


def monte_carlo(trades, cfg, n_sim, seed):
    """Remuestreo de los múltiplos R (con reemplazo): distribución del máximo
    drawdown y probabilidad de terminar en pérdidas."""
    rs = [t["r"] for t in trades if t["risk_usd"] > 0]
    if len(rs) < 5:
        return None
    rng = random.Random(seed)
    risk_pct = cfg.risk_per_trade_pct / 100.0
    dds = []
    negative = 0
    for _ in range(n_sim):
        equity = 1.0
        peak = 1.0
        max_dd = 0.0
        for r in rng.choices(rs, k=len(rs)):
            equity *= (1 + r * risk_pct)
            peak = max(peak, equity)
            if peak > 0:
                max_dd = max(max_dd, (peak - equity) / peak)
        dds.append(max_dd * 100.0)
        negative += 1 if equity < 1.0 else 0
    dds.sort()

    def pct(p):
        return dds[min(len(dds) - 1, int(p / 100 * len(dds)))]

    return {"n_sims": n_sim, "dd_p50": pct(50), "dd_p95": pct(95),
            "p_dd_gt_20": sum(1 for d in dds if d > 20) / len(dds) * 100.0,
            "p_negative": negative / len(dds) * 100.0}


def split_is_oos(trades, win_start, win_end, fraction=0.7):
    """Corte temporal: in-sample = primer `fraction` de la ventana; out-of-sample
    = el resto. Sin solapamiento y sin usar el futuro para decidir el pasado."""
    split_ts = win_start + (win_end - win_start) * fraction
    return ([t for t in trades if t["exit_ts"] <= split_ts],
            [t for t in trades if t["exit_ts"] > split_ts])


def run_walk_forward(data, cfg, funding_rates, common_start, common_end,
                     window_days, step_days, strategy="pump", lsr_signals=None):
    """Arnés walk-forward: ventanas rodantes con parámetros FIJOS (FASE 3).
    La FASE 4 enchufará sobre este arnés la selección de parámetros."""
    results = []
    win_ms = window_days * MS_DAY
    step_ms = step_days * MS_DAY
    t0 = common_start
    while t0 + win_ms <= common_end:
        bt = Backtester(data, cfg, funding_rates, strategy=strategy,
                        lsr_signals=lsr_signals)
        trades, curve = bt.run(t0, min(t0 + win_ms, common_end), "wf")
        metrics = compute_metrics(trades, curve, cfg.equity_start)
        results.append({"start": t0, "end": t0 + win_ms, "net_pct": metrics["net_pct"],
                        "trades": metrics["trades"], "max_dd_pct": metrics["max_dd_pct"]})
        t0 += step_ms
    return results


def fetch_funding_history(client, symbol: str, start_ms: int, end_ms: int) -> dict:
    """Histórico de funding de BingX (si la API lo permite). Vacío si no: el motor
    usa entonces el costo constante configurado (documentado en el informe)."""
    try:
        rates = []
        cursor = start_ms
        while cursor < end_ms:
            batch = client.fetch_funding_rate_history(symbol, since=cursor, limit=100)
            if not batch:
                break
            rates.extend([(b["timestamp"], float(b["fundingRate"]))
                          for b in batch if b.get("fundingRate") is not None])
            if batch[-1]["timestamp"] <= cursor:
                break
            cursor = batch[-1]["timestamp"] + 1
            time.sleep(0.1)
        rates.sort()
        return {symbol: rates} if rates else {}
    except Exception as e:
        logger.warning("%s: histórico de funding no disponible (%s); se usa costo constante",
                       symbol, type(e).__name__)
        return {}


# ---------- helpers de informe ----------

def metrics_table(rows):
    """rows: [(etiqueta, métricas)]. PF/Sharpe/MaxDD de segmentos sin curva: '—'
    (no se inventa un drawdown de 0 cuando la curva no existe)."""
    lines = ["| Segmento | Trades | Neto | Neto % | Expect. R | PF | Max DD % | Sharpe | Win % |",
             "|---|---|---|---|---|---|---|---|---|"]
    for label, m in rows:
        pf = m["profit_factor"]
        pf_s = "∞" if pf == float("inf") else (f"{pf:.2f}" if pf else "—")
        sharpe = f"{m['sharpe']:.2f}" if m["sharpe"] is not None else "—"
        dd = "—" if m["max_dd_pct"] is None else f"{m['max_dd_pct']:.1f}"
        lines.append(f"| {label} | {m['trades']} | {m['net_pnl']:+,.2f} | {m['net_pct']:+.2f}% | "
                     f"{m['expectancy_r']:+.3f} | {pf_s} | {dd} | {sharpe} | {m['win_rate']:.1f}% |")
    return "\n".join(lines)


def group_trades(trades, key_fn):
    groups = {}
    for trade in trades:
        groups.setdefault(key_fn(trade), []).append(trade)
    return groups


GATES = {"min_pf": 1.3, "max_dd_pct": 20.0, "min_trades": 200}


def verdict_reasons(metrics):
    """Motivos por los que NO se cumplen los mínimos de la FASE 4 (vacío = cumple)."""
    reasons = []
    pf = metrics["profit_factor"]
    if pf is None or (pf != float("inf") and pf < GATES["min_pf"]):
        reasons.append(f"profit factor {pf if pf is not None else '—'} < {GATES['min_pf']}")
    if metrics["max_dd_pct"] is None:
        reasons.append("max drawdown desconocido (segmento sin curva de equity)")
    elif metrics["max_dd_pct"] > GATES["max_dd_pct"]:
        reasons.append(f"max drawdown {metrics['max_dd_pct']:.1f}% > {GATES['max_dd_pct']:.0f}%")
    if metrics["trades"] < GATES["min_trades"]:
        reasons.append(f"{metrics['trades']} trades < {GATES['min_trades']}")
    if metrics["expectancy_r"] <= 0:
        reasons.append(f"expectativa {metrics['expectancy_r']:+.3f}R ≤ 0")
    return reasons


def build_report(ctx):
    """Construye el informe markdown completo. ctx: dict con todos los resultados."""
    cfg = ctx["cfg"]
    lines = []
    add = lines.append
    add("# Backtest honesto — futuros perpetuos de BingX (FASE 3)")
    add("")
    add(f"- **Fecha de ejecución**: {ctx['run_date']}")
    add(f"- **Equity inicial**: {cfg.equity_start:,.0f} USDT · riesgo por operación "
        f"{cfg.risk_per_trade_pct}% (según distancia al SL) · SL {cfg.stop_loss_pct}% / TP {cfg.take_profit_pct}%")
    add(f"- **Costes**: comisión taker {cfg.taker_fee_pct}% por lado "
        f"(**sin verificar** contra docs oficiales; a validar en VST, FASE 6), slippage "
        f"{cfg.slippage_bps:g} bps por lado, funding cada 8h ({ctx['funding_source']})")
    add(f"- **Símbolos** ({ctx['symbol_info']['criterio']}; {ctx['symbol_info']['timestamp']}): "
        f"{', '.join(ctx['symbols'])}")
    add("- **Estrategia**: " + ctx.get("strategy_label", "PUMP — detección de pumps (solo LONG)"))
    add("- **Ejecución**: entrada en el open de la vela siguiente a la señal; SL y TP "
        "fijos del bot; si SL y TP caen en la misma vela, cuenta SL; gaps al open. "
        "Caps de posiciones/exposición como en vivo.")
    add("- **Regímenes** (clasificación exógena por BTC: SMA30d + pendiente; sin mirar "
        "resultados de la estrategia): " + (
            ", ".join(f"{k} {time.strftime('%Y-%m-%d', time.gmtime(v[0]/1000))}→"
                      f"{time.strftime('%Y-%m-%d', time.gmtime(v[1]/1000))}"
                      for k, v in ctx["regimes"].items()) or "ninguno encontrado"))
    add("")
    add("## Resumen global (rango completo)")
    add("")
    add(metrics_table([("Full periodo", ctx["metrics_full"]),
                       ("In-sample (primer 70%)", ctx["is_full"]),
                       ("Out-of-sample (último 30%)", ctx["oos_full"])]))
    add("")
    if ctx["regime_results"]:
        add("## Por régimen (ventanas aisladas; el equity se reinicia en cada una)")
        add("")
        rows = []
        for regime, res in ctx["regime_results"].items():
            rows.append((f"{regime} (full)", res["metrics"]))
            rows.append((f"{regime} · IS", res["is_metrics"]))
            rows.append((f"{regime} · OOS", res["oos_metrics"]))
        add(metrics_table(rows))
        add("")
    add("## Desglose por símbolo (trades del full periodo)")
    add("")
    by_symbol = group_trades(ctx["trades_full"], lambda t: t["symbol"])
    add(metrics_table([(symbol, compute_metrics(trades, [], cfg.equity_start))
                       for symbol, trades in sorted(by_symbol.items())]))
    add("")
    add("## Desglose por mes (UTC)")
    add("")
    by_month = group_trades(ctx["trades_full"],
                            lambda t: time.strftime("%Y-%m", time.gmtime(t["exit_ts"] / 1000)))
    add(metrics_table([(month, compute_metrics(trades, [], cfg.equity_start))
                       for month, trades in sorted(by_month.items())]))
    add("")
    add("## Long/short")
    add("")
    sides = group_trades(ctx["trades_full"], lambda t: t.get("side", "long"))
    if len(sides) <= 1 and "long" in sides:
        add("Todas las operaciones son LONG (estrategia de pumps: solo detecta subidas).")
    else:
        add(metrics_table([(side.upper(), compute_metrics(trades, [], cfg.equity_start))
                           for side, trades in sorted(sides.items())]))
    add("")
    if ctx["mc"]:
        mc = ctx["mc"]
        add("## Monte Carlo del drawdown (remuestreo de múltiplos R)")
        add("")
        add(f"- Simulaciones: {mc['n_sims']} (semilla {ctx['seed']})")
        add(f"- Max drawdown mediano: **{mc['dd_p50']:.1f}%** · p95: **{mc['dd_p95']:.1f}%**")
        add(f"- Probabilidad de drawdown > 20%: **{mc['p_dd_gt_20']:.1f}%**")
        add(f"- Probabilidad de terminar en pérdidas: **{mc['p_negative']:.1f}%**")
        add("")
    if ctx["wf"]:
        add("## Walk-forward (ventanas rodantes, parámetros fijos)")
        add("")
        positive = sum(1 for w in ctx["wf"] if w["net_pct"] > 0)
        avg_net = statistics.mean(w["net_pct"] for w in ctx["wf"]) if ctx["wf"] else 0.0
        add(f"- Ventanas: {len(ctx['wf'])} de {ctx['wf_window_days']} días (paso "
            f"{ctx['wf_step_days']} días) · positivas: {positive} "
            f"({positive / len(ctx['wf']) * 100:.0f}%) · neto medio: {avg_net:+.2f}%")
        add("")
        add("| Ventana | Trades | Neto % | Max DD % |")
        add("|---|---|---|---|")
        for w in ctx["wf"]:
            add(f"| {time.strftime('%Y-%m-%d', time.gmtime(w['start'] / 1000))} → "
                f"{time.strftime('%Y-%m-%d', time.gmtime(w['end'] / 1000))} | {w['trades']} | "
                f"{w['net_pct']:+.2f}% | {w['max_dd_pct']:.1f}% |")
        add("")
    add("## Veredicto honesto (mínimos FASE 4: PF ≥ 1.3, max DD ≤ 20%, ≥ 200 trades, expectativa > 0)")
    add("")
    reasons = ctx["verdict_reasons"]
    if reasons:
        add("**NO SE CUMPLEN los mínimos en out-of-sample.** Motivos: " + "; ".join(reasons) + ".")
        add("")
        add("Decisión: **no procede pasar a real**. La estrategia (tal como está) no tiene "
            "ventaja demostrada. Siguiente paso: continuar los experimentos documentados "
            "en EXPERIMENTOS.md (cuando haya datos suficientes para validar out-of-sample "
            "de verdad) o descartar la señal.")
    else:
        add("Se cumplen los mínimos en out-of-sample. Esto NO autoriza dinero real: faltan "
            "la verificación VST (FASE 6), el paper-trading ≥ 4 semanas y la comparación "
            "paper vs backtest.")
    add("")
    add("## Limitaciones (leer siempre)")
    add("")
    add("- **Profundidad del histórico (limitación REAL verificada en vivo)**: la API "
        "pública de BingX solo sirve ~45 días de velas 5m y ~365 días de 1h (probe del "
        "2026-12-29: `since` anterior a ~45 días devuelve 0 velas). Con esa ventana no es "
        "posible acumular ≥200 trades ni clasificar regímenes con SMA30d (requiere ≥62 "
        "días). Opciones: proveedor externo de histórico de perpetuos de BingX, o dejar "
        "el bot corriendo para acumular velas propias y re-ejecutar este backtest cuando "
        "haya ≥6 meses de datos.")
    add("- **Sesgo de supervivencia**: los símbolos se eligen por volumen ACTUAL; los "
        "delistados/fracasados del pasado no están en la muestra.")
    add("- **Puntuación recortada en backtest**: sin libro de órdenes ni confirmación "
        "multi-exchange (máx 80/100 frente a 100 en vivo): la señal backtesteada es más "
        "estricta que la real; en este aspecto la ventaja estimada es conservadora.")
    add("- **Comisiones sin verificar** contra docs oficiales de BingX (regla 2); el "
        "slippage es una hipótesis, no una medición.")
    add("- **Funding**: " + ctx["funding_source"] + ".")
    add("- La liquidación no se modela (el SL va holgado por diseño; verificar en VST).")
    add("- Ventanas de régimen aisladas: el equity se reinicia; los resultados no son "
        "aditivos entre regímenes.")
    add("- En el full periodo la exposición combinada multi-símbolo sí se modela "
        "(caps de FASE 2); en los desgloses por símbolo, no.")
    return "\n".join(lines)


# ---------- orquestación ----------

def run_full(days_per_regime: int, min_regime_days: int, symbols_arg: str,
             top_symbols: int, offline: bool, seed: int, days_back: int,
             strategy: str = "pump", lsr_cfg=None, report_out: str = "BACKTEST_REPORT.md"):
    """Ejecuta el backtest completo y escribe el informe markdown.
    strategy: 'pump' (LONG, estrategia original) o 'lsr' (liquidity sweep,
    LONG+SHORT, port del Pine V6)."""
    init_cache()
    explicit = [s.strip() for s in symbols_arg.split(",") if s.strip()]
    end_ms = int(time.time() * 1000) - MS_5M   # la última vela 5m aún no ha cerrado
    client = None
    if explicit:
        symbols = explicit
        symbol_info = {"criterio": "explícitos (BACKTEST_SYMBOLS/--symbols)",
                       "timestamp": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
                       "volumenes": {}}
    else:
        if offline:
            raise SystemExit("--offline requiere --symbols (selección a priori necesita red)")
        client = ccxt.bingx({"enableRateLimit": True})
        symbols, symbol_info = select_symbols(client, top_symbols)
        if not symbols:
            raise SystemExit("no se pudieron seleccionar símbolos automáticamente")

    # rango global: desde el inicio del histórico disponible hasta ahora
    probe = load_candles(symbols[0], "5m", end_ms - days_back * MS_DAY, end_ms)
    global_start = probe[0][0] if probe else end_ms - days_back * MS_DAY
    common_start = global_start + 3 * MS_DAY  # warmup 1h de la señal (ver load_symbol_series)

    data = {}
    funding_rates = {}
    for symbol in symbols:
        data[symbol] = load_symbol_series(client, symbol, common_start, end_ms, offline)
        if not offline and client is not None:
            funding_rates.update(fetch_funding_history(client, symbol, common_start, end_ms))
    if not funding_rates:
        print(f"funding: histórico no disponible -> costo constante "
              f"{BACKTEST_FUNDING_FALLBACK_PCT}%/8h (documentado en el informe)")

    # Señales LSR precalculadas (misma clase LSRState que usaría el vivo).
    lsr_signals = {}
    if strategy == "lsr":
        for symbol in symbols:
            sigs = lsr_strategy.compute_lsr_signals(data[symbol]["m5"], lsr_cfg)
            lsr_signals[symbol] = {data[symbol]["m5"][i][0]: side for i, side in sigs}
        total = sum(len(v) for v in lsr_signals.values())
        print(f"LSR: {total} señales en {len(symbols)} símbolos "
              f"(swing={lsr_cfg.swing_len}, confirm={lsr_cfg.confirmation}, "
              f"cooldown={lsr_cfg.cooldown})")

    cfg = BacktestConfig()
    bt = Backtester(data, cfg, funding_rates, strategy=strategy, lsr_signals=lsr_signals)
    trades_full, curve_full = bt.run(common_start, end_ms, "full")
    # Nombres distintos de los del bucle de regímenes (is_trades/oos_trades)
    # para evitar colisión: el veredicto usa SIEMPRE los del periodo completo.
    is_full_trades, oos_full_trades = split_is_oos(trades_full, common_start, end_ms)
    # curvas de equity troceadas en el mismo punto que el split de trades, para
    # que el max drawdown de cada segmento sea real y no "desconocido"
    split_ts = common_start + (end_ms - common_start) * 0.7
    is_curve = [p for p in curve_full if p[0] <= split_ts]
    oos_curve = [p for p in curve_full if p[0] > split_ts]

    # regímenes (exógenos por BTC) con foco en la ventana operable. La API da
    # ~365 días de 1h: se clasifican todos los días disponibles y solo se
    # retienen las rachas que intersectan [common_start, end_ms].
    btc_h1 = (load_candles("BTC/USDT:USDT", "1h", end_ms - 400 * MS_DAY, end_ms)
              if offline else
              load_or_fetch(client, "BTC/USDT:USDT", "1h",
                            end_ms - 400 * MS_DAY, end_ms, offline))
    regimes = classify_regimes(btc_h1, min_regime_days, days_per_regime,
                               focus_start=common_start, focus_end=end_ms)

    regime_results = {}
    for regime, (start, end) in regimes.items():
        start = max(start, common_start)
        bt_r = Backtester(data, cfg, funding_rates, strategy=strategy, lsr_signals=lsr_signals)
        trades, curve = bt_r.run(start, end, regime)
        is_trades, oos_trades = split_is_oos(trades, start, end)
        r_split = start + (end - start) * 0.7
        regime_results[regime] = {
            "metrics": compute_metrics(trades, curve, cfg.equity_start),
            "is_metrics": compute_metrics(is_trades, [p for p in curve if p[0] <= r_split],
                                          cfg.equity_start),
            "oos_metrics": compute_metrics(oos_trades, [p for p in curve if p[0] > r_split],
                                           cfg.equity_start)}

    wf = run_walk_forward(data, cfg, funding_rates, common_start, end_ms,
                          BACKTEST_WALK_FORWARD_WINDOW_DAYS, BACKTEST_WALK_FORWARD_STEP_DAYS,
                          strategy=strategy, lsr_signals=lsr_signals)

    oos_metrics = compute_metrics(oos_full_trades, oos_curve, cfg.equity_start)
    ctx = {
        "cfg": cfg, "run_date": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
        "symbols": symbols, "symbol_info": symbol_info, "regimes": regimes,
        "regime_results": regime_results, "trades_full": trades_full,
        "metrics_full": compute_metrics(trades_full, curve_full, cfg.equity_start),
        "is_full": compute_metrics(is_full_trades, is_curve, cfg.equity_start),
        "oos_full": oos_metrics,
        "mc": monte_carlo(trades_full, cfg, BACKTEST_MONTE_CARLO_N, seed),
        "wf": wf, "wf_window_days": BACKTEST_WALK_FORWARD_WINDOW_DAYS,
        "wf_step_days": BACKTEST_WALK_FORWARD_STEP_DAYS,
        "verdict_reasons": verdict_reasons(oos_metrics), "seed": seed,
        "strategy_label": (f"LSR — Liquidity Sweep Reversal (port del Pine V6; "
                           f"swing={lsr_cfg.swing_len}, confirmación='{lsr_cfg.confirmation}', "
                           f"cooldown={lsr_cfg.cooldown} velas, LONG+SHORT)"
                           if strategy == "lsr" else "PUMP — detección de pumps (solo LONG)"),
        "funding_source": ("histórico de funding de BingX" if funding_rates else
                           f"costo constante {BACKTEST_FUNDING_FALLBACK_PCT}%/8h (histórico no "
                           "disponible en la API pública)")}
    report = build_report(ctx)
    with open(report_out, "w", encoding="utf-8") as fh:
        fh.write(report + "\n")
    print(f"\ninforme escrito en {report_out} ({len(trades_full)} trades, "
          f"{len(regimes)} regímenes, {len(wf)} ventanas walk-forward)")
    if len(trades_full) < 30:
        print("\nAVISO: muestra insuficiente para concluir algo. La limitación es la "
              "profundidad del histórico público de BingX (~45 días de 5m). Ver "
              "'Limitaciones' en BACKTEST_REPORT.md.")
    print("\nVEREDICTO OOS: " + ("CUMPLE mínimos" if not ctx["verdict_reasons"]
          else "NO cumple: " + "; ".join(ctx["verdict_reasons"])))
    return ctx


def probe_history():
    """Profundidad de histórico REAL disponible en la API pública de BingX."""
    client = ccxt.bingx({"enableRateLimit": True})
    for symbol in ("BTC/USDT:USDT", "SOL/USDT:USDT"):
        for timeframe in ("5m", "1h"):
            try:
                candles = client.fetch_ohlcv(symbol, timeframe, limit=1000)
                oldest = (time.strftime("%Y-%m-%d", time.gmtime(candles[0][0] / 1000))
                          if candles else "?")
                print(f"{symbol} {timeframe}: {len(candles)} velas, más antigua: {oldest}")
            except Exception as e:
                print(f"{symbol} {timeframe}: ERROR {type(e).__name__}: {e}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Backtest honesto (FASE 3)")
    parser.add_argument("--days-per-regime", type=int, default=BACKTEST_DAYS_PER_REGIME)
    parser.add_argument("--min-regime-days", type=int, default=BACKTEST_MIN_REGIME_DAYS)
    parser.add_argument("--symbols", default=BACKTEST_SYMBOLS,
                        help="separados por coma; vacío = selección a priori por volumen")
    parser.add_argument("--top-symbols", type=int, default=BACKTEST_TOP_SYMBOLS)
    parser.add_argument("--offline", action="store_true", help="solo caché, sin red")
    parser.add_argument("--days-back", type=int, default=365,
                        help="días hacia atrás para el rango global")
    parser.add_argument("--seed", type=int, default=BACKTEST_SEED)
    parser.add_argument("--probe", action="store_true",
                        help="profundidad de histórico disponible y salir")
    parser.add_argument("--summary-json", action="store_true",
                        help="imprimir una línea JSON con las métricas clave "
                         "(full/is/oos) al final; lo usa experiments.py")
    parser.add_argument("--strategy", choices=("pump", "lsr"), default="pump",
                        help="pump = deteccion de pumps (LONG); lsr = Liquidity Sweep "
                             "Reversal (port del Pine V6, LONG+SHORT)")
    parser.add_argument("--report-out", default="",
                        help="fichero de informe (por defecto BACKTEST_REPORT.md; "
                             "usa otro nombre para no pisar el de la otra estrategia)")
    parser.add_argument("--lsr-swing", type=int, default=8, help="LSR: Swing Strength")
    parser.add_argument("--lsr-max-levels", type=int, default=12)
    parser.add_argument("--lsr-confirmation", default="Engulfing or Rejection",
                        choices=lsr_strategy.CONFIRMATIONS)
    parser.add_argument("--lsr-cooldown", type=int, default=5, help="LSR: velas de cooldown")
    parser.add_argument("--lsr-ema", action="store_true", help="LSR: filtro EMA")
    parser.add_argument("--lsr-ema-len", type=int, default=50)
    parser.add_argument("--lsr-rsi", action="store_true", help="LSR: filtro RSI")
    parser.add_argument("--lsr-buy-rsi", type=int, default=50)
    parser.add_argument("--lsr-sell-rsi", type=int, default=50)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.probe:
        probe_history()
        return
    lsr_cfg = lsr_strategy.LsrConfig(
        swing_len=args.lsr_swing, max_levels=args.lsr_max_levels,
        confirmation=args.lsr_confirmation, cooldown=args.lsr_cooldown,
        use_ema=args.lsr_ema, ema_len=args.lsr_ema_len, use_rsi=args.lsr_rsi,
        buy_rsi=args.lsr_buy_rsi, sell_rsi=args.lsr_sell_rsi)
    ctx = run_full(args.days_per_regime, args.min_regime_days, args.symbols, args.top_symbols,
                   args.offline, args.seed, args.days_back, strategy=args.strategy,
                   lsr_cfg=lsr_cfg, report_out=args.report_out or "BACKTEST_REPORT.md")
    if args.summary_json:
        import json
        def slim(m):
            pf = m["profit_factor"]
            return {"trades": m["trades"], "net_pct": round(m["net_pct"], 3),
                    "expectancy_r": round(m["expectancy_r"], 4),
                    "pf": (None if pf is None else (999.0 if pf == float("inf") else round(pf, 3))),
                    "max_dd_pct": round(m["max_dd_pct"], 2),
                    "win_rate": round(m["win_rate"], 1)}
        print("SUMMARY_JSON " + json.dumps({
            "full": slim(ctx["metrics_full"]), "is": slim(ctx["is_full"]),
            "oos": slim(ctx["oos_full"]),
            "regimes": {k: slim(v["metrics"]) for k, v in ctx["regime_results"].items()},
            "wf_windows": len(ctx["wf"])}, ensure_ascii=False))


if __name__ == "__main__":
    main()
