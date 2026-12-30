"""Tests offline del port LSR (Pine 'Liquidity Sweep Reversal PRO V6').

Verifican: fidelidad de patrones (engulfing/rechazo), retardo de pivotes
(SIN lookahead, como ta.pivothigh), sweeps y eliminación de niveles, cooldown
estricto, filtros EMA/RSI, y el soporte SHORT del motor de backtest.
"""
import unittest

import backtest as bt
import lsr_strategy as lsr


def candles(specs, t0=0, step=300_000):
    """specs: [(o, h, l, c), ...] -> [[ts, o, h, l, c, v], ...]"""
    return [[t0 + i * step, o, h, lo, c, 1000.0] for i, (o, h, lo, c) in enumerate(specs)]


def flat(n, price=100.0):
    return [(price, price, price, price)] * n


class TestPatterns(unittest.TestCase):
    def test_engulfing(self):
        self.assertTrue(lsr.is_bull_engulf(99, 102, 101, 100))
        self.assertFalse(lsr.is_bull_engulf(100, 101, 99, 100.5))
        self.assertTrue(lsr.is_bear_engulf(101, 98, 99, 100))   # previa alcista envuida por la roja
        self.assertFalse(lsr.is_bear_engulf(100, 99, 99.5, 99))

    def test_rejection(self):
        self.assertTrue(lsr.is_bull_reject(100, 100.5, 97, 100.4))
        self.assertFalse(lsr.is_bull_reject(100, 100.5, 99.5, 100.4))
        self.assertTrue(lsr.is_bear_reject(100, 103, 99.6, 99.9))


class TestIndicators(unittest.TestCase):
    def test_ema_seed_is_sma(self):
        closes = list(range(1, 11))
        ema = lsr.ema_series(closes, 5)
        self.assertIsNone(ema[3])
        self.assertAlmostEqual(ema[4], 3.0)  # SMA(1..5)

    def test_rsi_all_gains_is_100(self):
        closes = [float(i) for i in range(1, 30)]
        rsi = lsr.rsi_series(closes, 14)
        self.assertAlmostEqual(rsi[-1], 100.0)

    def test_rsi_first_value_at_index_length(self):
        closes = [float(i) for i in range(1, 30)]
        rsi = lsr.rsi_series(closes, 14)
        self.assertIsNone(rsi[13])
        self.assertIsNotNone(rsi[14])


class TestLSRState(unittest.TestCase):
    def cfg(self, **kw):
        base = dict(swing_len=2, cooldown=0, confirmation="Reclaim Only", max_levels=12)
        base.update(kw)
        return lsr.LsrConfig(**base)

    def build(self, spike_high_bar=5, spike=105.0):
        """Flat 100 con un spike de high en spike_high_bar (pivot high confirmado
        en spike_high_bar+swing_len)."""
        specs = flat(16)
        o, h, lo, c = specs[spike_high_bar]
        specs[spike_high_bar] = (o, spike, lo, c)
        return candles(specs)

    def test_no_lookahead_pivot_lag(self):
        """El nivel BSL del spike en la vela 5 NO existe antes de la vela 7
        (retardo = swing_len). Un sweep en la vela 6 NO puede dar señal."""
        state = lsr.LSRState(self.cfg())
        m5 = self.build()
        m5[6][2] = 106.0   # high por encima del futuro nivel
        m5[6][4] = 104.0   # close bajo el nivel futuro
        out6 = state.on_bar(*m5[6][1:5])
        self.assertIsNone(out6)
        self.assertEqual(state.bsl, [])

    def test_bsl_sweep_sell(self):
        state = lsr.LSRState(self.cfg())
        m5 = self.build()
        result = None
        for i, candle in enumerate(m5):
            if i == 8:  # sweep: high 106 > nivel 105, close 104 < 105
                candle[1] = 104.0
                candle[2] = 106.0
                candle[3] = 103.0
                candle[4] = 104.0
            out = state.on_bar(*candle[1:5])
            if out:
                result = (i, out)
        self.assertEqual(result, (8, "SELL"))
        # el nivel 105 se eliminó al barerse (el 106 es un pivot NUEVO de la vela
        # 8 que se confirma en la 10: correcto, igual que en el Pine)
        self.assertNotIn(105.0, state.bsl)

    def test_ssl_sweep_buy(self):
        state = lsr.LSRState(self.cfg())
        specs = flat(16)
        o, h, lo, c = specs[5]
        specs[5] = (o, h, 95.0, c)  # spike de low (pivot low en vela 5)
        m5 = candles(specs)
        result = None
        for i, candle in enumerate(m5):
            if i == 8:  # sweep: low 94 < nivel 95, close 96 > 95
                candle[1] = 95.0
                candle[2] = 97.0
                candle[3] = 94.0
                candle[4] = 96.0
            out = state.on_bar(*candle[1:5])
            if out:
                result = (i, out)
        self.assertEqual(result, (8, "BUY"))

    def test_sweep_requires_confirmation(self):
        """Con 'Engulfing Only', un sweep sin engulfing NO señaliza."""
        state = lsr.LSRState(self.cfg(confirmation="Engulfing Only"))
        m5 = self.build()
        for i, candle in enumerate(m5):
            if i == 8:
                candle[2] = 106.0
                candle[4] = 104.0   # sweep pero vela plana, sin engulfing
            state.on_bar(*candle[1:5])
        self.assertEqual(state.last_signal_bar, None)

    def test_cooldown_strict(self):
        """Segundo sweep 5 velas después con cooldown=5 -> bloqueado (i-last > cooldown)."""
        state = lsr.LSRState(self.cfg(cooldown=5))
        specs = flat(20)
        o, h, lo, c = specs[5]
        specs[5] = (o, 105.0, lo, c)     # pivot 5 confirmado en 7
        o, h, lo, c = specs[10]
        specs[10] = (o, 107.0, lo, c)    # pivot 10 confirmado en 12
        m5 = candles(specs)
        signals = []
        for i, candle in enumerate(m5):
            if i == 8:                   # primer sweep
                candle[2], candle[4] = 106.0, 104.0
            if i == 13:                  # 13 - 8 = 5, NO > 5 -> bloqueado
                candle[2], candle[4] = 108.0, 106.0
            out = state.on_bar(*candle[1:5])
            if out:
                signals.append((i, out))
        self.assertEqual(signals, [(8, "SELL")])

    def test_rsi_filter_blocks_sell(self):
        state = lsr.LSRState(self.cfg(use_rsi=True, sell_rsi=50))
        m5 = self.build()
        out = None
        for candle in m5:
            if len(state._hist) == 8:    # la vela del sweep
                candle[2], candle[4] = 106.0, 104.0
            out = state.on_bar(*candle[1:5], rsi=90.0)  # RSI alto bloquea el SELL
        self.assertIsNone(out)

    def test_first_bar_with_full_confirmation_no_crash(self):
        """Regresión: la primera vela (sin anterior) con confirmación completa
        no debe reventar (bug de precedencia tuple/condicional)."""
        state = lsr.LSRState(lsr.LsrConfig())   # confirmation por defecto
        out = state.on_bar(100.0, 100.5, 99.5, 100.0)
        self.assertIsNone(out)


class TestEngineShort(unittest.TestCase):
    """El motor soporta shorts: entrada al open+slippage, SL arriba, TP abajo,
    PnL = qty*(entry-exit) - fees - funding."""

    def _data(self, m5):
        ts_index = {c[0]: i for i, c in enumerate(m5)}
        return {"X/USDT:USDT": {"symbol": "X/USDT:USDT", "m5": m5, "ts_index": ts_index,
                                "flags": [False] * len(m5), "chg24": [0.0] * len(m5),
                                "vol24": [0.0] * len(m5), "h1": [], "h1_ts": []}}

    def test_short_entry_and_sl_loss(self):
        """Señal SELL en vela 1 -> entrada en el open de la vela 2; una vela
        posterior con high muy por encima del SL cierra en pérdida (~-1R)."""
        m5 = candles(flat(12))
        m5[2][1] = 104.0    # open de entrada ~104*(1-slip)
        m5[3][2] = 200.0    # high >= SL (104*1.05) -> gap por encima del SL
        data = self._data(m5)
        engine = bt.Backtester(data, bt.BacktestConfig(), {}, strategy="lsr",
                               lsr_signals={"X/USDT:USDT": {m5[1][0]: "SELL"}})
        trades, _ = engine.run(m5[0][0], m5[-1][0], "test")
        self.assertEqual(len(trades), 1)
        trade = trades[0]
        self.assertEqual(trade["side"], "short")
        self.assertLess(trade["pnl"], 0)                    # short con precio disparado
        self.assertLess(trade["entry"], trade["exit"])      # exited por encima
        self.assertIn(trade["reason"], ("sl", "sl_gap"))
        self.assertAlmostEqual(trade["r"], -1.0, delta=0.2)  # ~-1R menos costes

    def test_short_tp_profit(self):
        """Con el precio cayendo por debajo del TP, el short gana (~+2R con TP=2*SL)."""
        m5 = candles(flat(12))
        m5[2][1] = 104.0
        m5[3][3] = 10.0     # low muy por debajo del TP (104*0.95) -> gap bajista
        data = self._data(m5)
        engine = bt.Backtester(data, bt.BacktestConfig(), {}, strategy="lsr",
                               lsr_signals={"X/USDT:USDT": {m5[1][0]: "SELL"}})
        trades, _ = engine.run(m5[0][0], m5[-1][0], "test")
        self.assertEqual(len(trades), 1)
        self.assertGreater(trades[0]["pnl"], 0)
        self.assertIn(trades[0]["reason"], ("tp", "tp_gap"))

    def test_pump_mode_unchanged(self):
        """El modo por defecto sigue siendo pump (solo LONG)."""
        engine = bt.Backtester({}, bt.BacktestConfig())
        self.assertEqual(engine.strategy, "pump")


if __name__ == "__main__":
    unittest.main()
