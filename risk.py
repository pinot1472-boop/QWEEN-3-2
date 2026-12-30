"""Gestión de riesgo (FASE 2): sizing, límites, kill switches y filtros.

Reglas implementadas (ver test_risk.py):
- Tamaño por riesgo fijo: qty = (equity * RISK_PER_TRADE_PCT/100) / |entrada - SL|.
  Por defecto 0,5 % de la cuenta por operación según la distancia al SL.
- Máximo de posiciones abiertas y de exposición total/por dirección (nocional
  abierto como % del equity). Las altcoins van correlacionadas: los dos caps.
- Pérdida diaria máxima (PnL realizado del día UTC) y kill switch por drawdown
  desde el pico de equity persistido. Configurables; 0 = desactivado. El kill
  switch detiene APERTURAS; las posiciones existentes siguen protegidas por su SL.
- Tope de apalancamiento: TRADE_LEVERAGE nunca se aplica por encima de
  MAX_LEVERAGE. El SL debe caber holgado antes de la liquidación aproximada
  (distancia_SL <= SL_LIQ_SAFETY_RATIO * 100/apalancamiento); la liquidación
  real del exchange se verificará en VST (FASE 6).
- Filtros de liquidez (profundidad ±2 %), spread y funding adverso antes de abrir.
  Nota: la clasificación PUMP ya exige libro/spread limpios (si hay riesgo, la
  señal pasa a TRAMPA), así que datos ausentes en la señal no bloquean; los
  filtros dedicados son para el nocional y el funding.

El equity se lee del balance (fetch_balance USDT). Si no hay equity fiable, NO se
opera (decisión conservadora). El estado (pausa, kill switch, pico de equity)
persiste en SQLite (risk_state): sobrevive reinicios y redeplloys.
"""
import logging

import storage
from config import (
    MAX_DAILY_LOSS_PCT,
    MAX_DIRECTION_EXPOSURE_PCT,
    MAX_DRAWDOWN_PCT,
    MAX_LEVERAGE,
    MAX_OPEN_POSITIONS,
    MAX_TOTAL_EXPOSURE_PCT,
    RISK_MAX_FUNDING_PCT,
    RISK_MAX_SPREAD_PCT,
    RISK_MIN_DEPTH_USD,
    RISK_PER_TRADE_PCT,
    SL_LIQ_SAFETY_RATIO,
    TRADE_LEVERAGE,
)

logger = logging.getLogger(__name__)

PAUSED_KEY = "paused"
HALTED_KEY = "halted"
HALT_REASON_KEY = "halt_reason"
PEAK_EQUITY_KEY = "peak_equity"


class RiskManager:
    """Decide si se puede abrir una operación, con qué tamaño, y cuándo parar."""

    def __init__(self, client, *, requested_leverage: float = TRADE_LEVERAGE,
                 risk_per_trade_pct: float = RISK_PER_TRADE_PCT,
                 max_open_positions: int = MAX_OPEN_POSITIONS,
                 max_total_exposure_pct: float = MAX_TOTAL_EXPOSURE_PCT,
                 max_direction_exposure_pct: float = MAX_DIRECTION_EXPOSURE_PCT,
                 max_leverage: float = MAX_LEVERAGE,
                 max_daily_loss_pct: float = MAX_DAILY_LOSS_PCT,
                 max_drawdown_pct: float = MAX_DRAWDOWN_PCT,
                 sl_liq_safety_ratio: float = SL_LIQ_SAFETY_RATIO,
                 min_depth_usd: float = RISK_MIN_DEPTH_USD,
                 max_spread_pct: float = RISK_MAX_SPREAD_PCT,
                 max_funding_pct: float = RISK_MAX_FUNDING_PCT,
                 notifier=None):
        self.client = client
        self.requested_leverage = float(requested_leverage)
        self.risk_per_trade_pct = float(risk_per_trade_pct)
        self.max_open_positions = int(max_open_positions)
        self.max_total_exposure_pct = float(max_total_exposure_pct)
        self.max_direction_exposure_pct = float(max_direction_exposure_pct)
        self.max_leverage = float(max_leverage)
        self.max_daily_loss_pct = float(max_daily_loss_pct)
        self.max_drawdown_pct = float(max_drawdown_pct)
        self.sl_liq_safety_ratio = float(sl_liq_safety_ratio)
        self.min_depth_usd = float(min_depth_usd)
        self.max_spread_pct = float(max_spread_pct)
        self.max_funding_pct = float(max_funding_pct)
        self.notifier = notifier

    # ---------- estado persistente ----------

    def is_paused(self) -> bool:
        return storage.get_risk_state(PAUSED_KEY) == "1"

    def is_halted(self) -> bool:
        return storage.get_risk_state(HALTED_KEY) == "1"

    def pause(self, reason: str = "manual") -> None:
        storage.set_risk_state(PAUSED_KEY, "1")
        storage.log_event("WARNING", "risk_pause", f"Trading en pausa: {reason}")
        self._alert(f"⏸️ [RIESGO] Trading en pausa ({reason}). No se abrirán posiciones nuevas; "
                    f"las abiertas siguen protegidas por su SL/TP.")

    def resume(self) -> None:
        was_halted = self.is_halted()
        reason = storage.get_risk_state(HALT_REASON_KEY, "")
        storage.set_risk_state(PAUSED_KEY, "0")
        storage.set_risk_state(HALTED_KEY, "0")
        storage.set_risk_state(HALT_REASON_KEY, "")
        storage.log_event("WARNING", "risk_resume",
                           f"Trading reanudado (kill switch levantado: {was_halted}; "
                           f"motivo previo: {reason or 'n/a'})")
        aviso = (" ⚠️ El kill switch estaba ACTIVO: se levanta solo por esta confirmación "
                 "manual.") if was_halted else ""
        self._alert(f"▶️ [RIESGO] Trading reanudado.{aviso}")

    def halt(self, reason: str) -> None:
        if self.is_halted():
            return
        storage.set_risk_state(HALTED_KEY, "1")
        storage.set_risk_state(HALT_REASON_KEY, reason)
        storage.log_event("CRITICAL", "risk_halt", f"KILL SWITCH: {reason}")
        self._alert(f"🛑 [RIESGO] KILL SWITCH ACTIVADO: {reason}. "
                    f"No se abrirán posiciones nuevas. Las abiertas mantienen su SL/TP. "
                    f"Reanudar manualmente con /resume (solo si lo decides tú).")

    def _alert(self, text: str) -> None:
        if not self.notifier:
            return
        try:
            self.notifier(text)
        except Exception as e:
            logger.warning("Aviso de riesgo no enviado: %s", type(e).__name__)

    # ---------- equity y apalancamiento ----------

    def equity(self):
        """Equity USDT de la cuenta (total; si no, free+used). None si no es fiable."""
        try:
            balance = self.client.fetch_balance()
        except Exception as e:
            storage.log_event("WARNING", "risk_equity", f"fetch_balance falló ({type(e).__name__})")
            return None
        usdt = balance.get("USDT") or {}
        total = usdt.get("total")
        if total is not None:
            try:
                return float(total)
            except (TypeError, ValueError):
                pass
        try:
            free = float(usdt.get("free") or 0)
            used = float(usdt.get("used") or 0)
            return free + used if (free or used) else None
        except (TypeError, ValueError):
            return None

    def effective_leverage(self) -> float:
        """Apalancamiento efectivo: el solicitado, CAPADO por MAX_LEVERAGE."""
        return max(1.0, min(self.requested_leverage, self.max_leverage))

    # ---------- monitorización periódica (kill switches) ----------

    def monitor(self, equity: float = None) -> bool:
        """Actualiza el pico de equity y evalúa los kill switches. Devuelve True si
        hay trading parado (pausa o halt). Un fallo de datos NO detona el halt:
        sin equity fiable solo se loguea (conservador pero no paralizante)."""
        equity = self.equity() if equity is None else equity
        if equity is None or equity <= 0:
            storage.log_event("WARNING", "risk_monitor", "sin equity fiable; kill switches no evaluados")
            return self.is_paused() or self.is_halted()
        peak = float(storage.get_risk_state(PEAK_EQUITY_KEY, 0) or 0)
        if equity > peak:
            peak = equity
            storage.set_risk_state(PEAK_EQUITY_KEY, peak)
        if not self.is_halted():
            if self.max_daily_loss_pct > 0:
                daily, trades = storage.realized_pnl_since(storage.utc_day_start())
                limite = equity * self.max_daily_loss_pct / 100.0
                if trades and daily <= -limite:
                    self.halt(f"Pérdida diaria {daily:+.2f} USDT ≤ -{limite:.2f} "
                              f"({self.max_daily_loss_pct:g}% del equity, {trades} operaciones)")
            if not self.is_halted() and self.max_drawdown_pct > 0 and peak > 0:
                drawdown = (peak - equity) / peak * 100.0
                if drawdown >= self.max_drawdown_pct:
                    self.halt(f"Drawdown {drawdown:.1f}% ≥ {self.max_drawdown_pct:g}% "
                              f"(equity {equity:.2f}, pico {peak:.2f})")
        return self.is_paused() or self.is_halted()

    # ---------- decisión de apertura ----------

    def check_trade(self, symbol: str, side: str, price: float, sl_price: float,
                    funding=None, depth_usd=None, spread_pct=None):
        """Devuelve (permitido, motivo, cantidad). Cantidad según riesgo fijo,
        capada por exposición disponible y precisión/mínimos del exchange."""
        if self.is_paused():
            return False, "trading en pausa (/pause)", 0.0
        if self.is_halted():
            return False, f"kill switch activo: {storage.get_risk_state(HALT_REASON_KEY, '?')}", 0.0
        equity = self.equity()
        if not equity or equity <= 0:
            return False, "sin equity fiable (fetch_balance)", 0.0
        # Filtros de mercado (datos de la señal; None = el detector ya lo filtró).
        if depth_usd is not None and depth_usd < self.min_depth_usd:
            return False, f"libro fino: ${depth_usd:,.0f} < ${self.min_depth_usd:,.0f}", 0.0
        if spread_pct is not None and spread_pct > self.max_spread_pct:
            return False, f"spread ancho: {spread_pct:.2f}% > {self.max_spread_pct:g}%", 0.0
        if side == "long" and funding is not None and funding * 100.0 > self.max_funding_pct:
            return False, f"funding adverso: {funding * 100:.3f}% > {self.max_funding_pct:g}%", 0.0
        # SL holgado antes de la liquidación aproximada (1/apalancamiento efectivo).
        leverage = self.effective_leverage()
        sl_distance_pct = abs(price - sl_price) / price * 100.0
        max_sl_distance = self.sl_liq_safety_ratio * (100.0 / leverage)
        if sl_distance_pct > max_sl_distance:
            return False, (f"SL a {sl_distance_pct:.1f}% demasiado cerca de la liquidación "
                           f"(apalancamiento {leverage:g}x: máximo {max_sl_distance:.1f}%)"), 0.0
        # Límite de posiciones abiertas.
        open_positions = storage.open_positions()
        if len(open_positions) >= self.max_open_positions:
            return False, f"máximo de posiciones alcanzado ({self.max_open_positions})", 0.0
        # Caps de exposición total y por dirección.
        total_notional = sum(p["amount"] * p["entry_price"] for p in open_positions)
        long_notional = sum(p["amount"] * p["entry_price"] for p in open_positions if p["side"] == "long")
        headroom = min(equity * self.max_total_exposure_pct / 100.0 - total_notional,
                       equity * self.max_direction_exposure_pct / 100.0
                       - (long_notional if side == "long" else 0.0))
        if headroom <= 0:
            return False, "exposición máxima alcanzada", 0.0
        # Sizing por riesgo fijo según la distancia al SL.
        per_unit_risk = abs(price - sl_price)
        if per_unit_risk <= 0:
            return False, "SL igual al precio de entrada", 0.0
        risk_amount = equity * self.risk_per_trade_pct / 100.0
        qty = min(risk_amount / per_unit_risk, headroom / price)
        qty = self._round_amount(symbol, qty)
        if qty <= 0:
            return False, "tamaño por debajo del mínimo del exchange", 0.0
        notional = qty * price
        min_cost = self._min_cost(symbol)
        if min_cost and notional < min_cost:
            return False, f"nocional {notional:.2f} < mínimo del exchange ({min_cost:.2f})", 0.0
        base = symbol.split("/")[0]
        return True, (f"OK: {qty:g} {base} · riesgo {risk_amount:.2f} USDT · "
                      f"nocional {notional:.2f} USDT · apalancamiento {leverage:g}x"), qty

    def _round_amount(self, symbol: str, amount: float) -> float:
        try:
            return float(self.client.amount_to_precision(symbol, amount))
        except Exception:
            return round(amount, 8)

    def _min_cost(self, symbol: str):
        try:
            market = self.client.market(symbol) or {}
            value = ((market.get("limits") or {}).get("cost") or {}).get("min")
            return float(value) if value else None
        except Exception:
            return None
