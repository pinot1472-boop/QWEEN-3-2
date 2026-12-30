"""Historial de señales y medición de sus resultados reales (SQLite)."""
import logging
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone

from config import DB_PATH, STOP_LOSS_PCT, TAKE_PROFIT_PCT

logger = logging.getLogger(__name__)

# Columnas añadidas después de la primera versión: se crean solas en bases de datos antiguas
NEW_COLUMNS = {"severity": "TEXT", "trust_score": "INTEGER", "chain": "TEXT", "contract": "TEXT",
               "liquidity_usd": "REAL", "flags": "TEXT", "notified": "INTEGER DEFAULT 0"}

def _connect():
    return sqlite3.connect(DB_PATH, timeout=15)

def _run(sql: str, params=()) -> list:
    with closing(_connect()) as conn, conn:
        return conn.execute(sql, params).fetchall()

def _exec(sql: str, params=()):
    """Como _run, pero devuelve lastrowid (para INSERTs)."""
    with closing(_connect()) as conn, conn:
        cur = conn.execute(sql, params)
        return cur.lastrowid

def _query(sql: str, params=()) -> list:
    """Como _run, pero devuelve diccionarios (para el dashboard)."""
    with closing(_connect()) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(sql, params).fetchall()]

def init_db():
    _run("""CREATE TABLE IF NOT EXISTS signals (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, base TEXT, exchange TEXT, symbol TEXT,
        kind TEXT, score INTEGER, price REAL, done INTEGER DEFAULT 0,
        outcome TEXT, ret_1h REAL, ret_4h REAL, ret_24h REAL, max_up REAL, max_down REAL)""")
    existing = {row[1] for row in _run("PRAGMA table_info(signals)")}
    for name, kind in NEW_COLUMNS.items():
        if name not in existing:
            _run(f"ALTER TABLE signals ADD COLUMN {name} {kind}")
    # --- Capa de ejecución (FASE 1): órdenes, posiciones y eventos. El estado vive
    # aquí (SQLite en el volumen de Railway) para sobrevivir reinicios y redeplloys.
    _run("""CREATE TABLE IF NOT EXISTS orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        client_order_id TEXT UNIQUE NOT NULL,
        exchange_order_id TEXT, signal_id INTEGER, symbol TEXT NOT NULL,
        side TEXT NOT NULL, type TEXT NOT NULL, amount REAL NOT NULL,
        filled REAL DEFAULT 0, average REAL, price REAL,
        status TEXT NOT NULL DEFAULT 'PENDING',
        reduce_only INTEGER DEFAULT 0, role TEXT, error TEXT,
        created_ts REAL, updated_ts REAL)""")
    _run("""CREATE TABLE IF NOT EXISTS positions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        signal_id INTEGER, symbol TEXT NOT NULL, side TEXT NOT NULL,
        amount REAL NOT NULL, entry_price REAL NOT NULL,
        sl_price REAL, tp_price REAL, sl_verified INTEGER DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'OPEN',
        opened_ts REAL, closed_ts REAL, exit_price REAL,
        realized_pnl REAL, close_reason TEXT)""")
    _run("""CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, level TEXT, kind TEXT, message TEXT)""")
    _run("""CREATE TABLE IF NOT EXISTS risk_state (
        key TEXT PRIMARY KEY, value TEXT, updated_ts REAL)""")
    _run("PRAGMA journal_mode=WAL")  # el dashboard lee mientras el bot escribe
    logger.info(f"Base de datos lista: {DB_PATH}")

def last_signal(base: str, kind: str):
    rows = _run("SELECT ts, price FROM signals WHERE base=? AND kind=? ORDER BY ts DESC LIMIT 1", (base, kind))
    return rows[0] if rows else None

def save_signal(s: dict) -> int:
    """Guarda la señal y devuelve su id. Se llama ANTES de enviar el aviso (H2):
    si Telegram falla, la señal queda registrada y no se duplica al reevaluar."""
    oc = s.get("onchain") or {}
    return _exec("INSERT INTO signals (ts, base, exchange, symbol, kind, score, price, severity, trust_score, "
                 "chain, contract, liquidity_usd, flags) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (time.time(), s["base"], s["main"].exchange, s["main"].symbol, s["kind"], s["score"], s["price"],
                  s.get("severity"), s.get("trust_score"), oc.get("chain"), oc.get("contract"),
                  oc.get("liquidity_usd"), " | ".join(s["risks"] + s["warnings"])))

def mark_signal_notified(signal_id: int) -> None:
    _run("UPDATE signals SET notified=1 WHERE id=?", (signal_id,))

# ---------- Estado de la ejecución (FASE 1) ----------
# El exchange manda: estas tablas son la contabilidad del bot y se reconcilian
# contra BingX al arrancar y periódicamente (execution.reconcile).

OPEN_ORDER_STATUSES = ("PENDING", "SUBMITTED", "OPEN", "PARTIALLY_FILLED")
TERMINAL_ORDER_STATUSES = ("FILLED", "CANCELED", "REJECTED", "EXPIRED", "FAILED")

def insert_order(client_order_id: str, symbol: str, side: str, order_type: str, amount: float,
                 role: str = None, signal_id: int = None, reduce_only: bool = False,
                 price: float = None) -> int:
    """Registra una orden ANTES de enviarla (idempotencia: client_order_id UNIQUE).
    Si ya existe con el mismo clientOrderId, devuelve el id existente sin duplicar."""
    now = time.time()
    rows = _run("SELECT id FROM orders WHERE client_order_id=?", (client_order_id,))
    if rows:
        return rows[0][0]
    return _exec("INSERT INTO orders (client_order_id, symbol, side, type, amount, role, signal_id, "
                 "reduce_only, price, status, created_ts, updated_ts) "
                 "VALUES (?,?,?,?,?,?,?,?,?,'PENDING',?,?)",
                 (client_order_id, symbol, side, order_type, amount, role, signal_id,
                  int(reduce_only), price, now, now))

def update_order(client_order_id: str, **fields) -> None:
    allowed = {"exchange_order_id", "filled", "average", "status", "error"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return
    sets["updated_ts"] = time.time()
    clause = ", ".join(f"{k}=?" for k in sets)
    _run(f"UPDATE orders SET {clause} WHERE client_order_id=?", (*sets.values(), client_order_id))

def get_order(client_order_id: str):
    rows = _run("SELECT id, client_order_id, exchange_order_id, signal_id, symbol, side, type, amount, "
                "filled, average, price, status, reduce_only, role, error FROM orders WHERE client_order_id=?",
                (client_order_id,))
    if not rows:
        return None
    cols = ("id", "client_order_id", "exchange_order_id", "signal_id", "symbol", "side", "type",
            "amount", "filled", "average", "price", "status", "reduce_only", "role", "error")
    return dict(zip(cols, rows[0], strict=True))

def open_orders() -> list:
    marks = ",".join("?" for _ in OPEN_ORDER_STATUSES)
    rows = _query(f"SELECT id, client_order_id, exchange_order_id, signal_id, symbol, side, type, amount, "
                  f"filled, average, price, status, reduce_only, role, created_ts FROM orders "
                  f"WHERE status IN ({marks}) ORDER BY id", OPEN_ORDER_STATUSES)
    return rows

def has_order_for_signal(signal_id: int, role: str = None) -> bool:
    if role:
        return bool(_run("SELECT 1 FROM orders WHERE signal_id=? AND role=? LIMIT 1", (signal_id, role)))
    return bool(_run("SELECT 1 FROM orders WHERE signal_id=? LIMIT 1", (signal_id,)))

def insert_position(signal_id, symbol: str, side: str, amount: float, entry_price: float,
                    sl_price: float = None, tp_price: float = None) -> int:
    return _exec("INSERT INTO positions (signal_id, symbol, side, amount, entry_price, sl_price, tp_price, "
                 "sl_verified, status, opened_ts) VALUES (?,?,?,?,?,?,?,0,'OPEN',?)",
                 (signal_id, symbol, side, amount, entry_price, sl_price, tp_price, time.time()))

def update_position(position_id: int, **fields) -> None:
    allowed = {"amount", "entry_price", "sl_price", "tp_price", "sl_verified", "status",
               "closed_ts", "exit_price", "realized_pnl", "close_reason"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return
    clause = ", ".join(f"{k}=?" for k in sets)
    _run(f"UPDATE positions SET {clause} WHERE id=?", (*sets.values(), position_id))

def open_positions() -> list:
    return _query("SELECT id, signal_id, symbol, side, amount, entry_price, sl_price, tp_price, "
                  "sl_verified, status, opened_ts FROM positions WHERE status='OPEN' ORDER BY id")

def get_position(position_id: int):
    rows = _query("SELECT id, signal_id, symbol, side, amount, entry_price, sl_price, tp_price, "
                  "sl_verified, status, opened_ts, closed_ts, exit_price, realized_pnl, close_reason "
                  "FROM positions WHERE id=?", (position_id,))
    return rows[0] if rows else None

def open_position_for_symbol(symbol: str):
    rows = _query("SELECT id, signal_id, symbol, side, amount, entry_price, sl_price, tp_price, "
                  "sl_verified, status, opened_ts FROM positions WHERE status='OPEN' AND symbol=? "
                  "ORDER BY id LIMIT 1", (symbol,))
    return rows[0] if rows else None

def log_event(level: str, kind: str, message: str) -> None:
    _run("INSERT INTO events (ts, level, kind, message) VALUES (?,?,?,?)",
         (time.time(), level, kind, message[:2000]))
    if level in ("ERROR", "CRITICAL"):
        logger.error(f"[{kind}] {message}")
    else:
        logger.info(f"[{kind}] {message}")

def realized_pnl_since(ts: float):
    """(PnL realizado, nº de operaciones) desde el instante ts (epoch, cerrado)."""
    rows = _run("SELECT COALESCE(SUM(realized_pnl), 0), COUNT(*) FROM positions "
                "WHERE status='CLOSED' AND closed_ts>=?", (ts,))
    return float(rows[0][0] or 0.0), int(rows[0][1] or 0)

def utc_day_start(now: float = None) -> float:
    """Inicio del día UTC actual (epoch). La pérdida diaria se mide en día UTC."""
    now = time.time() if now is None else now
    day = datetime.fromtimestamp(now, tz=timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return day.timestamp()

def get_risk_state(key: str, default=None):
    rows = _run("SELECT value FROM risk_state WHERE key=?", (key,))
    return rows[0][0] if rows else default

def set_risk_state(key: str, value) -> None:
    _run("INSERT OR REPLACE INTO risk_state (key, value, updated_ts) VALUES (?,?,?)",
         (key, str(value), time.time()))

def measure(candles: list, ts: float, price: float):
    """Recorrido en las 24 h siguientes. Si TP y SL caen en la misma vela, cuenta SL."""
    after = [c for c in candles if ts * 1000 <= c[0] < (ts + 86400) * 1000]
    if not after or after[-1][0] < (ts + 82800) * 1000:  # faltan datos
        return None
    outcome = "NINGUNO"
    for _, _, high, low, _, _ in after:
        if low <= price * (1 - STOP_LOSS_PCT / 100):
            outcome = "SL"
            break
        if high >= price * (1 + TAKE_PROFIT_PCT / 100):
            outcome = "TP"
            break
    def pct(value):
        return (value / price - 1) * 100

    def at(hours):
        return pct(([c[4] for c in after if c[0] < (ts + hours * 3600) * 1000] or [price])[-1])

    return (outcome, at(1), at(4), at(24), pct(max(c[2] for c in after)), pct(min(c[3] for c in after)))

def evaluate_pending(clients: dict):
    now = time.time()
    pending = _run("SELECT id, ts, exchange, symbol, price FROM signals WHERE done=0 AND ts<?", (now - 86400,))
    for signal_id, ts, exchange, symbol, price in pending:
        if exchange not in clients:
            continue
        try:
            data = exchange.candles(clients[exchange], symbol, "5m", 288, int(ts * 1000))
            result = measure(data, ts, price)
        except Exception as e:
            logger.warning(f"No se pudo evaluar {symbol}: {type(e).__name__}")
            result = None
        if result:
            _run("UPDATE signals SET done=1, outcome=?, ret_1h=?, ret_4h=?, ret_24h=?, max_up=?, max_down=? "
                 "WHERE id=?", (*result, signal_id))
        elif now - ts > 7 * 86400:
            _run("UPDATE signals SET done=2 WHERE id=?", (signal_id,))  # sin datos (deslistada)

def results_by_kind() -> list:
    """Resultados medidos de las señales con 24 h de recorrido, agrupados por tipo."""
    return _query("""SELECT kind, COUNT(*) AS n, SUM(outcome='TP') AS tp, SUM(outcome='SL') AS sl,
                     AVG(max_up) AS max_up, AVG(max_down) AS max_down, AVG(ret_1h) AS ret_1h,
                     AVG(ret_4h) AS ret_4h, AVG(ret_24h) AS ret_24h
                     FROM signals WHERE done=1 GROUP BY kind""")

def stats() -> str:
    rows = results_by_kind()
    if not rows:
        return "📊 Aún no hay señales con 24h de recorrido para medir."
    lines = [f"📊 <b>Resultados reales</b> (¿+{TAKE_PROFIT_PCT:g}% antes que -{STOP_LOSS_PCT:g}%?)"]
    for r in rows:
        n = r["n"]
        lines.append(f"<b>{r['kind']}</b>: {n} señales · objetivo {r['tp'] * 100 / n:.0f}% · stop {r['sl'] * 100 / n:.0f}%\n"
                     f"   media 1h {r['ret_1h']:+.1f}% · 4h {r['ret_4h']:+.1f}% · 24h {r['ret_24h']:+.1f}% · "
                     f"máx {r['max_up']:+.1f}% · mín {r['max_down']:+.1f}%")
    return "\n".join(lines)

# ---------- Consultas del dashboard ----------

def recent_signals(limit: int = 100, severity: str = None, kind: str = None) -> list:
    where, params = [], []
    if severity:
        where.append("severity=?")
        params.append(severity)
    if kind:
        where.append("kind=?")
        params.append(kind)
    sql = ("SELECT id, ts, base, exchange, kind, score, price, severity, trust_score, chain, contract, "
           "liquidity_usd, flags, done, outcome, ret_24h, max_up, max_down FROM signals"
           + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY ts DESC LIMIT ?")
    return _query(sql, (*params, max(1, min(limit, 500))))

def dashboard_stats() -> dict:
    day = time.time() - 86400
    total = _query("""SELECT COUNT(*) AS total, SUM(ts>=?) AS last_24h,
                      SUM(ts>=? AND severity='CRITICAL') AS critical_24h, AVG(trust_score) AS avg_trust
                      FROM signals""", (day, day))[0]
    pumps = _query("""SELECT COUNT(*) AS n, SUM(outcome='TP') AS tp, SUM(outcome='SL') AS sl
                      FROM signals WHERE kind='PUMP' AND done=1""")[0]
    return {
        "total": total["total"] or 0, "last_24h": total["last_24h"] or 0,
        "critical_24h": total["critical_24h"] or 0,
        "avg_trust": round(total["avg_trust"], 1) if total["avg_trust"] is not None else None,
        "pump_evaluated": pumps["n"] or 0,
        "pump_hit_pct": round(pumps["tp"] * 100 / pumps["n"], 1) if pumps["n"] else None,
        "pump_stop_pct": round(pumps["sl"] * 100 / pumps["n"], 1) if pumps["n"] else None,
        "take_profit_pct": TAKE_PROFIT_PCT, "stop_loss_pct": STOP_LOSS_PCT,
        "results": results_by_kind(),
    }
