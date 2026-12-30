"""Exchange BingX simulado (FASE 1): misma interfaz del subconjunto de ccxt que
usa execution.py. Se usa con DRY_RUN=true y en los tests. NUNCA habla con BingX.

Semántica simulada (conservadora y verificable en test_execution.py):
- Las órdenes market se llenan al instante al precio de referencia (con slippage
  opcional); con `partial_fill_fraction < 1` llenan una fracción y el resto en la
  siguiente consulta (llenado parcial).
- `stopLossPrice`/`takeProfitPrice` adjuntos a una orden de entrada se materializan
  como órdenes abiertas reduceOnly visibles en fetch_open_orders (como el SL/TP
  adjunto real de BingX).
- `set_price()` (o el price_fn inyectado) dispara SL/TP como lo haría el exchange:
  el stop de un LONG salta cuando precio <= disparador; el TP limit cuando precio >=.
- clientOrderId duplicado -> ccxt.DuplicateOrderId (idempotencia del lado exchange).
- `inject_errors` permite forzar fallos transitorios para probar reintentos.
- Persistencia opcional en SQLite (tabla sim_state) para que el DRY_RUN sobreviva
  reinicios y redeplloys, igual que el estado del bot.
"""
import json
import logging
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from decimal import ROUND_FLOOR, Decimal

import ccxt

logger = logging.getLogger(__name__)

AMOUNT_STEP = 1e-8  # precisión simulada (la real de BingX: verificar por símbolo en VST)


class SimBingX:
    """Exchange simulado con la forma de ccxt.bingx (subset usado por execution)."""

    def __init__(self, price_fn=None, slippage_bps: float = 0.0, state_path: str = None,
                 partial_fill_fraction: float = 1.0, fail_attached_sl: bool = False,
                 stall_partial: bool = False):
        self.price_fn = price_fn            # callable(symbol) -> float | None
        self.slippage_bps = slippage_bps
        self.partial_fill_fraction = partial_fill_fraction
        self.fail_attached_sl = fail_attached_sl  # hook de test: SL adjunto no se crea
        self.stall_partial = stall_partial          # hook de test: el parcial no se completa
        self._lock = threading.RLock()
        self._orders: dict = {}             # id -> order
        self._by_cid: dict = {}             # clientOrderId -> id
        self._positions: dict = {}          # symbol -> {'qty': firmado, 'entry': float}
        self._prices: dict = {}             # symbol -> float
        self._trades: list = []             # ejecuciones (para fetch_my_trades)
        self._counter = 0
        self.inject_errors: list = []       # [(metodo, excepcion), ...] FIFO
        self.leverage_set: dict = {}
        self.position_mode_set = None
        self._state_path = state_path
        if state_path:
            self._init_state_table()
            self._load_state()

    # ---------- persistencia (DRY_RUN resistente a reinicios) ----------

    def _init_state_table(self):
        with closing(sqlite3.connect(self._state_path, timeout=15)) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS sim_state (key TEXT PRIMARY KEY, value TEXT)")

    def _load_state(self):
        try:
            with closing(sqlite3.connect(self._state_path, timeout=15)) as conn:
                row = conn.execute("SELECT value FROM sim_state WHERE key='state'").fetchone()
            if not row:
                return
            data = json.loads(row[0])
            self._orders = data.get("orders", {})
            self._by_cid = data.get("by_cid", {})
            self._positions = data.get("positions", {})
            self._prices = data.get("prices", {})
            self._trades = data.get("trades", [])
            self._counter = data.get("counter", 0)
            logger.info("SimBingX: estado simulado restaurado (%d órdenes, %d posiciones)",
                        len(self._orders), len(self._positions))
        except Exception as e:  # estado corrupto: se empieza de cero, pero se avisa
            logger.error("SimBingX: no se pudo restaurar el estado (%s); se empieza de cero", e)

    def _save_state(self):
        if not self._state_path:
            return
        data = {"orders": self._orders, "by_cid": self._by_cid, "positions": self._positions,
                "prices": self._prices, "trades": self._trades[-500:], "counter": self._counter}
        with closing(sqlite3.connect(self._state_path, timeout=15)) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO sim_state (key, value) VALUES ('state', ?)",
                         (json.dumps(data),))

    # ---------- utilidades internas ----------

    def _maybe_fail(self, method: str):
        with self._lock:
            if self.inject_errors and self.inject_errors[0][0] == method:
                _, exc = self.inject_errors.pop(0)
                raise exc

    def _new_id(self) -> str:
        self._counter += 1
        return f"SIM-{self._counter:08d}-{uuid.uuid4().hex[:6]}"

    def _price_of(self, symbol: str):
        if self.price_fn:
            try:
                p = self.price_fn(symbol)
                if p:
                    self._prices[symbol] = float(p)
            except Exception:
                pass
        return self._prices.get(symbol)

    def set_price(self, symbol: str, price: float):
        """Fija el precio de referencia y evalúa disparos de SL/TP (como el real)."""
        with self._lock:
            self._prices[symbol] = float(price)
            self._check_triggers(symbol)
            self._save_state()

    def _refresh(self, symbol: str = None):
        symbols = [symbol] if symbol else list(self._prices.keys())
        for sym in symbols:
            self._price_of(sym)
            self._check_triggers(sym)

    def _check_triggers(self, symbol: str):
        price = self._price_of(symbol)
        if not price:
            return
        for order in list(self._orders.values()):
            if order["symbol"] != symbol or order["status"] != "open":
                continue
            if not order.get("reduceOnly") or order["type"] not in ("stop", "limit"):
                continue
            trig = order.get("triggerPrice") or order.get("price")
            if not trig:
                continue
            if order["type"] == "stop":
                hit = price <= trig if order["side"] == "sell" else price >= trig
            else:  # limit
                hit = price <= order["price"] if order["side"] == "buy" else price >= order["price"]
            if hit:
                self._fill(order, trig)

    def _apply_fill(self, symbol: str, side: str, qty: float, price: float, reduce_only: bool):
        pos = self._positions.get(symbol) or {"qty": 0.0, "entry": None}
        delta = qty if side == "buy" else -qty
        new_qty = pos["qty"] + delta
        if reduce_only:
            if pos["qty"] == 0.0:
                raise ccxt.InvalidOrder(f"reduceOnly sin posición en {symbol}")
            if pos["qty"] > 0 and new_qty < 0:
                new_qty = 0.0
            if pos["qty"] < 0 and new_qty > 0:
                new_qty = 0.0
        if new_qty == 0.0:
            self._positions.pop(symbol, None)
        elif pos["qty"] == 0.0 or (pos["qty"] > 0) != (new_qty > 0):
            self._positions[symbol] = {"qty": new_qty, "entry": price}  # posición nueva o cruce
        elif abs(new_qty) > abs(pos["qty"]):
            total = abs(pos["qty"]) + abs(delta)
            self._positions[symbol] = {"qty": new_qty,
                                       "entry": (abs(pos["qty"]) * pos["entry"] + abs(delta) * price) / total}
        else:
            self._positions[symbol] = {"qty": new_qty, "entry": pos["entry"]}  # reduce: entrada igual
        self._trades.append({"symbol": symbol, "side": side, "amount": qty, "price": price,
                             "timestamp": int(time.time() * 1000), "order": None})
        if symbol not in self._positions:
            # posición cerrada: cualquier orden reduceOnly abierta de ese símbolo muere
            for other in self._orders.values():
                if other["symbol"] == symbol and other["status"] == "open" and other.get("reduceOnly"):
                    other["status"] = "canceled"

    def _fill(self, order: dict, price: float):
        slip = price * self.slippage_bps / 10000.0
        fill_price = price + slip if order["side"] == "buy" else price - slip
        order["filled"] = order["amount"]
        order["average"] = fill_price
        order["status"] = "closed"
        self._apply_fill(order["symbol"], order["side"], order["amount"], fill_price,
                         bool(order.get("reduceOnly")))
        if self._trades:
            self._trades[-1]["order"] = order["id"]
        self._save_state()

    def _public_order(self, order: dict) -> dict:
        return {k: v for k, v in order.items() if not k.startswith("_")}

    # ---------- interfaz tipo ccxt (subset usado por execution.py) ----------

    def load_markets(self, reload=False, params={}):
        return {}

    def market(self, symbol: str) -> dict:
        base = symbol.split("/")[0]
        return {"id": symbol, "symbol": symbol, "base": base, "quote": "USDT", "active": True,
                "swap": True, "contract": True, "linear": True, "contractSize": 1,
                "precision": {"amount": 8, "price": 8, "tickSize": 1e-8},
                "limits": {"amount": {"min": 1e-8}, "cost": {"min": 1.0}}, "info": {"simulated": True}}

    def amount_to_precision(self, symbol: str, amount) -> str:
        # Decimal con redondeo hacia abajo, como el ccxt real (evita ruido binario
        # tipo 499.99999999 en tamaños que deberían ser exactos). OJO: solo se
        # recortan ceros DESPUÉS de un punto decimal; '500' no puede quedar en '5'.
        step = Decimal(str(AMOUNT_STEP))
        quantized = (Decimal(str(amount)) / step).to_integral_value(rounding=ROUND_FLOOR) * step
        text = format(quantized.normalize(), "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text or "0"

    def price_to_precision(self, symbol: str, price) -> str:
        return f"{round(float(price), 8):.8f}".rstrip("0").rstrip(".") or "0"

    def fetch_ticker(self, symbol: str, params={}) -> dict:
        self._maybe_fail("fetch_ticker")
        price = self._price_of(symbol)
        if not price:
            raise ccxt.BadSymbol(f"sin precio simulado para {symbol}")
        return {"symbol": symbol, "last": price, "bid": price * 0.9995, "ask": price * 1.0005,
                "timestamp": int(time.time() * 1000)}

    def fetch_balance(self, params={}) -> dict:
        self._maybe_fail("fetch_balance")
        return {"USDT": {"free": 10000.0, "used": 0.0, "total": 10000.0},
                "timestamp": int(time.time() * 1000), "info": {"simulated": True}}

    def set_leverage(self, leverage: int, symbol: str = None, params={}) -> dict:
        self._maybe_fail("set_leverage")
        self.leverage_set[symbol] = int(leverage)
        return {"leverage": int(leverage), "symbol": symbol}

    def set_position_mode(self, hedged: bool, symbol: str = None, params={}) -> dict:
        self._maybe_fail("set_position_mode")
        self.position_mode_set = bool(hedged)
        return {"hedged": bool(hedged)}

    def create_order(self, symbol: str, order_type: str, side: str, amount: float,
                     price: float = None, params: dict = {}) -> dict:
        self._maybe_fail("create_order")
        with self._lock:
            cid = params.get("clientOrderId")
            if cid and cid in self._by_cid:
                raise ccxt.DuplicateOrderId(f"clientOrderId duplicado: {cid}")
            amount = float(amount)
            if amount <= 0:
                raise ccxt.InvalidOrder("amount debe ser > 0")
            order = {"id": self._new_id(), "clientOrderId": cid, "symbol": symbol, "side": side,
                     "type": order_type, "amount": amount, "filled": 0.0, "average": None,
                     "price": price, "triggerPrice": params.get("triggerPrice"),
                     "reduceOnly": bool(params.get("reduceOnly")),
                     "status": "open",
                     "info": {"simulated": True, "positionSide": params.get("positionSide")}}
            self._orders[order["id"]] = order
            if cid:
                self._by_cid[cid] = order["id"]
            if order_type == "market":
                ref = self._price_of(symbol)
                if not ref:
                    raise ccxt.BadSymbol(f"sin precio simulado para {symbol}")
                fraction = self.partial_fill_fraction if 0 < self.partial_fill_fraction < 1 else 1.0
                if fraction < 1.0:
                    # llenado parcial: la fracción ahora, el resto en el siguiente fetch_order
                    fill_qty = amount * fraction
                    slip = ref * self.slippage_bps / 10000.0
                    order["filled"] = fill_qty
                    order["average"] = ref + slip if side == "buy" else ref - slip
                    self._apply_fill(symbol, side, fill_qty, order["average"], bool(order["reduceOnly"]))
                else:
                    self._fill(order, ref)
            if order_type == "market" and not order["reduceOnly"]:
                order["_attach"] = {"stopLossPrice": params.get("stopLossPrice"),
                                    "takeProfitPrice": params.get("takeProfitPrice")}
            self._maybe_attach(order)
            self._save_state()
            return self._public_order(order)

    def _maybe_attach(self, order: dict):
        """SL/TP adjuntos: se materializan como órdenes reduceOnly abiertas con el
        tamaño de posición llenado. Se adjuntan al primer llenado positivo (también
        en parciales) y su tamaño se resincroniza cuando termina el llenado."""
        if order.get("reduceOnly") or order.get("_attached") or order["filled"] <= 0:
            return
        attach = order.get("_attach") or {}
        if self.fail_attached_sl and attach.get("stopLossPrice"):
            return  # hook de test: el exchange NO crea el SL adjunto
        order["_attached"] = True
        for key, otype in (("stopLossPrice", "stop"), ("takeProfitPrice", "limit")):
            trig = attach.get(key)
            if not trig:
                continue
            cond = {"id": self._new_id(), "clientOrderId": f"{order['clientOrderId'] or 'x'}-{key}",
                    "symbol": order["symbol"], "side": "sell" if order["side"] == "buy" else "buy",
                    "type": otype, "amount": order["filled"], "filled": 0.0,
                    "average": None, "price": float(trig) if otype == "limit" else None,
                    "triggerPrice": float(trig) if otype == "stop" else None,
                    "reduceOnly": True, "status": "open",
                    "info": {"simulated": True, "attachedTo": order["id"]}}
            self._orders[cond["id"]] = cond
            if cond["clientOrderId"]:
                self._by_cid[cond["clientOrderId"]] = cond["id"]

    def _resync_attached(self, order: dict):
        """Tras completar un llenado parcial, el SL/TP adjunto pasa a cubrir el total."""
        for other in self._orders.values():
            if other.get("info", {}).get("attachedTo") == order["id"] and other["status"] == "open":
                other["amount"] = order["filled"]

    def fetch_order(self, id: str, symbol: str = None, params={}) -> dict:
        self._maybe_fail("fetch_order")
        with self._lock:
            self._refresh(symbol)
            order = self._orders.get(id)
            if not order:
                raise ccxt.OrderNotFound(f"orden {id} no encontrada")
            if (order["type"] == "market" and order["status"] == "open"
                    and 0 < order["filled"] < order["amount"] and not self.stall_partial):
                ref = self._price_of(order["symbol"]) or order["average"]
                self._apply_fill(order["symbol"], order["side"], order["amount"] - order["filled"],
                                 ref, bool(order["reduceOnly"]))
                order["filled"] = order["amount"]
                order["average"] = ref
                order["status"] = "closed"
                self._maybe_attach(order)
                self._resync_attached(order)
                self._save_state()
            return self._public_order(order)

    def fetch_open_orders(self, symbol: str = None, params={}) -> list:
        self._maybe_fail("fetch_open_orders")
        with self._lock:
            self._refresh(symbol)
            return [self._public_order(o) for o in self._orders.values()
                    if o["status"] == "open" and (not symbol or o["symbol"] == symbol)]

    def cancel_order(self, id: str, symbol: str = None, params={}) -> dict:
        self._maybe_fail("cancel_order")
        with self._lock:
            order = self._orders.get(id)
            if not order:
                raise ccxt.OrderNotFound(f"orden {id} no encontrada")
            if order["status"] == "open":
                order["status"] = "canceled"
                self._save_state()
            return self._public_order(order)

    def fetch_positions(self, symbols: list = None, params={}) -> list:
        self._maybe_fail("fetch_positions")
        with self._lock:
            self._refresh()
            out = []
            for sym, pos in list(self._positions.items()):
                if symbols and sym not in symbols:
                    continue
                price = self._price_of(sym) or pos["entry"]
                size = abs(pos["qty"])
                out.append({"symbol": sym, "side": "long" if pos["qty"] > 0 else "short",
                            "contracts": size, "contractSize": 1, "entryPrice": pos["entry"],
                            "markPrice": price, "notional": size * price,
                            "unrealizedPnl": (price - pos["entry"]) * pos["qty"],
                            "timestamp": int(time.time() * 1000),
                            "initialMargin": size * price / 3,
                            "leverage": self.leverage_set.get(sym, 3), "info": {"simulated": True}})
            return out

    def fetch_my_trades(self, symbol: str = None, since: int = None, limit: int = None, params={}) -> list:
        with self._lock:
            trades = [t for t in self._trades if not symbol or t["symbol"] == symbol]
            return trades[-(limit or 100):]
