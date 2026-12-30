"""Detector de pumps en MEXC y BingX + capa de ejecución opcional en futuros
perpetuos de BingX.

Por defecto (DRY_RUN=true y ENABLE_TRADING=false) solo avisa: no necesita claves y
no envía órdenes. Con DRY_RUN=true NUNCA se envían órdenes reales aunque
ENABLE_TRADING=true (usa el exchange simulado sim_exchange.py con precios públicos
reales de BingX). Ver .env.example, AUDITORIA.md y PROGRESO.md.
"""
import argparse
import logging
import os
import signal
import sys
import threading
import time

import detectors
import exchange
import execution
import logging_setup
import notify
import risk
import storage
from config import (
    ALERT_TRAPS,
    BINGX_API_KEY,
    BINGX_API_SECRET,
    BINGX_VST,
    COOLDOWN_HOURS,
    DRY_RUN,
    ENABLE_DASHBOARD,
    ENABLE_TRADING,
    ERROR_ALERT_COOLDOWN_SECONDS,
    HEARTBEAT_INTERVAL_SECONDS,
    HEARTBEAT_TELEGRAM_HOURS,
    LOG_FORMAT,
    LOG_LEVEL,
    PORT,
    REALERT_GAIN_PCT,
    RECONCILE_INTERVAL_SECONDS,
    SCAN_INTERVAL_SECONDS,
    SUMMARY_HOURS,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
    TELEGRAM_COMMANDS,
    TRADE_LEVERAGE,
)

logger = logging.getLogger("bot")

SHUTDOWN = threading.Event()  # lo activa SIGTERM/SIGINT: apagado limpio del bucle


def install_signal_handlers() -> None:
    """SIGTERM (redeploy de Railway) e SIGINT/SIGBREAK (local): detener el bucle
    limpiamente. Las órdenes protectoras (SL/TP) se quedan en el exchange a
    propósito: protegen las posiciones abiertas durante el reinicio."""
    def handler(signum, _frame):
        logger.warning("Señal %s recibida: apagado limpio en curso...", signum)
        SHUTDOWN.set()
    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        number = getattr(signal, name, None)
        if number is None:
            continue
        try:
            signal.signal(number, handler)
        except (ValueError, OSError):
            pass  # plataforma que no soporta esa señal

def in_cooldown(s: dict) -> bool:
    """No repite la misma moneda, salvo que haya seguido subiendo con fuerza."""
    last = storage.last_signal(s["base"], s["kind"])
    if not last:
        return False
    ts, price = last
    return time.time() - ts < COOLDOWN_HOURS * 3600 and s["price"] < price * (1 + REALERT_GAIN_PCT / 100)

def scan(clients: dict, history, dry_run: bool = False, executor=None) -> list:
    tickers = exchange.fetch_tickers(clients)
    if not tickers:
        logger.error("Sin datos de MEXC ni BingX: revisa la conexión a internet.")
    candidates = detectors.select_candidates(tickers, history)
    logger.info(f"{len(tickers)} mercados revisados · {len(candidates)} candidatas")
    caps = exchange.market_caps({base: main.price for base, main, _, _ in candidates})
    signals = []
    for candidate in candidates:
        try:
            signal = detectors.analyze(clients, candidate, caps.get(candidate[0]))
        except Exception as e:
            logger.warning(f"{candidate[0]}: {type(e).__name__}: {str(e)[:150]}")
            continue
        if signal:
            signals.append(signal)
    signals.sort(key=lambda s: s["score"], reverse=True)
    if dry_run:
        return signals
    for s in signals:
        if s["kind"] not in ("PUMP", "TRAMPA") or in_cooldown(s):
            continue
        # H2 corregido: la señal se registra ANTES de avisar. Si Telegram falla,
        # queda guardada (se mide y no se duplica el aviso en el siguiente escaneo).
        signal_id = storage.save_signal(s)
        s["signal_id"] = signal_id
        if s["kind"] == "TRAMPA" and not ALERT_TRAPS:
            continue  # guardada para medir el filtro, sin aviso
        if notify.send(notify.format_signal(s)):
            storage.mark_signal_notified(signal_id)
            logger.info(f"Aviso enviado: {s['base']} ({s['kind']}, {s['score']})")
        if executor is not None and s["kind"] == "PUMP":
            try:
                executor.on_signal(s, signal_id)
            except Exception:
                logger.exception(f"Error de ejecución para {s['base']}")
    return signals


def build_executor(clients: dict):
    """Devuelve el Executor si ENABLE_TRADING=true; si no, None (modo detección).

    Con DRY_RUN=true el cliente es el simulado (sim_exchange.SimBingX) alimentado
    con el precio público REAL de BingX y con estado persistido junto a la DB, para
    que el paper-trading sobreviva reinicios y redeplloys. Con DRY_RUN=false se
    usa el cliente autenticado (VST si BINGX_VST=true); sin claves, build_client
    termina de forma explícita: no hay fallback silencioso a simulado."""
    if not ENABLE_TRADING:
        return None
    public_bingx = clients.get("bingx")

    def price_fn(symbol: str):
        try:
            return public_bingx.fetch_ticker(symbol)["last"] if public_bingx else None
        except Exception:
            return None

    state_path = None
    if DRY_RUN:
        state_path = os.path.join(os.path.dirname(os.path.abspath(storage.DB_PATH)), "sim_state.db")
    client = execution.build_client(dry_run=DRY_RUN, api_key=BINGX_API_KEY, api_secret=BINGX_API_SECRET,
                                    vst=BINGX_VST, price_fn=price_fn, state_path=state_path)
    label = "DRY_RUN" if DRY_RUN else ("VST" if BINGX_VST else "REAL")
    risk_manager = risk.RiskManager(client, requested_leverage=TRADE_LEVERAGE, notifier=notify.send)
    logger.info("Capa de ejecución activa en modo %s (ENABLE_TRADING=true)", label)
    return execution.Executor(client, dry_run=DRY_RUN, label=label, risk=risk_manager)

def start_dashboard() -> str:
    """Arranca el dashboard en un hilo aparte. Si falla, el bot sigue funcionando. Devuelve su URL pública."""
    if not ENABLE_DASHBOARD:
        return ""
    try:
        import dashboard
        threading.Thread(target=dashboard.run, daemon=True, name="dashboard").start()
    except Exception:
        logger.exception("No se pudo arrancar el dashboard (el bot continúa sin él)")
        return ""
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()  # Railway la define al generar un dominio
    return f"https://{domain}" if domain else f"http://localhost:{PORT}"

def main():
    parser = argparse.ArgumentParser(description="Detector de pumps en MEXC y BingX")
    parser.add_argument("--once", action="store_true", help="un escaneo por pantalla, sin Telegram")
    parser.add_argument("--stats", action="store_true", help="resultados de las señales pasadas")
    parser.add_argument("--verify-bingx", action="store_true",
                        help="verificación SOLO DE LECTURA de los endpoints de BingX (no coloca órdenes)")
    parser.add_argument("--vst", action="store_true",
                        help="con --verify-bingx: usar el entorno demo VST de BingX")
    args = parser.parse_args()
    # Las consolas de Windows usan cp1252 por defecto y revientan (UnicodeEncodeError)
    # al imprimir los emojis de los avisos. Forzamos UTF-8 con sustitución segura.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    # Railway marca como error todo lo que sale por stderr: logs siempre a stdout.
    logging_setup.setup_logging(LOG_LEVEL, json_format=(LOG_FORMAT == "json"))

    if args.verify_bingx:
        ok = execution.verify_bingx(vst=args.vst, api_key=BINGX_API_KEY, api_secret=BINGX_API_SECRET)
        raise SystemExit(0 if ok else 1)

    storage.init_db()
    clients = exchange.create_clients()
    history = detectors.PriceHistory()

    if args.stats:
        storage.evaluate_pending(clients)
        print(notify.plain(storage.stats()))
        return
    if args.once:
        signals = scan(clients, history, dry_run=True)
        for s in signals:
            print(notify.plain(notify.format_signal(s)), end="\n\n")
        if not signals:
            print("No hay candidatas ahora mismo.")
        return

    install_signal_handlers()
    executor = build_executor(clients)
    if TELEGRAM_COMMANDS:
        import commands as commands_module
        command_ctx = commands_module.BotContext(
            executor=executor,
            mode_label=executor.label if executor is not None else "OFF",
            chat_id=TELEGRAM_CHAT_ID)
        commands_module.start_command_thread(command_ctx, SHUTDOWN)
    # Observabilidad (FASE 5): alertas de error a Telegram + heartbeat de vida.
    telegram_ok = bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)
    if telegram_ok:
        logging.getLogger().addHandler(logging_setup.TelegramErrorAlerts(
            notify.send, cooldown_seconds=ERROR_ALERT_COOLDOWN_SECONDS))

    def _heartbeat_stats():
        return {"mode": getattr(executor, "label", "OFF") if executor else "OFF"}

    heartbeat = logging_setup.Heartbeat(
        interval_seconds=HEARTBEAT_INTERVAL_SECONDS,
        telegram_hours=HEARTBEAT_TELEGRAM_HOURS,
        sender=notify.send if telegram_ok else None,
        stats_fn=_heartbeat_stats, shutdown=SHUTDOWN)
    heartbeat.start()
    dashboard_url = start_dashboard()
    startup_text = notify.startup_message(dashboard_url)
    if executor is not None:
        startup_text += "\n" + executor.startup()  # reconciliación inicial: el exchange manda
    if not notify.send(startup_text):
        raise SystemExit("Telegram no funciona: revisa TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID")

    started_at = time.time()
    next_eval = started_at  # evalúa resultados pendientes poco después de arrancar
    # M5 corregido: el resumen ya no sale en el primer minuto (ya hay mensaje de arranque).
    next_summary = started_at + SUMMARY_HOURS * 3600 if SUMMARY_HOURS else 0
    next_reconcile = started_at + RECONCILE_INTERVAL_SECONDS if executor is not None else 0
    while not SHUTDOWN.is_set():
        started = time.time()
        try:
            signals = scan(clients, history, executor=executor)
            if executor is not None and executor.risk is not None:
                executor.risk.monitor()  # kill switches: pérdida diaria y drawdown
            if executor is not None and started >= next_reconcile:
                executor.reconcile()
                next_reconcile = started + RECONCILE_INTERVAL_SECONDS
            if started >= next_eval:
                storage.evaluate_pending(clients)
                next_eval = started + 1800
            if SUMMARY_HOURS and started >= next_summary:
                notify.send(notify.format_summary(signals, storage.stats()))
                next_summary = started + SUMMARY_HOURS * 3600
        except Exception:
            logger.exception("Error en el escaneo")
        # Duerme en trozos para responder rápido a SIGTERM (apagado limpio).
        deadline = time.time() + max(10, SCAN_INTERVAL_SECONDS - (time.time() - started))
        while time.time() < deadline and not SHUTDOWN.is_set():
            time.sleep(min(1.0, max(0.05, deadline - time.time())))
    heartbeat.stop()
    if executor is not None:
        executor.shutdown()  # deja de aceptar trabajo; los SL/TP siguen en el exchange
    logger.info("Bot detenido limpiamente.")

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Bot detenido.")
