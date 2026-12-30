"""Pruebas sin red. Ejecutar:  python -m unittest test_core -v"""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "test.db")

import dashboard  # noqa: E402
import detectors  # noqa: E402
import notify  # noqa: E402
import onchain  # noqa: E402
import storage  # noqa: E402
from exchange import Ticker  # noqa: E402


def goplus(**overrides) -> dict:
    """Respuesta de GoPlus de un token sano; cada prueba cambia lo que necesita."""
    data = {"is_honeypot": "0", "cannot_sell_all": "0", "is_airdrop_scam": "0", "owner_change_balance": "0",
            "is_open_source": "1", "is_proxy": "0", "is_mintable": "0", "slippage_modifiable": "0",
            "transfer_pausable": "0", "can_take_back_ownership": "0", "is_blacklisted": "0",
            "buy_tax": "0.01", "sell_tax": "0.01", "holder_count": "5231",
            "holders": [{"address": f"0x{i:040x}", "is_contract": "0", "percent": "0.01"} for i in range(1, 11)],
            "lp_holders": [{"address": "0xlp", "is_locked": 1, "percent": "0.95"}]}
    data.update(overrides)
    return data

class TrustScore(unittest.TestCase):
    def test_token_sano_tiene_100(self):
        self.assertEqual(onchain.trust_score(onchain.parse_security(goplus())), 100)

    def test_honeypot_y_similares_son_cero(self):
        for field in ("is_honeypot", "cannot_sell_all", "is_airdrop_scam", "owner_change_balance"):
            self.assertEqual(onchain.trust_score(onchain.parse_security(goplus(**{field: "1"}))), 0, field)

    def test_datos_desconocidos_no_cuentan_como_seguros(self):
        # Respuesta casi vacía: GoPlus no sabe nada del token. No debe salir una nota alta.
        sec = onchain.parse_security({"is_honeypot": "0", "holder_count": "12"})
        self.assertLess(onchain.trust_score(sec), 15)

    def test_respuesta_vacia_es_none(self):
        self.assertIsNone(onchain.parse_security({}))
        self.assertIsNone(onchain.parse_security({"is_honeypot": "", "is_open_source": ""}))

    def test_concentracion_ignora_contratos_y_quema(self):
        holders = [{"address": "0x000000000000000000000000000000000000dead", "is_contract": "0", "percent": "0.60"},
                   {"address": "0xpool", "is_contract": "1", "percent": "0.30"},
                   {"address": "0xabc", "is_contract": "0", "percent": "0.02"}]
        self.assertAlmostEqual(onchain.parse_security(goplus(holders=holders))["top10_pct"], 0.02)

    def test_liquidez_sin_bloquear_resta(self):
        locked = onchain.trust_score(onchain.parse_security(goplus()))
        free = onchain.trust_score(onchain.parse_security(goplus(lp_holders=[{"is_locked": 0, "percent": "1"}])))
        self.assertLess(free, locked)

class Dex(unittest.TestCase):
    def pair(self, chain, address, price, liquidity, symbol="ABC", created=None):
        return {"chainId": chain, "baseToken": {"address": address, "symbol": symbol}, "priceUsd": str(price),
                "liquidity": {"usd": liquidity}, "volume": {"h24": 1000}, "url": f"https://dexscreener.com/{chain}/{address}",
                "pairCreatedAt": created}

    def setUp(self):
        onchain._cache.clear()

    def test_descarta_homonimos_por_precio_y_simbolo(self):
        pairs = [self.pair("bsc", "0xfalso", 9.0, 5_000_000),             # mismo símbolo, otro token
                 self.pair("ethereum", "0xotro", 1.02, 9_000_000, "XYZ"),  # otro símbolo
                 self.pair("base", "0xbueno", 1.05, 200_000),
                 self.pair("base", "0xBUENO", 1.04, 100_000)]
        with mock.patch.object(onchain, "_fetch_pairs", return_value=pairs):
            token = onchain.find_token("ABC", 1.0)
        self.assertEqual((token["chain"], token["contract"]), ("base", "0xbueno"))
        self.assertAlmostEqual(token["liquidity_usd"], 300_000)

    def test_sin_coincidencia_devuelve_none(self):
        with mock.patch.object(onchain, "_fetch_pairs", return_value=[self.pair("bsc", "0x1", 50, 1e6)]):
            self.assertIsNone(onchain.find_token("ABC", 1.0))

    def test_edad_del_par(self):
        created = (time.time() - 2 * 86400) * 1000
        with mock.patch.object(onchain, "_fetch_pairs", return_value=[self.pair("base", "0x1", 1, 1e5, created=created)]):
            self.assertAlmostEqual(onchain.find_token("ABC", 1.0)["age_days"], 2, delta=0.01)

    def test_solana_no_llama_a_goplus(self):
        pairs = [self.pair("solana", "So1", 1.0, 1e6)]
        with mock.patch.object(onchain, "_fetch_pairs", return_value=pairs), \
                mock.patch.object(onchain, "_fetch_security") as goplus_call:
            oc = onchain.lookup("ABC", 1.0, 10e6)
        goplus_call.assert_not_called()
        self.assertIsNone(oc["trust_score"])

class Assess(unittest.TestCase):
    def oc(self, **sec):
        security = onchain.parse_security(goplus(**sec))
        return {"security": security, "trust_score": onchain.trust_score(security),
                "liquidity_usd": 500_000, "liq_ratio": 0.05, "age_days": 30}

    def test_token_sano_sin_avisos(self):
        self.assertEqual(onchain.assess(self.oc()), ([], [], False))

    def test_honeypot_es_riesgo_critico(self):
        risks, _, critical = onchain.assess(self.oc(is_honeypot="1"))
        self.assertTrue(critical)
        self.assertTrue(any("Honeypot" in r for r in risks))

    def test_impuesto_de_venta_abusivo(self):
        risks, _, critical = onchain.assess(self.oc(sell_tax="0.35"))
        self.assertTrue(critical and any("35%" in r for r in risks))

    def test_avisos_no_convierten_en_trampa(self):
        oc = self.oc(is_mintable="1", is_proxy="1")
        oc.update(liquidity_usd=10_000, age_days=1)
        risks, warnings, critical = onchain.assess(oc)
        self.assertEqual(risks, [])
        self.assertFalse(critical)
        self.assertGreaterEqual(len(warnings), 4)

    def test_sin_goplus_solo_avisos_de_liquidez(self):
        risks, warnings, critical = onchain.assess({"security": None, "trust_score": None,
                                                     "liquidity_usd": 1000, "liq_ratio": None, "age_days": None})
        self.assertEqual((risks, critical), ([], False))
        self.assertEqual(len(warnings), 1)

def fake_signal(**extra) -> dict:
    main = Ticker("mexc", "spot", "ABC/USDT", "ABC", "ABC", 1.0, 40.0, 5e6)
    sig = {"base": "ABC", "main": main, "markets": [main], "kind": "PUMP", "score": 80, "price": 1.0,
           "rvol": 5.0, "change_24h": 40.0, "chg_1h": 6.0, "chg_15m": 2.0, "volume_usd": 5e6,
           "bid_usd": 90_000, "ask_usd": 60_000, "spread_pct": 0.2, "from_high": -1.0, "vs_vwap": 3.0,
           "market_cap": 20e6, "funding": None, "atr_pct": 2.0, "confirmed": False,
           "risks": [], "warnings": [], "onchain": None, "trust_score": None, "critical": False, "severity": "LOW"}
    sig.update(extra)
    return sig

class Classification(unittest.TestCase):
    def test_riesgo_on_chain_convierte_pump_en_trampa(self):
        sig = fake_signal()
        oc = {"chain": "bsc", "contract": "0xabc", "liquidity_usd": 9e5, "liq_ratio": 0.05, "age_days": 20,
              "pair_url": None, "security": onchain.parse_security(goplus(is_honeypot="1")), "trust_score": 0}
        with mock.patch.object(onchain, "lookup", return_value=oc):
            detectors.apply_onchain(sig)
        self.assertEqual(sig["kind"], "TRAMPA")
        self.assertEqual(detectors.severity(sig), "CRITICAL")

    def test_sin_token_on_chain_no_cambia_nada(self):
        sig = fake_signal()
        with mock.patch.object(onchain, "lookup", return_value=None):
            detectors.apply_onchain(sig)
        self.assertEqual((sig["kind"], sig["trust_score"]), ("PUMP", None))

    def test_severidad(self):
        self.assertEqual(detectors.severity(fake_signal()), "LOW")
        self.assertEqual(detectors.severity(fake_signal(warnings=["a", "b"])), "MEDIUM")
        self.assertEqual(detectors.severity(fake_signal(risks=["x"])), "HIGH")
        self.assertEqual(detectors.severity(fake_signal(trust_score=45)), "HIGH")

class Database(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        storage.init_db()

    def setUp(self):
        # cada prueba usa una base temporal aislada: no depende del orden de
        # importación (si otro módulo ya importó storage con DB_PATH por
        # defecto) ni escribe en bot_history.db del cwd.
        isolated = os.path.join(tempfile.mkdtemp(), "test.db")
        patcher = mock.patch.object(storage, "DB_PATH", isolated)
        patcher.start()
        self.addCleanup(patcher.stop)
        storage.init_db()

    def test_migra_una_base_antigua(self):
        old = os.path.join(tempfile.mkdtemp(), "old.db")
        with mock.patch.object(storage, "DB_PATH", old):
            storage._run("CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, base TEXT, "
                          "exchange TEXT, symbol TEXT, kind TEXT, score INTEGER, price REAL, done INTEGER DEFAULT 0, "
                          "outcome TEXT, ret_1h REAL, ret_4h REAL, ret_24h REAL, max_up REAL, max_down REAL)")
            storage._run("INSERT INTO signals (ts, base, kind, score, price) VALUES (1, 'OLD', 'PUMP', 70, 1)")
            storage.init_db()
            columns = {row[1] for row in storage._run("PRAGMA table_info(signals)")}
            self.assertTrue(set(storage.NEW_COLUMNS) <= columns)
            self.assertEqual(storage.recent_signals()[0]["base"], "OLD")

    def test_guardar_y_leer_con_datos_on_chain(self):
        oc = {"chain": "base", "contract": "0xabc", "liquidity_usd": 123_000.0}
        storage.save_signal(fake_signal(base="SAVED", onchain=oc, trust_score=77, severity="MEDIUM",
                                         warnings=["Liquidez DEX baja"]))
        row = next(r for r in storage.recent_signals(500) if r["base"] == "SAVED")
        self.assertEqual((row["trust_score"], row["severity"], row["chain"]), (77, "MEDIUM", "base"))
        self.assertIn("Liquidez DEX baja", row["flags"])
        self.assertEqual([r["base"] for r in storage.recent_signals(500, severity="MEDIUM") if r["base"] == "SAVED"], ["SAVED"])

    def test_estadisticas_del_dashboard(self):
        storage.save_signal(fake_signal(base="STATS", severity="CRITICAL", trust_score=10))
        stats = storage.dashboard_stats()
        self.assertGreaterEqual(stats["total"], 1)
        self.assertGreaterEqual(stats["critical_24h"], 1)
        self.assertIn("results", stats)

    def test_measure_toma_stop_si_coinciden(self):
        ts = 1_000_000.0
        candles = [[(ts + i * 300) * 1000, 1, 1.0, 1.0, 1.0, 1] for i in range(288)]
        candles[10] = [(ts + 10 * 300) * 1000, 1, 1.12, 0.90, 1.0, 1]  # toca TP y SL en la misma vela
        self.assertEqual(storage.measure(candles, ts, 1.0)[0], "SL")

class Web(unittest.TestCase):
    def setUp(self):
        self.client = dashboard.app.test_client()

    def test_paginas_y_api(self):
        self.assertEqual(self.client.get("/health").status_code, 200)
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"/script.js", page.data)
        for asset in ("/style.css", "/script.js"):
            with self.client.get(asset) as response:
                self.assertEqual(response.status_code, 200, asset)
        for private in ("/dashboard.py", "/.env", "/config.py", "/static/config.py", "/bot_history.db"):
            self.assertEqual(self.client.get(private).status_code, 404, private)
        self.assertIsInstance(self.client.get("/api/signals?severity=nope&kind=pump").get_json(), list)
        self.assertIn("pump_hit_pct", self.client.get("/api/stats").get_json())

    def test_contrasena(self):
        import base64
        with mock.patch.object(dashboard, "DASHBOARD_PASSWORD", "secreto"):
            self.assertEqual(self.client.get("/api/stats").status_code, 401)
            self.assertEqual(self.client.get("/health").status_code, 200)
            good = {"Authorization": "Basic " + base64.b64encode(f"{dashboard.DASHBOARD_USER}:secreto".encode()).decode()}
            bad = {"Authorization": "Basic " + base64.b64encode(b"admin:mal").decode()}
            self.assertEqual(self.client.get("/api/stats", headers=good).status_code, 200)
            self.assertEqual(self.client.get("/api/stats", headers=bad).status_code, 401)

class Messages(unittest.TestCase):
    def test_mensaje_con_seguridad_on_chain(self):
        oc = {"chain": "bsc", "contract": "0x" + "ab" * 20, "liquidity_usd": 250_000.0, "liq_ratio": 0.0123,
              "age_days": 3.2, "pair_url": "https://dexscreener.com/bsc/0xpair?a=1&b=2",
              "security": onchain.parse_security(goplus())}
        text = notify.format_signal(fake_signal(base="A<B>", onchain=oc, trust_score=88, severity="LOW"))
        self.assertIn("A&lt;B&gt;", text)
        self.assertIn("Trust Score 🟢 88/100", text)
        self.assertIn("<code>0x" + "ab" * 20 + "</code>", text)
        self.assertIn("a=1&amp;b=2", text)
        self.assertIn("1.2% del MC", text)
        self.assertLess(len(text), 4096)

    def test_mensaje_sin_token_on_chain(self):
        text = notify.format_signal(fake_signal())
        self.assertIn("Riesgo LOW", text)
        self.assertNotIn("Trust Score", text)

if __name__ == "__main__":
    unittest.main()
