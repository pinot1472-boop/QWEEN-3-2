"""Configuración validada al arrancar con pydantic-settings (FASE 5).

Todo se lee del archivo .env o de variables de entorno. La clase `Settings`
valida TIPOS, RANGOS y REGLAS CRUZADAS en el import: una configuración inviable
hace fallar el arranque con un error claro en vez de comportarse de forma
silenciosa o reventar a mitad de una operación.

Seguridad (regla 5 del encargo): las claves van SOLO por variable de entorno;
nunca en el código, logs ni commits. Los campos sensibles se enmascaran en
`repr`/`str` y `hide_input_in_errors` evita que los errores de validación ecoen
sus valores.

Compatibilidad: tras validar, se derivan constantes de módulo (MAYÚSCULAS) de la
instancia `settings`, de modo que todos los `from config import MIN_SCORE`
existentes siguen funcionando sin cambios.
"""
import os
from typing import List

from dotenv import load_dotenv
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

load_dotenv()

# Campos que NUNCA deben aparecer en logs ni en repr (regla 5).
_SENSITIVE = frozenset({
    "telegram_bot_token", "bingx_api_key", "bingx_api_secret",
    "coingecko_api_key", "dashboard_password",
})


class Settings(BaseSettings):
    """Configuración validada. Un valor fuera de rango o una regla cruzada
    incumplida lanza pydantic.ValidationError al instanciarse (al arrancar)."""

    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", case_sensitive=False,
        hide_input_in_errors=True,
    )

    # --- Avisos / exchanges ---
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    coingecko_api_key: str = ""  # opcional, solo para mostrar market cap
    exchanges: str = "mexc,bingx"

    # --- Qué monedas se analizan ---
    scan_interval_seconds: float = Field(120.0, ge=10)
    min_change_24h: float = 15.0
    min_change_short: float = 5.0        # arrancada en pocos minutos
    short_window_minutes: float = 10.0
    min_volume_usd: float = 1_000_000.0
    max_candidates: int = Field(25, ge=1)

    # --- Cuándo es un pump confirmado o una trampa ---
    # FASE 4 (2026-12-29): 60 -> 55. Zona estable 52-57 en el backtest de 45 días
    # sobre 15 símbolos (E0-E11 en EXPERIMENTOS.md); NO es el pico del optimizador
    # (57 daba más neto in-sample). PROVISIONAL: sin validar out-of-sample hasta
    # tener >=6 meses de datos (decisión explícita del usuario).
    min_score: float = Field(55.0, ge=0, le=100)
    min_rvol: float = Field(3.0, gt=0)
    min_depth_usd: float = 20_000.0
    max_spread_pct: float = 0.8
    max_drop_from_high_pct: float = 12.0
    futures_spot_ratio: float = 10.0  # volumen futuros / spot a partir del cual se avisa

    # --- Seguridad on-chain (DexScreener + GoPlus). Solo tokens EVM existentes ---
    onchain_enabled: bool = True
    dex_price_tolerance_pct: float = 25.0  # el precio DEX debe parecerse al del exchange
    min_trust_score: float = 30.0          # por debajo es TRAMPA (0 = desactivado)
    max_tax_pct: float = 20.0              # impuesto de venta a partir del cual es TRAMPA
    min_dex_liquidity_usd: float = 50_000.0
    min_liq_mc_ratio_pct: float = 1.0
    max_token_age_days: float = 3.0

    # --- Avisos ---
    alert_traps: bool = False
    cooldown_hours: float = Field(6.0, ge=0)
    realert_gain_pct: float = 15.0
    summary_hours: float = Field(4.0, ge=0)

    # --- Medición de resultados ---
    take_profit_pct: float = Field(10.0, gt=0, le=500)
    stop_loss_pct: float = Field(5.0, gt=0, le=100)
    log_level: str = "INFO"

    # --- Observabilidad (FASE 5) ---
    # "text" = legible en local; "json" = logs estructurados (recomendado Railway).
    log_format: str = "text"
    heartbeat_interval_seconds: float = Field(300.0, ge=0)   # 0 = desactivado
    heartbeat_telegram_hours: float = Field(0.0, ge=0)       # 0 = solo log, sin aviso
    error_alert_cooldown_seconds: float = Field(900.0, ge=0)  # throttle por origen

    # --- Trading en futuros perpetuos de BingX (FASES 1 en adelante) ---
    # Seguridad por defecto: DRY_RUN=true NUNCA envía órdenes reales (usa un exchange
    # simulado con precios públicos reales de BingX). ENABLE_TRADING=false deja el bot
    # solo en modo detección/avisos. Con DRY_RUN=false hacen falta claves (validado
    # abajo): no hay fallback silencioso a simulado.
    dry_run: bool = True
    enable_trading: bool = False
    # Claves: SOLO por variable de entorno. Nunca en el código, logs ni commits.
    bingx_api_key: str = ""
    bingx_api_secret: str = ""
    bingx_vst: bool = False  # True = entorno demo VST de BingX (open-api-vst)
    trade_notional_usd: float = Field(25.0, gt=0)
    trade_leverage: float = Field(3.0, gt=0, le=125)
    order_poll_timeout_seconds: float = Field(15.0, gt=0)
    order_poll_interval_seconds: float = Field(0.5, gt=0)
    reconcile_interval_seconds: float = Field(60.0, gt=0)
    sl_verify_tolerance_pct: float = Field(0.75, gt=0)
    rate_limit_min_interval: float = Field(0.25, ge=0)
    client_order_prefix: str = "qb"

    # --- Gestión de riesgo (FASE 2) ---
    # Riesgo fijo por operación: % de la cuenta arriesgado según la distancia al SL.
    risk_per_trade_pct: float = Field(0.5, gt=0, le=5)
    max_open_positions: int = Field(3, ge=1, le=50)
    max_total_exposure_pct: float = Field(100.0, ge=0)
    max_direction_exposure_pct: float = Field(100.0, ge=0)
    max_leverage: float = Field(3.0, gt=0, le=125)
    # Kill switches (0 = desactivado). La pérdida diaria usa el PnL realizado del día
    # (UTC) contra el equity actual; el drawdown contra el pico de equity persistido.
    max_daily_loss_pct: float = Field(3.0, ge=0)
    max_drawdown_pct: float = Field(15.0, ge=0)
    # El SL debe caber holgado antes de la liquidación: distancia_SL <= ratio*(100/apal).
    sl_liq_safety_ratio: float = Field(0.8, gt=0, le=1)
    # Filtros de mercado antes de abrir (datos de la señal: libro del mercado principal).
    risk_min_depth_usd: float = 20_000.0
    risk_max_spread_pct: float = 0.8
    risk_max_funding_pct: float = 0.1
    # Comandos de Telegram. Solo el chat ID configurado; los demás chats se ignoran.
    telegram_commands: bool = True
    close_all_confirm_window_seconds: float = Field(60.0, ge=0)

    # --- Backtest honesto (FASE 3) ---
    # Costes modelados; taker/maker de BingX NO verificados contra docs oficiales
    # todavía (regla 2): valores conservadores, a verificar en VST (FASE 6).
    backtest_taker_fee_pct: float = Field(0.05, ge=0)
    backtest_maker_fee_pct: float = Field(0.02, ge=0)
    backtest_slippage_bps: float = Field(5.0, ge=0)
    backtest_funding_fallback_pct: float = Field(0.01, ge=0)
    backtest_equity_start: float = Field(10_000.0, gt=0)
    backtest_days_per_regime: int = Field(90, ge=1)
    backtest_min_regime_days: int = Field(45, ge=1)
    backtest_top_symbols: int = Field(5, ge=1)
    backtest_symbols: str = ""  # vacío = selección a priori por volumen 24h
    backtest_monte_carlo_n: int = Field(2000, ge=0)
    backtest_seed: int = 42
    backtest_walk_forward_window_days: int = Field(60, ge=1)
    backtest_walk_forward_step_days: int = Field(30, ge=1)

    # --- Dashboard web / infra (Railway pone PORT automáticamente) ---
    enable_dashboard: bool = True
    host: str = "0.0.0.0"
    port: int = Field(8080, ge=1, le=65535)
    dashboard_user: str = "admin"
    dashboard_password: str = ""  # vacío = sin contraseña
    dashboard_rows: int = Field(100, ge=1)
    db_path: str = ""
    railway_volume_mount_path: str = ""

    @field_validator("log_format")
    @classmethod
    def _validate_log_format(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in ("text", "json"):
            raise ValueError("LOG_FORMAT debe ser 'text' o 'json'")
        return v

    @field_validator("exchanges")
    @classmethod
    def _validate_exchanges(cls, v: str) -> str:
        names = [e.strip() for e in v.split(",") if e.strip()]
        if not names:
            raise ValueError("EXCHANGES no puede quedar vacío")
        unknown = sorted(set(names) - {"mexc", "bingx"})
        if unknown:
            raise ValueError(f"EXCHANGES desconocidos: {unknown} (soportados: mexc, bingx)")
        return ",".join(names)

    @model_validator(mode="before")
    @classmethod
    def _accept_si_variants(cls, values):
        # El helper antiguo aceptaba "si"/"sí" como true; pydantic no los conoce.
        if isinstance(values, dict):
            for key, val in values.items():
                if isinstance(val, str) and val.strip().lower() in ("si", "sí"):
                    values[key] = "true"
        return values

    @model_validator(mode="after")
    def _trading_safety(self):
        # Regla cruzada: trading real sin claves es imposible -> fallar AL ARRANCAR
        # (execution.build_client lo revisa también, como defensa en profundidad).
        if self.enable_trading and not self.dry_run:
            if not self.bingx_api_key.strip() or not self.bingx_api_secret.strip():
                raise ValueError(
                    "ENABLE_TRADING=true con DRY_RUN=false requiere BINGX_API_KEY y "
                    "BINGX_API_SECRET (solo por variable de entorno; nunca en el código)")
        return self

    def __repr__(self) -> str:
        masked = {name: ("***" if name in _SENSITIVE and getattr(self, name)
                         else getattr(self, name))
                  for name in type(self).model_fields}
        return f"Settings({masked})"

    __str__ = __repr__


# Instanciación = validación al arrancar. Una config inviable aborta aquí con un
# error claro de pydantic (sin ecoar valores sensibles: hide_input_in_errors=True).
settings = Settings()

# Constantes de módulo derivadas de la instancia validada (compatibilidad con los
# `from config import X` existentes en todo el código).
for _name, _value in settings.model_dump().items():
    globals()[_name.upper()] = _value

EXCHANGES: List[str] = [e.strip() for e in settings.exchanges.split(",") if e.strip()]

# Base de datos: en Railway se guarda en el volumen si existe (si no, se pierde en
# cada despliegue). DB_PATH explícito tiene prioridad.
_volume = settings.railway_volume_mount_path
DB_PATH = settings.db_path or (os.path.join(_volume, "bot_history.db") if _volume else "bot_history.db")
