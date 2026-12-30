"""Tests offline de paper_compare (FASE 6): métricas, comparación e informe."""
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing

import paper_compare as pc


def pos(symbol="ABC/USDT:USDT", amount=100.0, entry=1.0, sl=0.95, exit_=None,
        pnl=None, reason="sl", opened=1000.0, closed=5000.0):
    return {"symbol": symbol, "side": "long", "amount": amount, "entry_price": entry,
            "exit_price": exit_, "sl_price": sl, "tp_price": entry * 1.1,
            "realized_pnl": pnl, "close_reason": reason, "opened_ts": opened,
            "closed_ts": closed}


class TestSummarize(unittest.TestCase):
    def test_empty(self):
        m = pc.summarize([])
        self.assertEqual(m["trades"], 0)
        self.assertIsNone(m["expectancy_r"])

    def test_r_multiples_and_pnl(self):
        # SL: 100 uds × (0.95-1.0) = -5 USDT; riesgo = 100×0.05 = 5 -> r=-1
        # TP: exit 1.10 -> +10 USDT -> r=+2
        closed = [pos(exit_=0.95, reason="sl", closed=1000.0),
                  pos(exit_=1.10, reason="tp", closed=2000.0)]
        m = pc.summarize(closed)
        self.assertEqual(m["trades"], 2)
        self.assertAlmostEqual(m["net_pnl"], 5.0)
        self.assertAlmostEqual(m["win_rate"], 50.0)
        self.assertAlmostEqual(m["profit_factor"], 2.0)
        self.assertAlmostEqual(m["expectancy_r"], 0.5)
        self.assertAlmostEqual(m["max_dd_pnl"], 5.0)  # de +? pico tras 1º: -5... ver abajo
        # Orden cronológico: primero el -5 (acum=-5, pico=0, dd=5), luego +10.

    def test_drawdown_of_realized(self):
        closed = [pos(pnl=-5.0, reason="sl", closed=1000.0),
                  pos(pnl=-5.0, reason="sl", closed=2000.0),
                  pos(pnl=+12.0, reason="tp", closed=3000.0)]
        m = pc.summarize(closed)
        self.assertAlmostEqual(m["max_dd_pnl"], 10.0)  # pico 0 -> acum -10
        self.assertAlmostEqual(m["net_pnl"], 2.0)

    def test_pnl_derived_when_missing(self):
        closed = [pos(exit_=1.10, pnl=None, sl=None)]
        m = pc.summarize(closed)
        self.assertAlmostEqual(m["net_pnl"], 10.0)
        self.assertIsNone(m["expectancy_r"])  # sin SL no hay R

    def test_by_reason_and_symbol(self):
        closed = [pos(symbol="A/USDT:USDT", pnl=-1.0, reason="sl", closed=1000.0),
                  pos(symbol="B/USDT:USDT", pnl=+2.0, reason="tp", closed=2000.0)]
        m = pc.summarize(closed)
        self.assertEqual(m["by_reason"]["sl"]["n"], 1)
        self.assertEqual(m["by_symbol"]["B/USDT:USDT"]["pnl"], 2.0)


class TestCompare(unittest.TestCase):
    def test_paper_negative_backtest_positive_is_red_flag(self):
        paper = {"trades_per_day": 1.0, "win_rate": 30.0, "expectancy_r": -0.2}
        ref = {"trades": 67, "days": 45, "win_rate": 37.0, "expectancy_r": 0.09}
        rows = dict((r[0], r[3]) for r in pc.compare(paper, ref))
        self.assertIn("NO pasar a real", rows["expectancy R"])

    def test_ok_within_tolerance(self):
        paper = {"trades_per_day": 1.5, "win_rate": 40.0, "expectancy_r": 0.1}
        ref = {"trades": 67, "days": 45, "win_rate": 37.0, "expectancy_r": 0.09}
        verdicts = [r[3] for r in pc.compare(paper, ref)]
        self.assertTrue(all(v.startswith("ok") for v in verdicts), verdicts)

    def test_frequency_divergence_flagged(self):
        paper = {"trades_per_day": 10.0, "win_rate": 40.0, "expectancy_r": 0.1}
        ref = {"trades": 67, "days": 45, "win_rate": 37.0, "expectancy_r": 0.09}
        rows = dict((r[0], r[3]) for r in pc.compare(paper, ref))
        self.assertIn("diverge", rows["trades/día"])


class TestReportAndLoad(unittest.TestCase):
    def test_report_empty_message(self):
        text = pc.report(pc.summarize([]), [], 28)
        self.assertIn("No hay posiciones cerradas todavía", text)

    def test_load_closed_positions_from_temp_db(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            with closing(sqlite3.connect(path)) as conn:
                conn.execute(
                    "CREATE TABLE positions (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "signal_id INTEGER, symbol TEXT, side TEXT, amount REAL, "
                    "entry_price REAL, sl_price REAL, tp_price REAL, sl_verified INTEGER, "
                    "status TEXT, opened_ts REAL, closed_ts REAL, exit_price REAL, "
                    "realized_pnl REAL, close_reason TEXT)")
                conn.execute(
                    "INSERT INTO positions (symbol, side, amount, entry_price, exit_price, "
                    "sl_price, status, opened_ts, closed_ts, realized_pnl, close_reason) "
                    "VALUES ('A/USDT:USDT','long',10,1.0,0.95,0.95,'CLOSED',1,2,-0.5,'sl')")
                conn.execute(
                    "INSERT INTO positions (symbol, side, amount, entry_price, status) "
                    "VALUES ('B/USDT:USDT','long',10,1.0,'OPEN')")
                conn.commit()
            closed = pc.load_closed_positions(db_path=path)
            self.assertEqual(len(closed), 1)
            self.assertEqual(closed[0]["symbol"], "A/USDT:USDT")
            m = pc.summarize(closed)
            self.assertAlmostEqual(m["net_pnl"], -0.5)
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
