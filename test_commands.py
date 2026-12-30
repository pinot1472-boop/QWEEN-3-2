"""Pruebas de los comandos de Telegram (FASE 2). Sin red: handle_command es puro
respecto a la red y el executor usa el exchange simulado.

Ejecutar: python -m unittest test_commands -v
Cubren: ayuda, chat ajeno ignorado, /status, /pnl, /pause, /resume y el flujo
de /close_all con confirmación y expiración.
"""
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "test_commands.db")

import commands  # noqa: E402
import execution  # noqa: E402
import risk as risk_module  # noqa: E402
import sim_exchange  # noqa: E402
import storage  # noqa: E402
from exchange import Ticker  # noqa: E402

SYMBOL = "ABC/USDT:USDT"
PRICE = 2.0
MI_CHAT = "123"


def make_signal(base="ABC"):
    mex = Ticker("mexc", "spot", f"{base}/USDT", base, base, PRICE, 40.0, 5e6)
    bx = Ticker("bingx", "swap", f"{base}/USDT:USDT", base, base, PRICE, 40.0, 5e6)
    return {"base": base, "kind": "PUMP", "markets": [mex, bx], "main": mex, "price": PRICE,
            "score": 80, "risks": [], "warnings": [], "funding": None,
            "bid_usd": 100_000.0, "ask_usd": 100_000.0, "spread_pct": 0.1}


class CommandsTestBase(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(storage, "DB_PATH", os.path.join(tempfile.mkdtemp(), "bot.db"))
        patcher.start()
        self.addCleanup(patcher.stop)
        storage.init_db()
        self.alerts = []
        self.sim = sim_exchange.SimBingX()
        self.sim.set_price(SYMBOL, PRICE)

    def make_executor(self, manager):
        return execution.Executor(self.sim, dry_run=True, label="TEST",
                                  notifier=lambda text: (self.alerts.append(text), True)[1],
                                  sleep=lambda s: None, poll_timeout=0.3, poll_interval=0.02,
                                  rate_limiter=execution.RateLimiter(0), risk=manager)

    def make_ctx(self, with_trading=True):
        if with_trading:
            manager = risk_module.RiskManager(self.sim, requested_leverage=3.0)
            executor = self.make_executor(manager)
            mode_label = "TEST"
        else:
            executor = None
            mode_label = "OFF"  # igual que main.py cuando ENABLE_TRADING=false
        return commands.BotContext(executor=executor, mode_label=mode_label, chat_id=MI_CHAT)


class TestComandosBasicos(CommandsTestBase):
    def test_ayuda_y_textos_que_no_son_comandos(self):
        ctx = self.make_ctx()
        self.assertIn("/status", commands.handle_command("/help", MI_CHAT, ctx))
        self.assertIsNone(commands.handle_command("hola", MI_CHAT, ctx))

    def test_chat_ajeno_se_ignora(self):
        ctx = self.make_ctx()
        self.assertIsNone(commands.handle_command("/status", "999999", ctx))
        self.assertIsNone(commands.handle_command("/pause", "999999", ctx))
        self.assertFalse(ctx.risk.is_paused())  # el comando de otro chat NO ejecutó nada

    def test_comando_con_sufijo_de_bot(self):
        ctx = self.make_ctx()
        self.assertIn("Estado", commands.handle_command("/status@mi_bot", MI_CHAT, ctx) or "")

    def test_comando_desconocido(self):
        ctx = self.make_ctx()
        self.assertIn("desconocido", commands.handle_command("/noexiste", MI_CHAT, ctx))

    def test_status_muestra_modo_y_posiciones(self):
        ctx = self.make_ctx()
        ctx.executor.on_signal(make_signal(), 1)
        status = commands.handle_command("/status", MI_CHAT, ctx)
        self.assertIn("TEST", status)
        self.assertIn(SYMBOL, status)
        self.assertIn("activo", status)

    def test_pnl_realizado_hoy_y_total(self):
        ctx = self.make_ctx()
        pos_id = storage.insert_position(None, SYMBOL, "long", 10.0, PRICE)
        storage.update_position(pos_id, status="CLOSED", closed_ts=time.time(),
                                 exit_price=PRICE - 1.25, realized_pnl=-12.5, close_reason="test")
        pnl = commands.handle_command("/pnl", MI_CHAT, ctx)
        self.assertIn("-12.50", pnl)

    def test_pause_y_resume_bloquean_aperturas(self):
        ctx = self.make_ctx()
        commands.handle_command("/pause", MI_CHAT, ctx)
        self.assertTrue(ctx.risk.is_paused())
        self.assertIsNone(ctx.executor.on_signal(make_signal(), 2))
        commands.handle_command("/resume", MI_CHAT, ctx)
        self.assertFalse(ctx.risk.is_paused())
        self.assertIsNotNone(ctx.executor.on_signal(make_signal(), 3))

    def test_sin_trading_los_comandos_de_estado_responden(self):
        ctx = self.make_ctx(with_trading=False)
        self.assertIn("OFF", commands.handle_command("/status", MI_CHAT, ctx))
        self.assertIn("no está activo", commands.handle_command("/pause", MI_CHAT, ctx) or "")


class TestCloseAll(CommandsTestBase):
    def test_pide_confirmacion_y_cierra_al_confirmar(self):
        ctx = self.make_ctx()
        ctx.executor.on_signal(make_signal(), 1)
        self.assertEqual(len(storage.open_positions()), 1)
        aviso = commands.handle_command("/close_all", MI_CHAT, ctx)
        self.assertIn("Confirma", aviso)
        self.assertEqual(len(storage.open_positions()), 1)  # todavía abierta
        resultado = commands.handle_command("/close_all confirm", MI_CHAT, ctx)
        self.assertIn("cerrada", resultado)
        self.assertEqual(storage.open_positions(), [])
        self.assertEqual(self.sim.fetch_positions(), [])  # también en el exchange simulado

    def test_confirmacion_expirada_no_cierra(self):
        ctx = self.make_ctx()
        ctx.executor.on_signal(make_signal(), 1)
        commands.handle_command("/close_all", MI_CHAT, ctx)
        ctx.pending_close_all_until = time.time() - 1  # expirada
        resultado = commands.handle_command("/close_all confirm", MI_CHAT, ctx)
        self.assertIn("expirada", resultado)
        self.assertEqual(len(storage.open_positions()), 1)

    def test_close_all_sin_posiciones(self):
        ctx = self.make_ctx()
        self.assertIn("No hay posiciones", commands.handle_command("/close_all", MI_CHAT, ctx))

    def test_close_all_sin_trading(self):
        ctx = self.make_ctx(with_trading=False)
        self.assertIn("no está activo", commands.handle_command("/close_all", MI_CHAT, ctx))


class TestPollingThread(CommandsTestBase):
    def test_no_arranca_sin_token_o_chat(self):
        ctx = self.make_ctx()
        evento = threading.Event()
        self.assertIsNone(commands.start_command_thread(ctx, evento, token="", chat_id=""))
        self.assertIsNone(commands.start_command_thread(ctx, evento, token="tok", chat_id=""))


if __name__ == "__main__":
    unittest.main()
