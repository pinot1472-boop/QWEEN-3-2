"""Pruebas de la capa de ejecución (FASE 1) con exchange simulado. Sin red.

Ejecutar: python -m unittest test_execution -v
Cubren: idempotencia con clientOrderId, SL verificado al abrir (y cierre si falla),
llenados parciales, órdenes rechazadas, reintentos con backoff solo para errores
transitorios, reconciliación (el exchange manda), apagado limpio y modos de cliente.
"""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "test_execution.db")

import ccxt  # noqa: E402

import execution  # noqa: E402
import sim_exchange  # noqa: E402
import storage  # noqa: E402
from exchange import Ticker  # noqa: E402

SYMBOL = "ABC/USDT:USDT"
PRICE = 2.0
NOTIONAL = 25.0  # -> 12.5 unidades a precio 2.0


def make_signal(base="ABC"):
    mex = Ticker("mexc", "spot", f"{base}/USDT", base, base, PRICE, 40.0, 5e6)
    bx = Ticker("bingx", "swap", f"{base}/USDT:USDT", base, base, PRICE, 40.0, 5e6)
    return {"base": base, "kind": "PUMP", "markets": [mex, bx], "main": mex, "price": PRICE,
            "score": 80, "risks": [], "warnings": []}


class _StuckOrderClient:
    """Cliente de prueba: la orden de mercado existe pero NUNCA se llena.
    Sirve para ejercitar el timeout de llenado sin depender del simulado."""

    def __init__(self):
        self.calls = []

    def amount_to_precision(self, symbol, amount):
        return str(amount)

    def price_to_precision(self, symbol, price):
        return str(price)

    def fetch_ticker(self, symbol, params={}):
        return {"last": PRICE}

    def set_position_mode(self, hedged, symbol=None, params={}):
        return {}

    def set_leverage(self, leverage, symbol=None, params={}):
        return {}

    def create_order(self, symbol, type_, side, amount, price=None, params={}):
        self.calls.append(("create", params.get("clientOrderId")))
        return {"id": f"X{len(self.calls)}", "clientOrderId": params.get("clientOrderId"),
                "status": "open", "filled": 0.0, "average": None}

    def fetch_order(self, id_, symbol=None, params={}):
        return {"id": id_, "status": "open", "filled": 0.0, "average": None}

    def fetch_open_orders(self, symbol=None, params={}):
        return []

    def cancel_order(self, id_, symbol=None, params={}):
        return {"id": id_, "status": "canceled"}

    def fetch_positions(self, symbols=None, params={}):
        return []


class ExecTestBase(unittest.TestCase):
    """DB temporal aislada por test + avisos capturados + sleeps instantáneos."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmp, "bot.db")
        patcher = mock.patch.object(storage, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        storage.init_db()
        self.alerts = []

    def make_sim(self, price=PRICE, **kwargs):
        sim = sim_exchange.SimBingX(**kwargs)
        sim.set_price(SYMBOL, price)
        return sim

    def make_executor(self, client, **kwargs):
        kwargs.setdefault("dry_run", True)
        kwargs.setdefault("label", "TEST")
        kwargs.setdefault("notifier", lambda text: (self.alerts.append(text), True)[1])
        kwargs.setdefault("sleep", lambda s: None)
        kwargs.setdefault("notional_usd", NOTIONAL)
        kwargs.setdefault("poll_timeout", 0.3)
        kwargs.setdefault("poll_interval", 0.02)
        kwargs.setdefault("rate_limiter", execution.RateLimiter(0))
        return execution.Executor(client, **kwargs)

    def open_position(self, ex, signal_id=1, signal=None):
        return ex.on_signal(signal or make_signal(), signal_id)

    def alerts_text(self):
        return "\n".join(self.alerts)


class TestRetryAndRateLimit(unittest.TestCase):
    def test_reintenta_solo_errores_transitorios(self):
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise ccxt.NetworkError("caída de red")
            return "ok"

        result = execution.call_with_retry(flaky, attempts=4, base_delay=0.01, sleep=lambda s: None)
        self.assertEqual(result, "ok")
        self.assertEqual(len(calls), 3)

    def test_error_no_transitorio_no_se_reintenta(self):
        calls = []

        def rejected():
            calls.append(1)
            raise ccxt.InvalidOrder("cantidad mínima")

        with self.assertRaises(ccxt.InvalidOrder):
            execution.call_with_retry(rejected, attempts=4, base_delay=0.01, sleep=lambda s: None)
        self.assertEqual(len(calls), 1)

    def test_agota_intentos_y_propaga(self):
        def always_down():
            raise ccxt.RequestTimeout("timeout")

        with self.assertRaises(ccxt.RequestTimeout):
            execution.call_with_retry(always_down, attempts=3, base_delay=0.01, sleep=lambda s: None)

    def test_backoff_es_creciente(self):
        delays = []

        def always_down():
            raise ccxt.NetworkError("x")

        with self.assertRaises(ccxt.NetworkError):
            execution.call_with_retry(always_down, attempts=4, base_delay=1.0, max_delay=100.0,
                                      sleep=delays.append)
        self.assertEqual(len(delays), 3)
        # Sobre exponencial con jitter x[0.5, 1.5]: esperados 1s, 2s, 4s.
        # Con jitter, delays adyacentes pueden solaparse, pero el sobre es exacto
        # y delays[2] > delays[0] está garantizado (mín 2.0 > máx 1.5).
        for i, delay in enumerate(delays):
            esperado = 1.0 * (2 ** i)
            self.assertGreaterEqual(delay, esperado * 0.5 - 1e-9)
            self.assertLessEqual(delay, esperado * 1.5 + 1e-9)
        self.assertGreater(delays[2], delays[0])

    def test_rate_limiter_respeta_el_intervalo_minimo(self):
        limiter = execution.RateLimiter(0.08)
        limiter.wait()
        start = time.monotonic()
        limiter.wait()
        self.assertGreaterEqual(time.monotonic() - start, 0.07)


class TestOpenAndIdempotency(ExecTestBase):
    def test_abre_posicion_con_sl_verificado(self):
        ex = self.make_executor(self.make_sim())
        pos_id = self.open_position(ex)
        self.assertIsNotNone(pos_id)
        pos = storage.get_position(pos_id)
        self.assertEqual(pos["status"], "OPEN")
        self.assertEqual(pos["side"], "long")
        self.assertAlmostEqual(pos["amount"], 12.5)
        self.assertAlmostEqual(pos["entry_price"], PRICE)
        self.assertAlmostEqual(pos["sl_price"], PRICE * 0.95)
        self.assertAlmostEqual(pos["tp_price"], PRICE * 1.10)
        self.assertEqual(pos["sl_verified"], 1)
        self.assertIn("SL verificado", self.alerts_text())

    def test_on_signal_duplicado_no_duplica_nada(self):
        sim = self.make_sim()
        ex = self.make_executor(sim)
        first = self.open_position(ex, signal_id=7)
        second = ex.on_signal(make_signal(), 7)  # misma señal (mismo id)
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        entry_orders = storage._query("SELECT status FROM orders WHERE signal_id=7 AND role='entry'")
        self.assertEqual(len(entry_orders), 1)
        self.assertEqual(len(storage.open_positions()), 1)

    def test_una_posicion_por_simbolo(self):
        ex = self.make_executor(self.make_sim())
        self.open_position(ex, signal_id=1)
        second = ex.on_signal(make_signal(), 2)  # otra señal, mismo símbolo
        self.assertIsNone(second)
        self.assertEqual(len(storage.open_positions()), 1)

    def test_client_order_id_determinista(self):
        ex = self.make_executor(self.make_sim())
        cid = ex._cid(42, "e")
        self.assertTrue(cid.endswith("s42e"))
        self.assertEqual(ex._cid(42, "e", 2), cid + "a2")

    def test_exchange_deduplica_client_order_id(self):
        sim = self.make_sim()
        sim.create_order(SYMBOL, "market", "buy", 1.0, params={"clientOrderId": "dup1"})
        with self.assertRaises(ccxt.DuplicateOrderId):
            sim.create_order(SYMBOL, "market", "buy", 1.0, params={"clientOrderId": "dup1"})

    def test_sin_par_bingx_swap_no_opera(self):
        ex = self.make_executor(self.make_sim())
        signal = make_signal()
        signal["markets"] = [t for t in signal["markets"] if t.symbol != SYMBOL]
        self.assertIsNone(ex.on_signal(signal, 3))
        self.assertEqual(storage.open_positions(), [])

    def test_senal_que_no_es_pump_no_opera(self):
        ex = self.make_executor(self.make_sim())
        signal = make_signal()
        signal["kind"] = "TRAMPA"
        self.assertIsNone(ex.on_signal(signal, 4))
        self.assertEqual(storage.open_positions(), [])

    def test_sin_precio_no_opera(self):
        ex = self.make_executor(sim_exchange.SimBingX())  # sin precio: fetch_ticker falla
        self.assertIsNone(self.open_position(ex))
        self.assertEqual(storage.open_positions(), [])
        self.assertIsNone(storage.get_order(ex._cid(1, "e")))


class TestSlVerification(ExecTestBase):
    def test_sl_no_verificable_cierra_la_posicion(self):
        # El "exchange" acepta la entrada pero NO crea el SL adjunto.
        ex = self.make_executor(self.make_sim(fail_attached_sl=True))
        pos_id = self.open_position(ex)
        pos = storage.get_position(pos_id)
        self.assertEqual(pos["status"], "CLOSED")
        self.assertEqual(pos["close_reason"], "sl_no_verificado")
        self.assertEqual(pos["sl_verified"], 0)
        self.assertIn("SL no se pudo verificar", self.alerts_text())
        # El libro y el exchange quedan alineados: sin posición en ninguno.
        self.assertEqual(ex.client.fetch_positions(), [])


class TestRejectedAndTransientOrders(ExecTestBase):
    def test_orden_rechazada_no_abre_posicion(self):
        sim = self.make_sim()
        sim.inject_errors.append(("create_order", ccxt.InsufficientFunds("sin fondos")))
        ex = self.make_executor(sim)
        self.assertIsNone(self.open_position(ex))
        self.assertEqual(storage.open_positions(), [])
        self.assertEqual(storage.get_order(ex._cid(1, "e"))["status"], "REJECTED")
        self.assertIn("rechazada", self.alerts_text())

    def test_fallo_transitorio_se_reintenta_y_opera(self):
        sim = self.make_sim()
        sim.inject_errors.append(("create_order", ccxt.NetworkError("red 1")))
        sim.inject_errors.append(("create_order", ccxt.NetworkError("red 2")))
        ex = self.make_executor(sim)
        pos_id = self.open_position(ex)
        self.assertIsNotNone(pos_id)
        self.assertEqual(storage.get_position(pos_id)["status"], "OPEN")

    def test_timeout_sin_llenado_no_abre_posicion(self):
        client = _StuckOrderClient()  # la orden existe pero nunca se llena
        ex = self.make_executor(client, poll_timeout=0.15, poll_interval=0.02)
        self.assertIsNone(self.open_position(ex))
        self.assertEqual(storage.open_positions(), [])
        self.assertEqual(storage.get_order(ex._cid(1, "e"))["status"], "CANCELED")
        self.assertEqual(storage.get_order(ex._cid(1, "e", 2))["status"], "CANCELED")
        # Exactamente dos intentos de envío, con clientOrderId distinto cada uno.
        self.assertEqual([c for c in client.calls if c[0] == "create"],
                         [("create", ex._cid(1, "e")), ("create", ex._cid(1, "e", 2))])


class TestPartialFill(ExecTestBase):
    def test_llenado_parcial_abre_posicion_con_lo_llenado(self):
        # 50% de llenado inmediato y el resto NO se completa durante el polling.
        sim = self.make_sim(partial_fill_fraction=0.5, stall_partial=True)
        ex = self.make_executor(sim, poll_timeout=0.15, poll_interval=0.02)
        pos_id = self.open_position(ex)
        self.assertIsNotNone(pos_id)
        pos = storage.get_position(pos_id)
        self.assertEqual(pos["status"], "OPEN")
        self.assertAlmostEqual(pos["amount"], 6.25)  # la mitad de 12.5
        order = storage.get_order(ex._cid(1, "e"))
        self.assertEqual(order["status"], "CANCELED")  # resto cancelado tras el timeout
        self.assertAlmostEqual(order["filled"], 6.25)
        self.assertIn("parcial", self.alerts_text())
        self.assertEqual(pos["sl_verified"], 1)


class TestReconcile(ExecTestBase):
    def test_posicion_cerrada_en_exchange_se_cierra_en_el_libro(self):
        sim = self.make_sim()
        ex = self.make_executor(sim)
        pos_id = self.open_position(ex)
        sim.set_price(SYMBOL, PRICE * 0.94)  # el SL (1.9) salta en el exchange
        self.assertEqual(sim.fetch_positions(), [])
        discrepancies = ex.reconcile()
        self.assertGreaterEqual(discrepancies, 1)
        pos = storage.get_position(pos_id)
        self.assertEqual(pos["status"], "CLOSED")
        self.assertEqual(pos["close_reason"], "sl")
        self.assertAlmostEqual(pos["exit_price"], PRICE * 0.95)
        self.assertLess(pos["realized_pnl"], 0)
        self.assertIn("cerrada en el exchange", self.alerts_text())

    def test_posicion_no_registrada_se_adopta_y_se_cierra_sin_sl(self):
        # Alguien/alguna cosa abre una posición en el exchange sin SL gestionable.
        sim = self.make_sim()
        sim._positions[SYMBOL] = {"qty": 5.0, "entry": PRICE}
        ex = self.make_executor(sim)
        discrepancies = ex.reconcile()
        self.assertGreaterEqual(discrepancies, 1)
        positions = storage.open_positions()
        self.assertEqual(positions, [])  # adoptada y luego cerrada por no tener SL
        closed = storage._query("SELECT status, close_reason FROM positions")
        self.assertEqual(closed[0]["status"], "CLOSED")
        self.assertEqual(closed[0]["close_reason"], "sin_sl_en_exchange")
        self.assertIn("sin SL verificable", self.alerts_text())
        self.assertEqual(sim.fetch_positions(), [])  # cerrada también en el exchange

    def test_posicion_ajena_con_sl_verificado_se_adopta_abierta(self):
        sim = self.make_sim()
        sim.create_order(SYMBOL, "market", "buy", 5.0,
                         params={"clientOrderId": "ajena", "stopLossPrice": PRICE * 0.95})
        storage._run("DELETE FROM positions")  # el libro "olvidó" la posición
        ex = self.make_executor(sim)
        ex.reconcile()
        positions = storage.open_positions()
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0]["sl_verified"], 1)
        self.assertEqual(positions[0]["status"], "OPEN")

    def test_reconcile_no_toca_lo_que_coincide(self):
        sim = self.make_sim()
        ex = self.make_executor(sim)
        pos_id = self.open_position(ex)
        before = storage.get_position(pos_id)
        discrepancies = ex.reconcile()
        self.assertEqual(discrepancies, 0)
        after = storage.get_position(pos_id)
        self.assertEqual(before["status"], after["status"])
        self.assertAlmostEqual(before["amount"], after["amount"])


class TestShutdownAndClientModes(ExecTestBase):
    def test_shutdown_deja_de_aceptar_trabajo(self):
        ex = self.make_executor(self.make_sim())
        self.assertFalse(ex.shutting_down)
        ex.shutdown()
        self.assertTrue(ex.shutting_down)
        self.assertIsNone(ex.on_signal(make_signal(), 99))

    def test_dry_run_por_defecto_y_sin_fallback_silencioso(self):
        # DRY_RUN=true por defecto en config (regla 4 del encargo).
        import config as config_module
        self.assertTrue(config_module.DRY_RUN,
                        "DRY_RUN debe ser True por defecto; revisa tu .env")
        # build_client en dry_run devuelve el simulado, nunca un cliente real.
        client = execution.build_client(dry_run=True)
        self.assertIsInstance(client, sim_exchange.SimBingX)
        # Con dry_run=False y sin claves: fallo EXPLÍCITO (no hay fallback a simulado).
        with self.assertRaises(SystemExit):
            execution.build_client(dry_run=False, api_key="", api_secret="")

    def test_arranque_reporta_reconciliacion(self):
        ex = self.make_executor(self.make_sim())
        message = ex.startup()
        self.assertIn("reconciliación inicial", message)
        self.assertIn("sin discrepancias", message)


class TestMainWiring(unittest.TestCase):
    """Cableado de main.py: build_executor decide el modo según config."""

    def test_build_executor_sin_trading_devuelve_none(self):
        import main as main_module
        with mock.patch.object(main_module, "ENABLE_TRADING", False):
            self.assertIsNone(main_module.build_executor({}))

    def test_build_executor_dry_run_usa_el_simulado(self):
        import main as main_module
        with mock.patch.object(main_module, "ENABLE_TRADING", True), \
             mock.patch.object(main_module, "DRY_RUN", True), \
             mock.patch.object(main_module, "BINGX_API_KEY", ""), \
             mock.patch.object(main_module, "BINGX_API_SECRET", ""):
            executor = main_module.build_executor({})
            self.assertIsInstance(executor, execution.Executor)
            self.assertTrue(executor.dry_run)
            self.assertEqual(executor.label, "DRY_RUN")
            self.assertIsInstance(executor.client, sim_exchange.SimBingX)

    def test_install_signal_handlers_activa_shutdown(self):
        import signal as signal_module

        import main as main_module
        main_module.SHUTDOWN.clear()
        main_module.install_signal_handlers()
        # Llama al handler registrado (portable: raise_signal de SIGTERM varía en Windows).
        handler = signal_module.getsignal(signal_module.SIGTERM)
        self.assertTrue(callable(handler))
        handler(signal_module.SIGTERM, None)
        self.assertTrue(main_module.SHUTDOWN.is_set())
        main_module.SHUTDOWN.clear()


if __name__ == "__main__":
    unittest.main()
