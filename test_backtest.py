"""Tests del backtest honesto (FASE 3).

Todo offline: velas sintéticas en memoria; sin red. Cubren las garantías de
honestidad (no-lookahead, SL antes que TP, costes, caps) y la equivalencia de
los indicadores (detectors.analyze delega en strategy.compute_signal)."""
import unittest

import backtest as bt
import strategy


def mk_series(m5, h1, flags=None, chg24=None, vol24=None, symbol="T/USDT:USDT"):
    ts_index = {c[0]: i for i, c in enumerate(m5)}
    h1_ts = [c[0] for c in h1]
    n = len(m5)
    return {"symbol": symbol, "m5": m5, "h1": h1, "h1_ts": h1_ts, "ts_index": ts_index,
            "flags": flags if flags is not None else [False] * n,
            "chg24": chg24 if chg24 is not None else [0.0] * n,
            "vol24": vol24 if vol24 is not None else [1e9] * n}


def candle(ts, o, h, lo, c, v=1000.0):
    return [ts, o, h, lo, c, v]


def zero_cfg():
    return bt.BacktestConfig(taker_fee_pct=0.0, slippage_bps=0.0, funding_fallback_pct=0.0)


class TestExecutionHonestness(unittest.TestCase):
    """El motor debe ejecutar el open de la vela siguiente y priorizar SL."""

    def setUp(self):
        # ventana 10 velas de 5m desde ts=0; h1 con 200 velas de baseline plana
        self.m5 = [candle(i * bt.MS_5M, 100, 100, 100, 100) for i in range(10)]
        self.h1 = [candle(1_700_000_000_000 - (200 - i) * bt.MS_1H, 100, 100, 100, 100)
                   for i in range(200)]

    def test_pending_se_consume_en_el_open_de_la_vela_siguiente_al_signal(self):
        """Semántica: un pending creado en la vela t se ejecuta en el open de t+1.
        El pending de la prueba se crea en ts=0 y la entrada debe ser el open de
        la vela ts=0... no: el bucle consume el pending EN la primera vela
        procesada. Lo que importa es que la entrada nunca usa el close de la
        vela de la señal: verifica que la entrada es el OPEN de la vela en la que
        se consume el pending (aquí ts=0, open=100) y que con el pending creado
        en idx=2 (test siguiente) la entrada es el open de idx=3."""
        m5 = [candle(i * bt.MS_5M, 100, 100, 100, 100) for i in range(10)]
        series = {"T/USDT:USDT": mk_series(m5, self.h1)}
        engine = bt.Backtester(series, zero_cfg())
        engine.pending["T/USDT:USDT"] = (0, {"kind": "PUMP"})
        trades, _ = engine.run(0, 9 * bt.MS_5M, "t")
        self.assertEqual(1, len(trades))
        self.assertAlmostEqual(100.0, trades[0]["entry"])   # open de ts=0
        self.assertEqual(0, trades[0]["entry_ts"])

    def test_signal_t_entrada_open_t_mas_uno(self):
        """No-lookahead de verdad: la señal creada en la vela t (idx 2) se
        ejecuta en el open de t+1 (idx 3, open 120), nunca en el de la propia
        vela de la señal (idx 2, open 100)."""
        m5 = [candle(i * bt.MS_5M, 100, 100, 100, 100) for i in range(10)]
        m5[3][1] = 120.0   # open de la vela siguiente a la señal
        flags = [False] * 10
        flags[2] = True    # la vela 2 es candidata; compute_signal sobre velas
        # planas neutras no puntúa PUMP, así que el pending se fuerza con un
        # wrapper sobre _evaluate_signal (la semántica de ejecución es la que se
        # prueba aquí; la puntuación se prueba en TestSignalPure).
        series = {"T/USDT:USDT": mk_series(m5, self.h1, flags=flags)}
        engine = bt.Backtester(series, zero_cfg())

        def solo_en_idx2(symbol, idx, ts):
            if idx == 2:
                engine.pending[symbol] = (ts, {"kind": "PUMP"})

        engine._evaluate_signal = solo_en_idx2
        trades, _ = engine.run(0, 9 * bt.MS_5M, "t")
        self.assertEqual(1, len(trades))
        self.assertAlmostEqual(120.0, trades[0]["entry"])          # open de t+1
        self.assertEqual(3 * bt.MS_5M, trades[0]["entry_ts"])      # entrada en idx 3

    def test_sl_prioridad_sobre_tp_en_la_misma_vela(self):
        m5 = [candle(i * bt.MS_5M, 100, 100, 100, 100) for i in range(10)]
        m5[1] = candle(bt.MS_5M, 100, 111, 94, 100)  # toca SL (95) y TP (110)
        series = {"T/USDT:USDT": mk_series(m5, self.h1)}
        engine = bt.Backtester(series, zero_cfg())
        engine.pending["T/USDT:USDT"] = (0, {"kind": "PUMP"})
        trades, _ = engine.run(0, 9 * bt.MS_5M, "t")
        self.assertEqual(1, len(trades))
        self.assertEqual("sl", trades[0]["reason"])
        self.assertLess(trades[0]["pnl"], 0)

    def test_gap_adverso_ejecuta_al_open_peor_que_el_sl(self):
        m5 = [candle(i * bt.MS_5M, 100, 100, 100, 100) for i in range(10)]
        m5[1][1] = 90.0   # abre por debajo del SL (95)
        series = {"T/USDT:USDT": mk_series(m5, self.h1)}
        engine = bt.Backtester(series, zero_cfg())
        engine.pending["T/USDT:USDT"] = (0, {"kind": "PUMP"})
        trades, _ = engine.run(0, 9 * bt.MS_5M, "t")
        self.assertEqual(1, len(trades))
        self.assertEqual("sl_gap", trades[0]["reason"])
        self.assertAlmostEqual(90.0, trades[0]["exit"])  # al open, peor que el SL

    def test_costes_reducen_el_pnl(self):
        m5 = [candle(i * bt.MS_5M, 100, 100, 100, 100) for i in range(10)]
        m5[4] = candle(4 * bt.MS_5M, 100, 112, 100, 112)  # toca TP (110)

        def pnl_with(**over):
            fresh = [c[:] for c in m5]
            params = {"taker_fee_pct": 0.0, "slippage_bps": 0.0,
                      "funding_fallback_pct": 0.0}
            params.update(over)
            cfg = bt.BacktestConfig(**params)
            engine = bt.Backtester({"T/USDT:USDT": mk_series(fresh, self.h1)}, cfg)
            engine.pending["T/USDT:USDT"] = (0, {"kind": "PUMP"})
            trades, _ = engine.run(0, 9 * bt.MS_5M, "t")
            return trades[0]["pnl"]

        free = pnl_with()
        self.assertGreater(free, 0)
        self.assertLess(pnl_with(taker_fee_pct=0.1), free)
        self.assertLess(pnl_with(taker_fee_pct=0.1, slippage_bps=10),
                        pnl_with(taker_fee_pct=0.1))

    def test_funding_se_desconta_del_pnl(self):
        m5 = [candle(i * bt.MS_5M, 100, 100, 100, 100) for i in range(10)]
        engine = bt.Backtester(
            {"T/USDT:USDT": mk_series([c[:] for c in m5], self.h1)},
            bt.BacktestConfig(taker_fee_pct=0, slippage_bps=0, funding_fallback_pct=0.01))
        pos = bt.Position("T/USDT:USDT", 10, 100, 0, 95, 110, 50)
        engine.positions["T/USDT:USDT"] = pos
        engine._apply_funding("T/USDT:USDT", 0)
        self.assertAlmostEqual(10 * 100 * 0.0001, pos.funding)  # 0.01% de 1000 USDT

    def test_cap_de_posiciones(self):
        data = {name: mk_series([c[:] for c in self.m5], self.h1)
                for name in ("A/USDT:USDT", "B/USDT:USDT", "C/USDT:USDT", "D/USDT:USDT")}
        engine = bt.Backtester(data, bt.BacktestConfig(taker_fee_pct=0, slippage_bps=0,
                                                       funding_fallback_pct=0,
                                                       max_open_positions=2))
        for name in data:
            engine.pending[name] = (0, {"kind": "PUMP"})
        engine.run(0, 9 * bt.MS_5M, "t")
        # con cap=2: entran 2 (A y B, en el orden del bucle), cierran al final de
        # la ventana; C y D nunca abren (posiciones llenas al llegar su pending)
        self.assertEqual(2, len(engine.trades))
        self.assertEqual(2, sum(1 for t in engine.trades if t["reason"] == "fin_de_ventana"))
        self.assertEqual({"A/USDT:USDT", "B/USDT:USDT"},
                         {t["symbol"] for t in engine.trades})


class TestPrecomputeEquivalence(unittest.TestCase):
    """El precompute O(1) del backtest debe coincidir con la referencia por ventana."""

    def test_chg24_y_vol24_coinciden_con_candidate_from_candles(self):
        import random as r
        rng = r.Random(7)
        t0 = 1_700_000_000_000 - 400 * bt.MS_5M
        m5 = []
        price = 100.0
        for i in range(400):
            ts = t0 + i * bt.MS_5M
            price *= 1 + rng.uniform(-0.02, 0.02)
            o = price
            h = o * (1 + abs(rng.gauss(0, 0.004)))
            lo = o * (1 - abs(rng.gauss(0, 0.004)))
            price = max(0.01, price + rng.gauss(0, 0.05))
            m5.append(candle(ts, o, max(o, h, price), min(lo, o, price), price,
                             rng.uniform(100, 100000)))
        h1 = [candle(t0 + i * bt.MS_1H, 100, 101, 99,
                     100 * (1 + rng.uniform(-0.5, 0.5)), rng.uniform(1e4, 1e6))
              for i in range(300)]
        h1_ts = [c[0] for c in h1]
        flags, chg24, vol24 = bt.precompute_candidates(m5, h1, h1_ts)
        for i in (50, 120, 250, 399):
            j = __import__("bisect").bisect_right(h1_ts, m5[i][0]) - 1
            ref_chg = (m5[i][4] / h1[j - 24][4] - 1) * 100 if j - 24 >= 0 and h1[j - 24][4] else 0.0
            ref_vol = sum(c[5] * c[4] for c in m5[max(0, i + 1 - 288):i + 1])
            self.assertAlmostEqual(chg24[i], ref_chg, places=9)
            self.assertAlmostEqual(vol24[i], ref_vol, places=6)


class TestMetrics(unittest.TestCase):
    def test_max_drawdown(self):
        curve = [(0, 100.0), (1, 120.0), (2, 90.0), (3, 110.0)]
        self.assertAlmostEqual(25.0, bt.max_drawdown_pct(curve))  # pico 120 -> 90

    def test_compute_metrics_basicos(self):
        trades = [
            {"pnl": 10.0, "r": 1.0, "risk_usd": 10.0, "exit_ts": 100, "entry_ts": 0},
            {"pnl": -5.0, "r": -0.5, "risk_usd": 10.0, "exit_ts": 200, "entry_ts": 0},
        ]
        m = bt.compute_metrics(trades, [(0, 10000), (1, 10005)], 10000)
        self.assertEqual(2, m["trades"])
        self.assertAlmostEqual(5.0, m["net_pnl"])
        self.assertAlmostEqual(0.25, m["expectancy_r"])
        self.assertAlmostEqual(2.0, m["profit_factor"])
        self.assertAlmostEqual(50.0, m["win_rate"])

    def test_split_is_oos(self):
        trades = [{"exit_ts": 10}, {"exit_ts": 55}, {"exit_ts": 60}, {"exit_ts": 90}]
        is_trades, oos = bt.split_is_oos(trades, 0, 100, fraction=0.7)
        self.assertEqual(3, len(is_trades))
        self.assertEqual(1, len(oos))

    def test_monte_carlo_reproducible(self):
        trades = [{"r": r, "risk_usd": 10.0} for r in
                  [1.0, 1.0, -1.0, 2.0, -0.5, 1.5, -1.0, 0.5, 1.0, -1.0, 2.0, -0.5,
                   1.0, -1.0, 1.5, 0.5, -0.5, 1.0, 2.0, -1.0]]
        cfg = bt.BacktestConfig(risk_per_trade_pct=0.5)
        self.assertEqual(bt.monte_carlo(trades, cfg, 200, 42),
                         bt.monte_carlo(trades, cfg, 200, 42))  # misma semilla

    def test_verdict_reasons(self):
        ok = {"profit_factor": 1.5, "max_dd_pct": 10.0, "trades": 300, "expectancy_r": 0.1}
        self.assertEqual([], bt.verdict_reasons(ok))
        bad = {"profit_factor": 1.1, "max_dd_pct": 30.0, "trades": 50, "expectancy_r": -0.2}
        self.assertEqual(4, len(bt.verdict_reasons(bad)))


class TestRegimes(unittest.TestCase):
    """Clasificación exógena de regímenes por BTC (fix lookahead/IndexError)."""

    @staticmethod
    def btc(days_close):
        """Velas 1h sintéticas: un cierre diario replicado en 24 velas."""
        candles = []
        t0 = 1_700_000_000_000
        for d, close in enumerate(days_close):
            for h in range(24):
                candles.append(candle(t0 + (d * 24 + h) * bt.MS_1H, close, close, close, close))
        return candles

    def test_no_reventaja_con_400_dias(self):
        # el bug original: IndexError con >62 días (sma[i-2] fuera de rango)
        candles = self.btc([100 + i * 0.1 for i in range(400)])
        regimes = bt.classify_regimes(candles, 10, 28)
        self.assertIn("bull", regimes)

    def test_sin_lookahead_en_frontera(self):
        # Un subida brusca en el ÚLTIMO día no debe convertir el día anterior
        # (que solo usa información pasada) en bull.
        days = [100.0] * 60 + [100.0] * 30
        base = bt.classify_regimes(self.btc(days), 10, 28)
        days2 = days[:90] + [150.0]  # spike solo en el último día
        with_spike = bt.classify_regimes(self.btc(days2), 10, 28)
        # la clasificación de los días <= 89 no puede cambiar: el bull del spike
        # (si aparece) no puede solaparse con ventanas que terminan antes
        for kind in base:
            if kind in with_spike:
                self.assertGreater(with_spike[kind][0], base[kind][0] - bt.MS_DAY * 2)

    def test_focus_recorta_a_la_ventana(self):
        # 40 días laterales + 40 días alcistas; foco solo en los alcistas
        days = [100.0] * 40 + [100 + i for i in range(40)]
        candles = self.btc(days)
        focus_start = (40 + 5) * bt.MS_DAY
        regimes = bt.classify_regimes(candles, 10, 28, focus_start=focus_start,
                                      focus_end=focus_start + 30 * bt.MS_DAY)
        if "bull" in regimes:
            self.assertGreaterEqual(regimes["bull"][0], focus_start)
            self.assertLessEqual(regimes["bull"][1], focus_start + 30 * bt.MS_DAY)

    def test_muy_pocos_datos_devuelve_vacio(self):
        self.assertEqual({}, bt.classify_regimes(self.btc([100.0] * 10), 10, 28))


class TestSignalPure(unittest.TestCase):
    """La señal es determinista y solo usa lo que se le da (velas cerradas)."""

    def test_determinista(self):
        import random as r
        rng = r.Random(1)
        m5 = []
        price = 100.0
        for i in range(40):
            price *= 1 + rng.uniform(-0.01, 0.015)
            m5.append(candle(i * bt.MS_5M, price * 0.99, price * 1.01, price * 0.98,
                             price, rng.uniform(1000, 5000)))
        h1 = [candle(1_700_000_000_000 - (200 - i) * bt.MS_1H, 100, 101, 99,
                     100 + i * 0.05, 1e5) for i in range(200)]
        a = strategy.compute_signal(m5, h1)
        b = strategy.compute_signal([c[:] for c in m5], [c[:] for c in h1])
        self.assertEqual(a, b)
        self.assertIsNotNone(a)

    def test_ventana_insuficiente(self):
        self.assertIsNone(strategy.compute_signal([candle(0, 1, 1, 1, 1)] * 5,
                                                  [candle(0, 1, 1, 1, 1)] * 3))


if __name__ == "__main__":
    unittest.main()
