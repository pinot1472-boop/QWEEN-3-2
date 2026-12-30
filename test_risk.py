"""Pruebas de la gestión de riesgo (FASE 2). Sin red: exchange simulado + DB temporal.

Ejecutar: python -m unittest test_risk -v
Cubren: sizing por riesgo fijo, caps de exposición/posiciones, kill switches
(pérdida diaria, drawdown), pausa/reanudación, filtros (libro, spread, funding),
seguridad SL-vs-liquidación, tope de apalancamiento y la integración executor+riesgo.
"""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "test_risk.db")

import ccxt  # noqa: E402

import execution  # noqa: E402
import risk as risk_module  # noqa: E402
import sim_exchange  # noqa: E402
import storage  # noqa: E402
from exchange import Ticker  # noqa: E402

SYMBOL = "ABC/USDT:USDT"
PRICE = 2.0
EQUITY = 10000.0  # el simulado devuelve fetch_balance total=10000


def make_signal(base="ABC", **extra):
    mex = Ticker("mexc", "spot", f"{base}/USDT", base, base, PRICE, 40.0, 5e6)
    bx = Ticker("bingx", "swap", f"{base}/USDT:USDT", base, base, PRICE, 40.0, 5e6)
    signal = {"base": base, "kind": "PUMP", "markets": [mex, bx], "main": mex, "price": PRICE,
              "score": 80, "risks": [], "warnings": [], "funding": None,
              "bid_usd": 100_000.0, "ask_usd": 100_000.0, "spread_pct": 0.1}
    signal.update(extra)
    return signal


class RiskTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        patcher = mock.patch.object(storage, "DB_PATH", os.path.join(self.tmp, "bot.db"))
        patcher.start()
        self.addCleanup(patcher.stop)
        storage.init_db()
        self.alerts = []
        self.sim = sim_exchange.SimBingX()
        self.sim.set_price(SYMBOL, PRICE)

    def make_risk(self, **kwargs):
        kwargs.setdefault("requested_leverage", 3.0)
        kwargs.setdefault("notifier", lambda text: (self.alerts.append(text), True)[1])
        return risk_module.RiskManager(self.sim, **kwargs)

    def seed_open_position(self, symbol=SYMBOL, amount=10.0, entry=PRICE, side="long"):
        return storage.insert_position(None, symbol, side, amount, entry)

    def seed_closed_position(self, pnl, symbol=SYMBOL):
        pos_id = self.seed_open_position(symbol=symbol)
        storage.update_position(pos_id, status="CLOSED", closed_ts=time.time(),
                                 exit_price=PRICE, realized_pnl=pnl, close_reason="test")
        return pos_id


class TestSizing(RiskTestBase):
    def test_riesgo_fijo_segun_distancia_al_sl(self):
        manager = self.make_risk(risk_per_trade_pct=0.5)
        # Equity 10000, riesgo 0.5% = 50 USDT; SL a 5% (2.0 -> 1.9): qty = 50/0.1 = 500.
        ok, reason, qty = manager.check_trade(SYMBOL, "long", PRICE, PRICE * 0.95)
        self.assertTrue(ok, reason)
        self.assertAlmostEqual(qty, 500.0)
        self.assertIn("riesgo 50.00", reason)

    def test_sl_mas_cercano_da_tamano_mayor(self):
        manager = self.make_risk(risk_per_trade_pct=0.5)
        _, _, qty_wide = manager.check_trade(SYMBOL, "long", PRICE, PRICE * 0.90)   # SL 10%
        _, _, qty_tight = manager.check_trade(SYMBOL, "long", PRICE, PRICE * 0.98)   # SL 2%
        self.assertLess(qty_wide, qty_tight)  # a menor distancia al SL, mayor tamaño

    def test_cap_de_exposicion_total(self):
        manager = self.make_risk(max_total_exposure_pct=5.0)  # headroom 500 USDT
        ok, reason, qty = manager.check_trade(SYMBOL, "long", PRICE, PRICE * 0.95)
        self.assertTrue(ok, reason)
        self.assertAlmostEqual(qty * PRICE, 500.0)  # capado por headroom, no por riesgo

    def test_exposicion_agotada_bloquea(self):
        manager = self.make_risk(max_total_exposure_pct=1.0)  # 100 USDT
        self.seed_open_position(amount=60.0)  # 120 USDT ya abiertos > 100
        ok, reason, _ = manager.check_trade(SYMBOL, "long", PRICE, PRICE * 0.95)
        self.assertFalse(ok)
        self.assertIn("exposición máxima", reason)

    def test_max_posiciones(self):
        manager = self.make_risk(max_open_positions=2)
        self.seed_open_position(symbol="X/USDT:USDT")
        self.seed_open_position(symbol="Y/USDT:USDT")
        ok, reason, _ = manager.check_trade(SYMBOL, "long", PRICE, PRICE * 0.95)
        self.assertFalse(ok)
        self.assertIn("máximo de posiciones", reason)

    def test_sin_equity_fiable_no_opera(self):
        self.sim.inject_errors.append(("fetch_balance", ccxt.AuthenticationError("auth")))
        manager = self.make_risk()
        ok, reason, _ = manager.check_trade(SYMBOL, "long", PRICE, PRICE * 0.95)
        self.assertFalse(ok)
        self.assertIn("equity", reason)


class TestFilters(RiskTestBase):
    def test_spread_ancho_bloquea(self):
        manager = self.make_risk(max_spread_pct=0.8)
        ok, reason, _ = manager.check_trade(SYMBOL, "long", PRICE, PRICE * 0.95, spread_pct=2.0)
        self.assertFalse(ok)
        self.assertIn("spread", reason)

    def test_libro_fino_bloquea(self):
        manager = self.make_risk(min_depth_usd=20_000)
        ok, reason, _ = manager.check_trade(SYMBOL, "long", PRICE, PRICE * 0.95, depth_usd=5_000)
        self.assertFalse(ok)
        self.assertIn("libro fino", reason)

    def test_funding_adverso_bloquea_longs(self):
        manager = self.make_risk(max_funding_pct=0.1)
        ok, reason, _ = manager.check_trade(SYMBOL, "long", PRICE, PRICE * 0.95, funding=0.002)
        self.assertFalse(ok)
        self.assertIn("funding", reason)
        # Funding neutro no bloquea.
        ok, _, _ = manager.check_trade(SYMBOL, "long", PRICE, PRICE * 0.95, funding=0.0001)
        self.assertTrue(ok)

    def test_sl_demasiado_cerca_de_liquidacion_bloquea(self):
        manager = self.make_risk(requested_leverage=2.0)  # liq aprox a 50%; máx SL = 0.8*50 = 40%
        ok, reason, _ = manager.check_trade(SYMBOL, "long", PRICE, PRICE * 0.5)  # SL al 50%
        self.assertFalse(ok)
        self.assertIn("liquidación", reason)
        ok, _, _ = manager.check_trade(SYMBOL, "long", PRICE, PRICE * 0.95)  # SL al 5%: OK
        self.assertTrue(ok)

    def test_apalancamiento_capado(self):
        manager = self.make_risk(requested_leverage=10.0, max_leverage=3.0)
        self.assertEqual(manager.effective_leverage(), 3.0)


class TestKillSwitches(RiskTestBase):
    def test_perdida_diaria_detona_el_halt(self):
        manager = self.make_risk(max_daily_loss_pct=1.0)  # límite: 100 USDT
        self.assertFalse(manager.is_halted())
        self.seed_closed_position(pnl=-150.0)
        manager.monitor(equity=EQUITY)
        self.assertTrue(manager.is_halted())
        self.assertIn("Pérdida diaria", storage.get_risk_state(risk_module.HALT_REASON_KEY, ""))
        self.assertTrue(any("KILL SWITCH" in a for a in self.alerts))

    def test_drawdown_desde_el_pico_detona_el_halt(self):
        manager = self.make_risk(max_drawdown_pct=15.0, max_daily_loss_pct=0)
        storage.set_risk_state(risk_module.PEAK_EQUITY_KEY, 12_000.0)  # pico previo
        manager.monitor(equity=10_000.0)  # dd 16.7% >= 15%
        self.assertTrue(manager.is_halted())
        self.assertIn("Drawdown", storage.get_risk_state(risk_module.HALT_REASON_KEY, ""))

    def test_kill_switches_desactivados_con_cero(self):
        manager = self.make_risk(max_daily_loss_pct=0, max_drawdown_pct=0)
        self.seed_closed_position(pnl=-5_000.0)
        storage.set_risk_state(risk_module.PEAK_EQUITY_KEY, 50_000.0)
        manager.monitor(equity=EQUITY)
        self.assertFalse(manager.is_halted())

    def test_monitor_actualiza_el_pico(self):
        manager = self.make_risk()
        manager.monitor(equity=11_000.0)
        self.assertAlmostEqual(float(storage.get_risk_state(risk_module.PEAK_EQUITY_KEY)), 11_000.0)
        manager.monitor(equity=10_500.0)  # baja: el pico se mantiene
        self.assertAlmostEqual(float(storage.get_risk_state(risk_module.PEAK_EQUITY_KEY)), 11_000.0)

    def test_halt_bloquea_aperturas_y_resume_levanta(self):
        manager = self.make_risk()
        manager.halt("prueba")
        ok, reason, _ = manager.check_trade(SYMBOL, "long", PRICE, PRICE * 0.95)
        self.assertFalse(ok)
        self.assertIn("kill switch", reason)
        manager.resume()
        self.assertFalse(manager.is_halted())
        ok, _, _ = manager.check_trade(SYMBOL, "long", PRICE, PRICE * 0.95)
        self.assertTrue(ok)

    def test_pausa_bloquea_aperturas_y_resume_reanuda(self):
        manager = self.make_risk()
        manager.pause("prueba")
        self.assertTrue(manager.is_paused())
        ok, reason, _ = manager.check_trade(SYMBOL, "long", PRICE, PRICE * 0.95)
        self.assertFalse(ok)
        self.assertIn("pausa", reason)
        manager.resume()
        self.assertFalse(manager.is_paused())
        ok, _, _ = manager.check_trade(SYMBOL, "long", PRICE, PRICE * 0.95)
        self.assertTrue(ok)

    def test_estado_sobrevive_a_un_reinicio(self):
        manager = self.make_risk()
        manager.halt("antes del reinicio")
        # "Reinicio": nueva instancia sobre la misma DB y el mismo exchange simulado.
        manager2 = self.make_risk()
        self.assertTrue(manager2.is_halted())
        ok, reason, _ = manager2.check_trade(SYMBOL, "long", PRICE, PRICE * 0.95)
        self.assertFalse(ok)
        self.assertIn("antes del reinicio", reason)


class TestExecutorIntegration(RiskTestBase):
    """El Executor con RiskManager opera con el sizing de riesgo, no con nocional fijo."""

    def make_executor(self, manager):
        return execution.Executor(self.sim, dry_run=True, label="TEST",
                                  notifier=lambda text: (self.alerts.append(text), True)[1],
                                  sleep=lambda s: None, poll_timeout=0.3, poll_interval=0.02,
                                  rate_limiter=execution.RateLimiter(0), risk=manager)

    def test_on_signal_usa_sizing_de_riesgo(self):
        manager = self.make_risk(risk_per_trade_pct=0.5)  # 50 USDT de riesgo -> 500 unidades
        executor = self.make_executor(manager)
        pos_id = executor.on_signal(make_signal(), 1)
        self.assertIsNotNone(pos_id)
        pos = storage.get_position(pos_id)
        self.assertAlmostEqual(pos["amount"], 500.0)  # nocional 1000 USDT, NO 25 USDT
        self.assertEqual(pos["status"], "OPEN")
        self.assertEqual(pos["sl_verified"], 1)

    def test_filtro_de_spread_bloquea_la_orden(self):
        manager = self.make_risk(max_spread_pct=0.05)  # señal con spread 0.1% -> rechaza
        executor = self.make_executor(manager)
        self.assertIsNone(executor.on_signal(make_signal(spread_pct=0.1), 2))
        self.assertEqual(storage.open_positions(), [])

    def test_kill_switch_bloquea_la_orden(self):
        manager = self.make_risk()
        manager.halt("prueba de integración")
        executor = self.make_executor(manager)
        self.assertIsNone(executor.on_signal(make_signal(), 3))
        self.assertEqual(storage.open_positions(), [])

    def test_apalancamiento_capado_en_set_leverage(self):
        manager = self.make_risk(requested_leverage=10.0, max_leverage=3.0)
        executor = self.make_executor(manager)
        self.assertEqual(executor.effective_leverage(), 3)
        executor.on_signal(make_signal(), 4)
        self.assertEqual(self.sim.leverage_set.get(SYMBOL), 3)


if __name__ == "__main__":
    unittest.main()
