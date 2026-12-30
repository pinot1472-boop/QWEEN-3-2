"""Capa de ejecución de BingX (FASE 1): ejecución a prueba de fallos.

Garantías implementadas (ver test_execution.py):
- Órdenes idempotentes con clientOrderId determinista por (señal, rol, intento):
  un reinicio no duplica órdenes; el exchange deduplica por clientOrderId.
- SL adjunto al abrir (stopLossPrice/takeProfitPrice, verificado en ccxt 4.5.97
  para bingx linear) y VERIFICADO en el exchange tras el llenado. Si no se puede
  verificar, la posición se cierra: nunca queda una posición sin SL gestionado.
- Llenados parciales: se espera el llenado con timeout; si queda parcial, se
  cancela el resto y la posición usa lo llenado. Órdenes rechazadas: se registran,
  se avisa y no se opera.
- Reconciliación con el exchange al arrancar y periódicamente: EL EXCHANGE MANDA.
  Posiciones del exchange no registradas se adoptan y, si no tienen SL verificable,
  se cierran. Posiciones del libro que ya no están en el exchange se cierran en el
  libro con PnL estimado.
- Reintentos con backoff exponencial + jitter solo para errores transitorios
  (red/timeout/rate-limit). Errores de autenticación/fondos/orden inválida NO se
  reintentan. Rate limiter propio además del enableRateLimit de ccxt.
- DRY_RUN=true (por defecto): el cliente es SimBingX (sim_exchange.py); nunca se
  envía ninguna orden real. Con DRY_RUN=false y sin claves, el arranque falla de
  forma explícita (no hay fallback silencioso a simulado).

Pendiente de verificación en vivo contra VST (regla 2, ver AUDITORIA.md): forma
exacta de los campos SL/TP en fetch_order/fetch_positions de BingX real, rate
limits oficiales y precisiones por símbolo. La verificación es conservadora: si
no se puede confirmar el SL, se cierra la posición.
"""
import logging
import random
import threading
import time

import ccxt

import notify
import storage
from config import (
    CLIENT_ORDER_PREFIX,
    ORDER_POLL_INTERVAL_SECONDS,
    ORDER_POLL_TIMEOUT_SECONDS,
    RATE_LIMIT_MIN_INTERVAL,
    SL_VERIFY_TOLERANCE_PCT,
    STOP_LOSS_PCT,
    TAKE_PROFIT_PCT,
    TRADE_LEVERAGE,
    TRADE_NOTIONAL_USD,
)

logger = logging.getLogger(__name__)

# Errores transitorios: vale la pena reintentar (red, timeouts, rate limit, mantenimiento).
# En ccxt 4.5.97 (verificado), NetworkError/RequestTimeout/DDoSProtection/
# ExchangeNotAvailable/RateLimitExceeded derivan de OperationFailed.
TRANSIENT_ERRORS = (ccxt.OperationFailed, ccxt.NetworkError, ccxt.RequestTimeout,
                    ccxt.DDoSProtection, ccxt.ExchangeNotAvailable, ccxt.RateLimitExceeded)
# Estados terminales de una orden (unificados ccxt -> mayúsculas propias del libro).
_STATUS_MAP = {"closed": "FILLED", "canceled": "CANCELED", "cancelled": "CANCELED",
               "expired": "EXPIRED", "rejected": "REJECTED", "open": "OPEN",
               "partially_filled": "PARTIALLY_FILLED", "triggering": "OPEN"}


class RateLimiter:
    """Separador mínimo entre llamadas (segunda barrera tras el enableRateLimit de ccxt)."""

    def __init__(self, min_interval: float):
        self.min_interval = max(0.0, float(min_interval))
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self) -> None:
        if self.min_interval <= 0:
            return
        with self._lock:
            delta = time.monotonic() - self._last
            if delta < self.min_interval:
                time.sleep(self.min_interval - delta)
            self._last = time.monotonic()


def call_with_retry(fn, *args, attempts: int = 4, base_delay: float = 0.5, max_delay: float = 8.0,
                    sleep=time.sleep, **kwargs):
    """Ejecuta fn con reintentos SOLO para errores transitorios, con backoff exponencial
    y jitter. El resto de excepciones se propagan inmediatamente (no reintentar/auth)."""
    last_exc = None
    for attempt in range(1, attempts + 1):
        try:
            return fn(*args, **kwargs)
        except TRANSIENT_ERRORS as exc:
            last_exc = exc
            if attempt == attempts:
                break
            delay = min(max_delay, base_delay * (2 ** (attempt - 1))) * (0.5 + random.random())
            logger.warning("Llamada transitoriamente fallida (%s: %s); reintento %d/%d en %.1fs",
                           type(exc).__name__, str(exc)[:80], attempt, attempts, delay)
            sleep(delay)
    raise last_exc


class Executor:
    """Ejecución idempotente sobre futuros perpetuos de BingX (swap USDT-M).

    Trabaja contra un cliente con la interfaz ccxt (real) o SimBingX (DRY_RUN).
    Todo el estado va a SQLite (storage.py): el proceso puede reiniciarse en
    cualquier momento sin duplicar órdenes ni perder posiciones.
    """

    def __init__(self, client, dry_run: bool = True, label: str = "DRY_RUN", notifier=None,
                 sleep=time.sleep, notional_usd: float = TRADE_NOTIONAL_USD,
                 leverage: float = TRADE_LEVERAGE, poll_timeout: float = ORDER_POLL_TIMEOUT_SECONDS,
                 poll_interval: float = ORDER_POLL_INTERVAL_SECONDS,
                 sl_tolerance_pct: float = SL_VERIFY_TOLERANCE_PCT, rate_limiter=None,
                 prefix: str = CLIENT_ORDER_PREFIX, stale_order_seconds: float = 300.0,
                 risk=None):
        self.client = client
        self.dry_run = dry_run
        self.label = label            # 'DRY_RUN' | 'VST' | 'REAL' (solo para avisos/logs)
        self.notifier = notifier or notify.send
        self.sleep = sleep
        self.notional_usd = float(notional_usd)
        self.leverage = leverage
        self.poll_timeout = float(poll_timeout)
        self.poll_interval = max(0.05, float(poll_interval))
        self.sl_tolerance_pct = float(sl_tolerance_pct)
        self.rate_limiter = rate_limiter or RateLimiter(RATE_LIMIT_MIN_INTERVAL)
        self.prefix = prefix
        self.stale_order_seconds = float(stale_order_seconds)
        self.risk = risk              # RiskManager (FASE 2); None = nocional fijo legacy
        self._shutdown = threading.Event()
        self._mode_set = False

    def effective_leverage(self) -> int:
        """Apalancamiento a aplicar: con RiskManager, capado por MAX_LEVERAGE."""
        if self.risk is not None:
            return max(1, int(self.risk.effective_leverage()))
        return max(1, int(self.leverage))

    # ---------- infraestructura ----------

    def shutdown(self) -> None:
        """Apagado limpio: deja de aceptar trabajo. Las órdenes protectoras (SL/TP)
        se quedan en el exchange a propósito: protegen las posiciones abiertas."""
        self._shutdown.set()

    @property
    def shutting_down(self) -> bool:
        return self._shutdown.is_set()

    def _call(self, method: str, *args, **kwargs):
        self.rate_limiter.wait()
        return call_with_retry(getattr(self.client, method), *args, sleep=self.sleep, **kwargs)

    def _cid(self, signal_id, role: str, attempt: int = 1) -> str:
        """clientOrderId determinista: idempotencia entre reinicios y reintentos."""
        base = f"{self.prefix}s{signal_id}{role}"
        return base if attempt <= 1 else f"{base}a{attempt}"

    def _cid_position(self, position_id: int, role: str) -> str:
        return f"{self.prefix}p{position_id}{role}"

    def _alert(self, text: str) -> None:
        try:
            self.notifier(text)
        except Exception as e:  # un aviso fallido nunca debe tumbar la ejecución
            logger.warning("Telegram no disponible para el aviso: %s", type(e).__name__)

    def _last_price(self, symbol: str):
        try:
            ticker = self._call("fetch_ticker", symbol)
            price = ticker.get("last") or ticker.get("close")
            return float(price) if price else None
        except Exception as e:
            storage.log_event("WARNING", "price_error", f"{symbol}: sin precio ({type(e).__name__})")
            return None

    def _round_amount(self, symbol: str, amount: float) -> float:
        try:
            return float(self.client.amount_to_precision(symbol, amount))
        except Exception:
            return round(amount, 8)

    def _round_price(self, symbol: str, price: float) -> str:
        try:
            return str(self.client.price_to_precision(symbol, price))
        except Exception:
            return f"{price:.8f}".rstrip("0").rstrip(".")

    def _map_status(self, status: str) -> str:
        return _STATUS_MAP.get((status or "").lower(), (status or "UNKNOWN").upper())

    # ---------- señal -> posición ----------

    def on_signal(self, signal: dict, signal_id) -> int | None:
        """Abre una posición LONG cuando llega una señal PUMP. Idempotente por
        signal_id: si ya existe orden de entrada para la señal, no hace nada."""
        if self.shutting_down or signal.get("kind") != "PUMP" or signal_id is None:
            return None
        swap = next((t for t in signal.get("markets", [])
                     if getattr(t, "exchange", None) == "bingx" and getattr(t, "market", None) == "swap"), None)
        if swap is None:
            storage.log_event("INFO", "trade_skip",
                               f"{signal.get('base')}: no hay par swap de BingX en la señal; se omite")
            return None
        symbol = swap.symbol
        if storage.has_order_for_signal(signal_id, "entry"):
            storage.log_event("INFO", "trade_skip", f"{symbol}: la señal {signal_id} ya se procesó")
            return None
        if storage.open_position_for_symbol(symbol):
            storage.log_event("INFO", "trade_skip", f"{symbol}: ya hay posición abierta; se omite")
            return None
        price = self._last_price(symbol)
        if not price or price <= 0:
            storage.log_event("WARNING", "trade_skip", f"{symbol}: sin precio fiable; no se opera")
            return None
        sl_price = price * (1 - STOP_LOSS_PCT / 100.0)
        tp_price = price * (1 + TAKE_PROFIT_PCT / 100.0)
        if self.risk is not None:
            # FASE 2: tamaño por riesgo fijo + filtros (liquidez, spread, funding)
            # + caps de exposición + kill switches. Datos del libro del mercado
            # principal de la señal (None si ausentes: la clasificación PUMP ya
            # exige libro/spread limpios, ver AUDITORIA.md).
            depth = min(signal.get("bid_usd") or 0.0, signal.get("ask_usd") or 0.0) or None
            allowed, reason, qty = self.risk.check_trade(
                symbol, "long", price, sl_price,
                funding=signal.get("funding"), depth_usd=depth,
                spread_pct=signal.get("spread_pct"))
            if not allowed:
                storage.log_event("INFO", "risk_skip", f"{symbol}: {reason}")
                return None
            amount = qty
        else:
            amount = self._round_amount(symbol, self.notional_usd / price)
        if amount <= 0:
            storage.log_event("WARNING", "trade_skip",
                               f"{symbol}: tamaño {self.notional_usd / price:.8g} por debajo del mínimo")
            return None
        self._prepare_symbol(symbol)
        return self._open(symbol, signal_id, amount, sl_price, tp_price)

    def _prepare_symbol(self, symbol: str) -> None:
        """Modo de posición one-way y apalancamiento (best effort; el exchange manda)."""
        if not self._mode_set:
            try:
                self._call("set_position_mode", False)
            except Exception as e:
                storage.log_event("INFO", "position_mode",
                                   f"set_position_mode(False) no aplicado ({type(e).__name__}); se continúa")
            self._mode_set = True
        try:
            leverage = self.effective_leverage()
            self._call("set_leverage", leverage, symbol)
        except Exception as e:
            storage.log_event("INFO", "leverage",
                               f"set_leverage({self.effective_leverage()}, {symbol}) no aplicado "
                               f"({type(e).__name__})")

    # ---------- apertura idempotente ----------

    def _open(self, symbol: str, signal_id, amount: float, sl_price: float, tp_price: float):
        """Envía la orden de entrada con SL/TP adjuntos. Hasta 2 intentos con
        clientOrderId distinto solo si el anterior quedó sin llenado (el exchange
        deduplica por clientOrderId; un llenado nunca se reintenta)."""
        for attempt in (1, 2):
            if self.shutting_down:
                return None
            cid = self._cid(signal_id, "e", attempt)
            existing = storage.get_order(cid)
            if existing and existing["status"] == "FILLED":
                storage.log_event("INFO", "trade_skip", f"{cid}: entrada ya llenada; nada que hacer")
                return None
            if existing and existing["status"] not in storage.TERMINAL_ORDER_STATUSES:
                # Puede ser un crash antes de enviar: si no está en el exchange, se
                # reenvía con el MISMO cid (idempotente). Si está, se retoma el llenado.
                found = self._find_order_by_cid(cid, symbol)
                if found:
                    return self._after_entry_fill(symbol, signal_id, cid, found, sl_price, tp_price)
                storage.log_event("INFO", "trade_resume",
                                   f"{cid}: orden local sin correlato en el exchange; se reenvía")
            storage.insert_order(cid, symbol, "buy", "market", amount, role="entry", signal_id=signal_id)
            params = {"clientOrderId": cid, "positionSide": "BOTH",
                      "stopLossPrice": self._round_price(symbol, sl_price),
                      "takeProfitPrice": self._round_price(symbol, tp_price)}
            try:
                order = self._call("create_order", symbol, "market", "buy", amount, None, params)
            except ccxt.DuplicateOrderId:
                order = self._find_order_by_cid(cid, symbol)
                if order is None:
                    storage.update_order(cid, status="FAILED", error="DuplicateOrderId y no localizada")
                    storage.log_event("ERROR", "trade_error",
                                       f"{cid}: duplicada y no localizada en el exchange")
                    return None
            except ccxt.ExchangeError as e:  # auth, fondos, símbolo, orden inválida, duplicada...
                # ccxt.ExchangeError cubre InsufficientFunds/InvalidOrder/BadSymbol/
                # AuthenticationError (jerarquía verificada en ccxt 4.5.97). No se
                # reintenta: o bien no se puede operar, o bien ya existe la orden.
                storage.update_order(cid, status="REJECTED", error=f"{type(e).__name__}: {e}"[:300])
                storage.log_event("ERROR", "trade_rejected", f"{symbol}: {type(e).__name__}: {e}")
                self._alert(f"⛔ [{self.label}] {symbol}: orden rechazada ({type(e).__name__}). No se abre posición.")
                return None
            except Exception as e:  # reintentos agotados o error desconocido
                storage.update_order(cid, status="FAILED", error=f"{type(e).__name__}: {e}"[:300])
                storage.log_event("ERROR", "trade_error",
                                   f"{symbol}: fallo de ejecución ({type(e).__name__}: {e})")
                self._alert(f"⛔ [{self.label}] {symbol}: fallo de ejecución ({type(e).__name__}).")
                return None
            storage.update_order(cid, exchange_order_id=order.get("id"), status="SUBMITTED")
            filled = self._poll_fill(cid, order.get("id"), symbol, amount)
            if filled is None:
                # Sin llenado: cancelar el resto (si existía) y reintentar con cid nuevo.
                self._cancel_safe(order.get("id"), symbol)
                storage.update_order(cid, status="CANCELED", error="timeout sin llenado")
                storage.log_event("WARNING", "trade_timeout", f"{cid}: sin llenado en {self.poll_timeout:g}s")
                continue
            qty = filled.get("filled") or 0
            if qty <= 0:
                self._cancel_safe(order.get("id"), symbol)
                storage.update_order(cid, status="CANCELED", error="sin llenado")
                storage.log_event("WARNING", "trade_nofill", f"{symbol}: orden sin llenado; se canceló")
                continue
            if qty < amount * (1 - 1e-9):
                self._cancel_safe(order.get("id"), symbol)
                storage.update_order(cid, status="CANCELED", filled=qty, average=filled.get("average"))
                storage.log_event("WARNING", "trade_partial",
                                   f"{symbol}: llenado parcial {qty:g}/{amount:g}; resto cancelado")
                self._alert(f"⚠️ [{self.label}] {symbol}: llenado parcial {qty:g}/{amount:g}")
            else:
                storage.update_order(cid, status="FILLED", filled=qty, average=filled.get("average"))
            return self._after_entry_fill(symbol, signal_id, cid, filled, sl_price, tp_price)
        return None

    def _poll_fill(self, cid: str, exchange_id, symbol: str, amount: float):
        """Espera el llenado de la orden. Devuelve la última orden vista con llenado
        positivo (incluido el parcial en timeout) o None si nunca se llenó nada."""
        deadline = time.monotonic() + self.poll_timeout
        last_seen = None
        while time.monotonic() < deadline and not self._shutdown.is_set():
            order = None
            try:
                order = (self._call("fetch_order", exchange_id, symbol) if exchange_id
                         else self._find_order_by_cid(cid, symbol))
            except ccxt.OrderNotFound:
                order = self._find_order_by_cid(cid, symbol)
            except Exception as e:
                storage.log_event("WARNING", "poll_error",
                                   f"{symbol}: fetch_order falló ({type(e).__name__}); se reintenta")
            if order:
                last_seen = order
                status = (order.get("status") or "").lower()
                storage.update_order(cid, filled=order.get("filled") or 0, average=order.get("average"),
                                      status=self._map_status(status))
                if status in ("closed", "canceled", "expired", "rejected"):
                    return order
            self.sleep(self.poll_interval)
        if last_seen and (last_seen.get("filled") or 0) > 0:
            return last_seen  # parcial en timeout: el llamador cancela el resto
        return None

    def _find_order_by_cid(self, cid: str, symbol: str):
        try:
            orders = self._call("fetch_open_orders", symbol) or []
        except Exception:
            return None
        for order in orders:
            if order.get("clientOrderId") == cid:
                return order
        return None

    def _cancel_safe(self, exchange_id, symbol: str) -> None:
        if not exchange_id:
            return
        try:
            self._call("cancel_order", exchange_id, symbol)
        except Exception as e:
            storage.log_event("WARNING", "cancel_error",
                               f"{symbol}: no se pudo cancelar {exchange_id} ({type(e).__name__})")

    def _after_entry_fill(self, symbol: str, signal_id, cid: str, order: dict,
                          sl_price: float, tp_price: float):
        """Registra la posición con lo llenado y VERIFICA el SL en el exchange.
        Si el SL no se puede verificar, cierra la posición (nunca queda desnuda)."""
        qty = order.get("filled") or 0
        avg = order.get("average") or self._last_price(symbol) or 0.0
        if qty <= 0 or avg <= 0:
            storage.log_event("ERROR", "trade_error", f"{symbol}: llenado sin precio medio fiable; se aborta")
            return None
        pos_id = storage.insert_position(signal_id, symbol, "long", qty, avg, sl_price, tp_price)
        storage.log_event("INFO", "trade_open",
                           f"{symbol} LONG {qty:g} @ {avg:.8g} SL {sl_price:.8g} TP {tp_price:.8g} "
                           f"[{self.label}] cid={cid}")
        if self._verify_sl(symbol, order, sl_price):
            storage.update_position(pos_id, sl_verified=1)
            self._alert(f"✅ [{self.label}] Abierta LONG {symbol}: {qty:g} @ {avg:.6g} · SL verificado en el exchange")
        else:
            storage.log_event("CRITICAL", "sl_unverified",
                               f"{symbol}: SL no verificable tras abrir; se cierra la posición")
            self._alert(f"🚨 [{self.label}] {symbol}: el SL no se pudo verificar en el exchange → cerrando posición")
            self.close_position(pos_id, "sl_no_verificado")
        return pos_id

    def _verify_sl(self, symbol: str, entry_order: dict, sl_price: float) -> bool:
        """Busca el SL en el exchange: orden reduceOnly de venta con disparador
        ~sl_price, o el eco del precio de SL en la propia orden de entrada.
        Conservador: si no hay evidencia, devuelve False y se cierra la posición."""
        tolerance = abs(sl_price) * self.sl_tolerance_pct / 100.0
        try:
            open_orders = self._call("fetch_open_orders", symbol) or []
        except Exception as e:
            storage.log_event("WARNING", "sl_verify_error",
                               f"{symbol}: no se pudo consultar órdenes abiertas ({type(e).__name__})")
            open_orders = []
        for order in open_orders:
            side = (order.get("side") or "").lower()
            info = order.get("info") or {}
            reduce_only = bool(order.get("reduceOnly")) or str(info.get("reduceOnly", "")).lower() in ("true", "1")
            trigger = (order.get("triggerPrice") or order.get("price")
                       or info.get("triggerPrice") or info.get("stopLossPrice"))
            if side == "sell" and reduce_only and trigger:
                try:
                    if abs(float(trigger) - sl_price) <= tolerance:
                        return True
                except (TypeError, ValueError):
                    continue
        if entry_order:
            info = entry_order.get("info") or {}
            for key in ("stopLossPrice", "slPrice", "stopLoss"):
                value = info.get(key) or entry_order.get(key)
                if value:
                    try:
                        if abs(float(value) - sl_price) <= tolerance:
                            return True
                    except (TypeError, ValueError):
                        pass
        return False

    def _sl_on_exchange(self, symbol: str, sl_price: float) -> bool:
        return self._verify_sl(symbol, None, sl_price)

    def _sl_from_open_orders(self, symbol: str, side: str):
        """SL candidato sacado de las órdenes abiertas del símbolo: la orden stop
        reduceOnly opuesta a la posición. Defensa adicional por si el exchange no
        expone el SL dentro del objeto posición (posible en BingX real: sin
        verificar contra docs oficiales)."""
        try:
            orders = self._call("fetch_open_orders", symbol) or []
        except Exception:
            return None
        opposite = "sell" if side == "long" else "buy"
        for order in orders:
            info = order.get("info") or {}
            reduce_only = bool(order.get("reduceOnly")) or str(info.get("reduceOnly", "")).lower() in ("true", "1")
            trigger = order.get("triggerPrice") or info.get("triggerPrice")
            if ((order.get("side") or "").lower() == opposite and reduce_only
                    and (order.get("type") or "").lower() == "stop" and trigger):
                try:
                    return float(trigger)
                except (TypeError, ValueError):
                    continue
        return None

    def _recent_exit_price(self, symbol: str, fallback):
        """Precio de la última ejecución propia del símbolo (fetch_my_trades, existe
        en ccxt.bingx verificado). Sirve para PnL y motivo de cierre más exactos que
        el precio actual en la reconciliación."""
        try:
            trades = self._call("fetch_my_trades", symbol, None, 5) or []
            if trades:
                price = trades[-1].get("price")
                if price:
                    return float(price)
        except Exception as e:
            storage.log_event("DEBUG", "exit_price",
                               f"{symbol}: fetch_my_trades no disponible ({type(e).__name__})")
        return self._last_price(symbol) or fallback

    # ---------- cierre ----------

    def close_position(self, position_id: int, reason: str) -> bool:
        """Cierra una posición del libro con una orden market reduceOnly idempotente.
        Si el cierre falla, deja rastro CRITICAL y pide atención manual: la posición
        del exchange (si existe) sigue protegida por su SL/TP adjunto."""
        pos = storage.get_position(position_id)
        if not pos or pos["status"] != "OPEN":
            return False
        symbol, side, amount = pos["symbol"], pos["side"], pos["amount"]
        exit_side = "sell" if side == "long" else "buy"
        cid = self._cid_position(position_id, "x")
        storage.insert_order(cid, symbol, exit_side, "market", amount, role="close",
                              signal_id=pos["signal_id"], reduce_only=True)
        try:
            order = self._call("create_order", symbol, "market", exit_side, amount, None,
                               {"clientOrderId": cid, "reduceOnly": True, "positionSide": "BOTH"})
        except ccxt.DuplicateOrderId:
            order = self._find_order_by_cid(cid, symbol)
            if order is None:
                storage.log_event("ERROR", "close_error", f"{symbol}: cierre duplicado y no localizado")
                return False
        except Exception as e:
            storage.update_order(cid, status="FAILED", error=f"{type(e).__name__}: {e}"[:300])
            storage.log_event("CRITICAL", "close_error",
                               f"{symbol}: NO SE PUDO CERRAR ({type(e).__name__}: {e})")
            self._alert(f"🚨 [{self.label}] {symbol}: fallo al cerrar la posición ({type(e).__name__}). "
                        f"Requiere atención manual; el SL/TP adjunto sigue en el exchange.")
            return False
        storage.update_order(cid, exchange_order_id=order.get("id"), status="SUBMITTED")
        filled = self._poll_fill(cid, order.get("id"), symbol, amount)
        qty = (filled or {}).get("filled") or 0
        if qty <= 0:
            self._cancel_safe((order or {}).get("id"), symbol)
            storage.update_order(cid, status="CANCELED", error="cierre sin llenado")
            storage.log_event("CRITICAL", "close_nofill",
                               f"{symbol}: el cierre no se llenó; la posición sigue abierta")
            self._alert(f"🚨 [{self.label}] {symbol}: el cierre no se llenó. Revisar manualmente.")
            return False
        if qty < amount * (1 - 1e-9):
            self._cancel_safe(order.get("id"), symbol)
            storage.log_event("WARNING", "close_partial", f"{symbol}: cierre parcial {qty:g}/{amount:g}")
        avg = filled.get("average") or self._last_price(symbol) or pos["entry_price"]
        pnl = (avg - pos["entry_price"]) * qty if side == "long" else (pos["entry_price"] - avg) * qty
        storage.update_order(cid, status="FILLED", filled=qty, average=avg)
        storage.update_position(position_id, status="CLOSED", closed_ts=time.time(), exit_price=avg,
                                 realized_pnl=pnl, close_reason=reason)
        self._cancel_protective_orders(symbol)
        storage.log_event("INFO", "trade_close",
                           f"{symbol} cerrada ({reason}): {qty:g} @ {avg:.8g} · PnL {pnl:+.2f} USDT [{self.label}]")
        self._alert(f"{'🟢' if pnl >= 0 else '🔴'} [{self.label}] Cerrada {symbol} ({reason}): "
                    f"PnL {pnl:+.2f} USDT")
        return True

    def _cancel_protective_orders(self, symbol: str) -> None:
        """Best effort: cancela reduceOnly restantes del símbolo (hermanos de SL/TP).
        En BingX real los adjuntos suelen cancelarse solos al cerrar la posición."""
        try:
            orders = self._call("fetch_open_orders", symbol) or []
        except Exception:
            return
        for order in orders:
            if order.get("reduceOnly"):
                self._cancel_safe(order.get("id"), symbol)

    # ---------- reconciliación (el exchange manda) ----------

    def reconcile(self) -> int:
        """Alinea el libro del bot con el exchange y reacciona. Devuelve el nº de
        discrepancias corregidas (-1 si ni siquiera pudo consultar posiciones)."""
        try:
            ex_positions = self._call("fetch_positions") or []
        except Exception as e:
            storage.log_event("ERROR", "reconcile_error",
                               f"fetch_positions falló ({type(e).__name__}: {e})")
            return -1
        ex_by_symbol = {}
        for position in ex_positions:
            size = abs(float(position.get("contracts") or 0)) * float(position.get("contractSize") or 1)
            if size <= 0:
                continue
            ex_by_symbol[position["symbol"]] = {
                "size": size, "side": position.get("side") or "long",
                "entry": float(position.get("entryPrice") or 0), "raw": position}
        db_open = {row["symbol"]: row for row in storage.open_positions()}
        discrepancies = 0
        # 1) En el libro pero NO en el exchange: se cerró allí (SL/TP disparado o manual).
        for symbol, row in db_open.items():
            if symbol in ex_by_symbol:
                continue
            exit_price = self._recent_exit_price(symbol, row["entry_price"])
            reason = self._infer_exit_reason(row, exit_price)
            pnl = ((exit_price - row["entry_price"]) * row["amount"] if row["side"] == "long"
                   else (row["entry_price"] - exit_price) * row["amount"])
            storage.update_position(row["id"], status="CLOSED", closed_ts=time.time(),
                                     exit_price=exit_price, realized_pnl=pnl, close_reason=reason)
            discrepancies += 1
            storage.log_event("INFO", "reconcile_closed",
                               f"{symbol}: ya no está en el exchange; cerrada en el libro como {reason} "
                               f"(PnL estimado {pnl:+.2f} USDT)")
            self._alert(f"ℹ️ [{self.label}] {symbol}: posición cerrada en el exchange ({reason}). "
                        f"PnL estimado {pnl:+.2f} USDT.")
        # 2) En el exchange pero NO en el libro: adoptar; sin SL verificable, cerrar.
        for symbol, ex in ex_by_symbol.items():
            if symbol in db_open:
                row = db_open[symbol]
                if abs(ex["size"] - row["amount"]) > 1e-9:
                    storage.update_position(row["id"], amount=ex["size"],
                                             entry_price=ex["entry"] or row["entry_price"])
                    discrepancies += 1
                    storage.log_event("WARNING", "reconcile_amount",
                                       f"{symbol}: tamaño ajustado al exchange ({ex['size']:g})")
                continue
            side = "long" if ex["side"] == "long" else "short"
            pos_id = storage.insert_position(None, symbol, side, ex["size"],
                                              ex["entry"] or self._last_price(symbol) or 0.0)
            discrepancies += 1
            sl = self._extract_sl(ex["raw"]) or self._sl_from_open_orders(symbol, side)
            if sl and self._sl_on_exchange(symbol, sl):
                storage.update_position(pos_id, sl_price=sl, sl_verified=1)
                storage.log_event("WARNING", "reconcile_adopted",
                                   f"{symbol}: posición del exchange adoptada CON SL verificado")
                self._alert(f"⚠️ [{self.label}] {symbol}: posición del exchange no registrada, "
                            f"adoptada con SL verificado.")
            else:
                storage.log_event("CRITICAL", "reconcile_unmanaged",
                                   f"{symbol}: posición del exchange SIN SL gestionable; se cierra")
                self._alert(f"🚨 [{self.label}] {symbol}: posición en el exchange sin SL verificable → cerrando.")
                self.close_position(pos_id, "sin_sl_en_exchange")
        # 3) Órdenes abiertas del libro: refrescar contra el exchange.
        for row in storage.open_orders():
            self._refresh_order(row)
        storage.log_event("INFO", "reconcile",
                           f"exchange: {len(ex_by_symbol)} posiciones · libro: {len(db_open)} · "
                           f"discrepancias: {discrepancies}")
        return discrepancies

    def _refresh_order(self, row: dict) -> None:
        cid = row["client_order_id"]
        order = None
        try:
            if row.get("exchange_order_id"):
                order = self._call("fetch_order", row["exchange_order_id"], row["symbol"])
            else:
                order = self._find_order_by_cid(cid, row["symbol"])
        except ccxt.OrderNotFound:
            order = None
        except Exception:
            return  # fallo transitorio: se reintenta en la próxima reconciliación
        if order is None:
            age = time.time() - (row.get("created_ts") or 0)
            if age > self.stale_order_seconds:
                storage.update_order(cid, status="FAILED", error="no localizada en el exchange")
                storage.log_event("WARNING", "stale_order",
                                   f"{cid}: orden abierta no localizada tras {age:.0f}s; marcada FAILED")
            return
        status = (order.get("status") or "").lower()
        storage.update_order(cid, filled=order.get("filled") or 0, average=order.get("average"),
                              status=self._map_status(status))

    @staticmethod
    def _extract_sl(position: dict):
        """SL declarado por el exchange en la posición (campo sin verificar en docs
        oficiales: se busca defensivamente; si no está, se trata como no gestionado)."""
        info = position.get("info") or {}
        for key in ("stopLossPrice", "slPrice", "stopLoss"):
            value = info.get(key) or position.get(key)
            if value:
                try:
                    parsed = float(value)
                    if parsed > 0:
                        return parsed
                except (TypeError, ValueError):
                    continue
        return None

    @staticmethod
    def _infer_exit_reason(position: dict, exit_price: float) -> str:
        tolerance = 0.02  # 2%: holgado, solo para etiquetar el motivo estimativo
        sl, tp = position.get("sl_price"), position.get("tp_price")
        if sl and sl > 0 and abs(exit_price - sl) / sl <= tolerance:
            return "sl"
        if tp and tp > 0 and abs(exit_price - tp) / tp <= tolerance:
            return "tp"
        return "cerrada_en_exchange"

    def startup(self) -> str:
        """Reconciliación inicial + resumen para el mensaje de arranque."""
        discrepancies = self.reconcile()
        positions = len(storage.open_positions())
        if discrepancies < 0:
            return (f"🤖 Capa de ejecución [{self.label}] lista, pero la reconciliación inicial "
                    f"falló (¿conexión?). Se reintentará en el siguiente ciclo.")
        estado = "sin discrepancias" if discrepancies == 0 else f"{discrepancies} discrepancias corregidas"
        return (f"🤖 Capa de ejecución [{self.label}] lista · reconciliación inicial: {estado} · "
                f"posiciones abiertas: {positions}")


# ---------- construcción del cliente y verificación de endpoints ----------

def build_client(dry_run: bool, api_key: str = "", api_secret: str = "", vst: bool = False,
                 price_fn=None, state_path: str = None):
    """Devuelve el cliente de ejecución según el modo. Con dry_run=True devuelve
    SimBingX (nunca órdenes reales). Con dry_run=False exige claves: si faltan,
    termina de forma EXPLÍCITA (no hay fallback silencioso a simulado)."""
    if dry_run:
        from sim_exchange import SimBingX
        return SimBingX(price_fn=price_fn, state_path=state_path)
    if not api_key or not api_secret:
        raise SystemExit("DRY_RUN=false requiere BINGX_API_KEY y BINGX_API_SECRET en el entorno. "
                         "No existe fallback silencioso a simulado: corrige la configuración "
                         "o pon DRY_RUN=true.")
    client = ccxt.bingx({"apiKey": api_key, "secret": api_secret, "enableRateLimit": True,
                         "timeout": 20000, "options": {"defaultType": "swap"}})
    if vst:
        client.set_sandbox_mode(True)  # cambia todas las URLs a open-api-vst (verificado en ccxt 4.5.97)
    return client


def verify_bingx(vst: bool = False, api_key: str = "", api_secret: str = "") -> bool:
    """Verificación SOLO DE LECTURA de los endpoints de BingX (regla 2 del encargo).
    No coloca órdenes. Con claves, además comprueba los endpoints privados de
    lectura. Imprime el resultado de cada comprobación y devuelve True si todo OK.
    Uso: python main.py --verify-bingx [--vst] (lee claves del entorno)."""
    client = ccxt.bingx({"enableRateLimit": True, "timeout": 20000, "options": {"defaultType": "swap"}})
    if api_key and api_secret:
        client.apiKey = api_key
        client.secret = api_secret
    if vst:
        client.set_sandbox_mode(True)
    print(f"Entorno: {'VST (demo)' if vst else 'producción'} · base swap: {client.urls['api']['swap']}")
    ok = True

    def check(name, fn):
        nonlocal ok
        try:
            result = fn()
            print(f"  ✓ {name}: {str(result)[:140]}")
        except Exception as e:
            ok = False
            print(f"  ✗ {name}: {type(e).__name__}: {str(e)[:140]}")

    print("Endpoints públicos:")
    check("fetch_time", client.fetch_time)
    check("fetch_ticker BTC/USDT:USDT", lambda: client.fetch_ticker("BTC/USDT:USDT")["last"])
    check("fetch_order_book BTC/USDT:USDT (niveles bid)", lambda: len(client.fetch_order_book("BTC/USDT:USDT")["bids"]))
    check("fetch_funding_rate BTC/USDT:USDT", lambda: client.fetch_funding_rate("BTC/USDT:USDT")["fundingRate"])
    check("load_markets (nº mercados)", lambda: len(client.load_markets()))
    if api_key and api_secret:
        print("Endpoints privados (solo lectura):")
        check("fetch_balance", lambda: client.fetch_balance()["USDT"].get("free"))
        check("fetch_positions (nº)", lambda: len(client.fetch_positions()))
        check("fetch_open_orders (nº)", lambda: len(client.fetch_open_orders()))
    else:
        print("Endpoints privados: OMITIDOS (sin BINGX_API_KEY/BINGX_API_SECRET en el entorno).")
    print("Resultado:", "TODO OK" if ok else "HAY FALLOS (ver arriba)")
    return ok
