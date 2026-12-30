"""Comandos de Telegram (FASE 2): /status /pnl /pause /resume /close_all.

Seguridad: SOLO se atiende al chat ID configurado (TELEGRAM_CHAT_ID); los
comandos de otros chats se ignoran y se loguean. /close_all exige confirmación
explícita dentro de una ventana de tiempo (/close_all confirm). Las respuestas
siempre van por notify.send (al chat configurado), nunca al chat de origen.

El polling (getUpdates long-polling) corre en un hilo daemon y muere con el
apagado limpio (SHUTDOWN). Sin TELEGRAM_BOT_TOKEN/CHAT_ID no arranca.
"""
import logging
import threading
import time

import requests

import notify
import storage
from config import CLOSE_ALL_CONFIRM_WINDOW_SECONDS, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, TELEGRAM_COMMANDS
from risk import HALT_REASON_KEY, PEAK_EQUITY_KEY

logger = logging.getLogger(__name__)

HELP_TEXT = (
    "Comandos disponibles (solo este chat):\n"
    "/status — modo, equity, posiciones y estado de riesgo\n"
    "/pnl — PnL realizado de hoy (UTC) y total\n"
    "/pause — detener aperturas nuevas\n"
    "/resume — reanudar (levanta también el kill switch)\n"
    "/close_all — pedir cierre total; confirma con /close_all confirm\n"
    "/help — esta ayuda"
)


class BotContext:
    """Estado compartido de los comandos: executor, riesgo, modo y confirmaciones."""

    def __init__(self, executor=None, mode_label: str = "OFF", chat_id=None):
        self.executor = executor                       # execution.Executor o None
        self.risk = getattr(executor, "risk", None)    # risk.RiskManager o None
        self.mode_label = mode_label                   # 'DRY_RUN' | 'VST' | 'REAL' | 'OFF'
        self.chat_id = str(chat_id) if chat_id else None
        self.pending_close_all_until = 0.0


def handle_command(text: str, chat_id, ctx: BotContext):
    """Procesa un comando y devuelve el texto de respuesta (None si se ignora).
    Función pura respecto a la red: testeable sin Telegram."""
    text = (text or "").strip()
    if not text.startswith("/"):
        return None
    if ctx.chat_id and str(chat_id) != ctx.chat_id:
        # No es tu chat: ignorar y loguear. Nunca ejecutar comandos de terceros.
        storage.log_event("WARNING", "tg_foreign_chat",
                           f"Comando de otro chat ignorado: {str(chat_id)[:20]}")
        return None
    parts = text.split()
    command = parts[0].split("@")[0].lower()  # quita @nombre del bot
    args = parts[1:]
    if command in ("/start", "/help"):
        return HELP_TEXT
    if command == "/status":
        return _status(ctx)
    if command == "/pnl":
        return _pnl()
    if command == "/pause":
        if ctx.risk is None:
            return "El trading no está activo (ENABLE_TRADING=false): nada que pausar."
        ctx.risk.pause("comando /pause")
        return ("⏸️ Pausa activada: no se abrirán posiciones nuevas. "
                "Las abiertas siguen protegidas por su SL/TP.")
    if command == "/resume":
        if ctx.risk is None:
            return "El trading no está activo (ENABLE_TRADING=false)."
        was_halted = ctx.risk.is_halted()
        ctx.risk.resume()
        reply = "▶️ Trading reanudado."
        if was_halted:
            reply += " El kill switch estaba ACTIVO; se levanta por tu confirmación manual."
        return reply
    if command == "/close_all":
        return _close_all(args, ctx)
    return f"Comando desconocido: {command}\n{HELP_TEXT}"


def _status(ctx: BotContext) -> str:
    lines = [f"📊 Estado [{ctx.mode_label}]"]
    if ctx.risk is not None:
        equity = ctx.risk.equity()
        peak = storage.get_risk_state(PEAK_EQUITY_KEY)
        lines.append(f"- Equity: {equity if equity is not None else 'n/d'} USDT · pico: {peak or 'n/d'}")
        if ctx.risk.is_halted():
            reason = storage.get_risk_state(HALT_REASON_KEY, "?")
            lines.append(f"- Trading: 🛑 PARADO (kill switch: {reason})")
        elif ctx.risk.is_paused():
            lines.append("- Trading: ⏸️ en pausa")
        else:
            lines.append("- Trading: activo")
        daily, trades = storage.realized_pnl_since(storage.utc_day_start())
        lines.append(f"- PnL realizado hoy: {daily:+.2f} USDT ({trades} ops)")
    positions = storage.open_positions()
    lines.append(f"- Posiciones abiertas: {len(positions)}")
    for position in positions:
        lines.append(f"  · {position['symbol']} {position['side']} {position['amount']:g} "
                     f"@ {position['entry_price']:.6g} · SL {'✓' if position['sl_verified'] else '✗'} "
                     f"· TP {position['tp_price'] or 'n/d'}")
    lines.append(f"- Órdenes abiertas en el libro: {len(storage.open_orders())}")
    return "\n".join(lines)


def _pnl() -> str:
    daily, trades_day = storage.realized_pnl_since(storage.utc_day_start())
    total, trades_total = storage.realized_pnl_since(0.0)
    return (f"💰 PnL realizado hoy (UTC): {daily:+.2f} USDT ({trades_day} operaciones)\n"
            f"💰 PnL realizado total: {total:+.2f} USDT ({trades_total} operaciones)\n"
            f"(Solo realizado: no incluye el no realizado de posiciones abiertas.)")


def _close_all(args, ctx: BotContext) -> str:
    if ctx.executor is None:
        return "El trading no está activo: no hay posiciones que cerrar."
    positions = storage.open_positions()
    if not positions:
        ctx.pending_close_all_until = 0.0
        return "No hay posiciones abiertas."
    confirm = " ".join(args).strip().lower()
    if confirm in ("confirm", "confirmar", "si", "sí"):
        if time.time() > ctx.pending_close_all_until:
            return "⌛ Confirmación expirada. Vuelve a pedir /close_all para confirmar de nuevo."
        ctx.pending_close_all_until = 0.0
        results = []
        for position in positions:
            ok = ctx.executor.close_position(position["id"], "close_all")
            results.append(f"{position['symbol']}: {'cerrada' if ok else 'FALLO'}")
        storage.log_event("WARNING", "close_all",
                           "Cierre total por comando Telegram: " + " · ".join(results))
        return "🔒 Cierre total ejecutado:\n" + "\n".join(results)
    ctx.pending_close_all_until = time.time() + CLOSE_ALL_CONFIRM_WINDOW_SECONDS
    symbols = ", ".join(p["symbol"] for p in positions)
    return (f"⚠️ Vas a cerrar {len(positions)} posición(es): {symbols}.\n"
            f"Confirma con /close_all confirm en {CLOSE_ALL_CONFIRM_WINDOW_SECONDS:g} segundos.")


def start_command_thread(ctx: BotContext, shutdown_event, token: str = None, chat_id: str = None):
    """Hilo daemon de long-polling de Telegram. Devuelve el hilo (o None si no
    hay token/chat configurado o TELEGRAM_COMMANDS=false)."""
    token = TELEGRAM_BOT_TOKEN if token is None else token
    chat_id = TELEGRAM_CHAT_ID if chat_id is None else chat_id
    if not TELEGRAM_COMMANDS or not token or not chat_id:
        return None

    def loop():
        offset = None
        while not shutdown_event.is_set():
            try:
                params = {"timeout": 25}
                if offset is not None:
                    params["offset"] = offset
                response = requests.get(f"https://api.telegram.org/bot{token}/getUpdates",
                                        params=params, timeout=35)
                if not response.ok:
                    storage.log_event("WARNING", "tg_poll",
                                       f"getUpdates respondió {response.status_code}")
                    shutdown_event.wait(5)
                    continue
                for update in response.json().get("result", []):
                    offset = update.get("update_id", 0) + 1
                    message = update.get("message") or update.get("edited_message") or {}
                    sender = str((message.get("chat") or {}).get("id", ""))
                    text = (message.get("text") or "").strip()
                    if not text.startswith("/"):
                        continue
                    reply = handle_command(text, sender, ctx)
                    if reply:
                        notify.send(reply)  # siempre al chat configurado
            except Exception as e:
                storage.log_event("WARNING", "tg_poll",
                                   f"{type(e).__name__}: {str(e)[:150]}")
                shutdown_event.wait(5)

    thread = threading.Thread(target=loop, daemon=True, name="tg-commands")
    thread.start()
    logger.info("Comandos de Telegram activos (solo chat configurado).")
    return thread
