# Backtest honesto — futuros perpetuos de BingX (FASE 3)

- **Fecha de ejecución**: 2026-12-29 23:07 UTC
- **Equity inicial**: 10,000 USDT · riesgo por operación 0.5% (según distancia al SL) · SL 5.0% / TP 10.0%
- **Costes**: comisión taker 0.05% por lado (**sin verificar** contra docs oficiales; a validar en VST, FASE 6), slippage 5 bps por lado, funding cada 8h (costo constante 0.01%/8h (histórico no disponible en la API pública))
- **Símbolos** (explícitos (BACKTEST_SYMBOLS/--symbols); 2026-12-29 23:07 UTC): 1000PEPE/USDT:USDT, AAVE/USDT:USDT, BNB/USDT:USDT, BTC/USDT:USDT, DOGE/USDT:USDT, ETH/USDT:USDT, HYPE/USDT:USDT, INJ/USDT:USDT, LINK/USDT:USDT, MAGMA/USDT:USDT, NEAR/USDT:USDT, SOL/USDT:USDT, STRK/USDT:USDT, XRP/USDT:USDT, ZEC/USDT:USDT
- **Estrategia**: LSR — Liquidity Sweep Reversal (port del Pine V6; swing=8, confirmación='Engulfing or Rejection', cooldown=5 velas, LONG+SHORT)
- **Ejecución**: entrada en el open de la vela siguiente a la señal; SL y TP fijos del bot; si SL y TP caen en la misma vela, cuenta SL; gaps al open. Caps de posiciones/exposición como en vivo.
- **Regímenes** (clasificación exógena por BTC: SMA30d + pendiente; sin mirar resultados de la estrategia): bear 2026-11-17→2026-12-15

## Resumen global (rango completo)

| Segmento | Trades | Neto | Neto % | Expect. R | PF | Max DD % | Sharpe | Win % |
|---|---|---|---|---|---|---|---|---|
| Full periodo | 59 | +207.93 | +2.08% | +0.077 | 1.11 | 6.6 | 1.34 | 37.3% |
| In-sample (primer 70%) | 48 | -374.76 | -3.75% | -0.155 | 0.78 | 6.6 | -3.12 | 29.2% |
| Out-of-sample (último 30%) | 11 | +582.68 | +5.83% | +1.087 | 6.51 | 0.2 | 13.97 | 72.7% |

## Por régimen (ventanas aisladas; el equity se reinicia en cada una)

| Segmento | Trades | Neto | Neto % | Expect. R | PF | Max DD % | Sharpe | Win % |
|---|---|---|---|---|---|---|---|---|
| bear (full) | 49 | -393.26 | -3.93% | -0.159 | 0.77 | 6.6 | -3.60 | 28.6% |
| bear · IS | 41 | -461.13 | -4.61% | -0.225 | 0.70 | 5.8 | -6.10 | 26.8% |
| bear · OOS | 8 | +67.87 | +0.68% | +0.181 | 1.38 | 0.3 | 8.83 | 37.5% |

## Desglose por símbolo (trades del full periodo)

| Segmento | Trades | Neto | Neto % | Expect. R | PF | Max DD % | Sharpe | Win % |
|---|---|---|---|---|---|---|---|---|
| 1000PEPE/USDT:USDT | 4 | -153.02 | -1.53% | -0.786 | — | — | — | 0.0% |
| AAVE/USDT:USDT | 6 | -154.98 | -1.55% | -0.538 | 0.39 | — | — | 16.7% |
| BNB/USDT:USDT | 7 | +174.30 | +1.74% | +0.520 | 2.14 | — | — | 57.1% |
| BTC/USDT:USDT | 6 | +132.18 | +1.32% | +0.463 | 1.85 | — | — | 50.0% |
| DOGE/USDT:USDT | 2 | +199.60 | +2.00% | +1.991 | ∞ | — | — | 100.0% |
| ETH/USDT:USDT | 6 | -305.30 | -3.05% | -1.032 | — | — | — | 0.0% |
| HYPE/USDT:USDT | 5 | -105.09 | -1.05% | -0.432 | 0.48 | — | — | 20.0% |
| INJ/USDT:USDT | 3 | -4.70 | -0.05% | -0.035 | 0.95 | — | — | 33.3% |
| LINK/USDT:USDT | 4 | +215.27 | +2.15% | +1.109 | 5.22 | — | — | 75.0% |
| MAGMA/USDT:USDT | 5 | +38.86 | +0.39% | +0.175 | 1.26 | — | — | 40.0% |
| NEAR/USDT:USDT | 1 | -50.74 | -0.51% | -1.049 | — | — | — | 0.0% |
| SOL/USDT:USDT | 2 | +43.19 | +0.43% | +0.478 | 1.86 | — | — | 50.0% |
| STRK/USDT:USDT | 3 | +135.80 | +1.36% | +0.967 | 3.66 | — | — | 66.7% |
| XRP/USDT:USDT | 2 | +45.63 | +0.46% | +0.470 | 1.94 | — | — | 50.0% |
| ZEC/USDT:USDT | 3 | -3.07 | -0.03% | -0.027 | 0.97 | — | — | 33.3% |

## Desglose por mes (UTC)

| Segmento | Trades | Neto | Neto % | Expect. R | PF | Max DD % | Sharpe | Win % |
|---|---|---|---|---|---|---|---|---|
| 2026-11 | 21 | -330.81 | -3.31% | -0.318 | 0.60 | — | — | 23.8% |
| 2026-12 | 38 | +538.74 | +5.39% | +0.295 | 1.54 | — | — | 44.7% |

## Long/short

| Segmento | Trades | Neto | Neto % | Expect. R | PF | Max DD % | Sharpe | Win % |
|---|---|---|---|---|---|---|---|---|
| LONG | 41 | -342.18 | -3.42% | -0.164 | 0.76 | — | — | 29.3% |
| SHORT | 18 | +550.11 | +5.50% | +0.627 | 2.37 | — | — | 55.6% |

## Monte Carlo del drawdown (remuestreo de múltiplos R)

- Simulaciones: 2000 (semilla 42)
- Max drawdown mediano: **4.7%** · p95: **9.1%**
- Probabilidad de drawdown > 20%: **0.0%**
- Probabilidad de terminar en pérdidas: **34.2%**

## Veredicto honesto (mínimos FASE 4: PF ≥ 1.3, max DD ≤ 20%, ≥ 200 trades, expectativa > 0)

**NO SE CUMPLEN los mínimos en out-of-sample.** Motivos: 11 trades < 200.

Decisión: **no procede pasar a real**. La estrategia (tal como está) no tiene ventaja demostrada. Siguiente paso: continuar los experimentos documentados en EXPERIMENTOS.md (cuando haya datos suficientes para validar out-of-sample de verdad) o descartar la señal.

## Limitaciones (leer siempre)

- **Profundidad del histórico (limitación REAL verificada en vivo)**: la API pública de BingX solo sirve ~45 días de velas 5m y ~365 días de 1h (probe del 2026-12-29: `since` anterior a ~45 días devuelve 0 velas). Con esa ventana no es posible acumular ≥200 trades ni clasificar regímenes con SMA30d (requiere ≥62 días). Opciones: proveedor externo de histórico de perpetuos de BingX, o dejar el bot corriendo para acumular velas propias y re-ejecutar este backtest cuando haya ≥6 meses de datos.
- **Sesgo de supervivencia**: los símbolos se eligen por volumen ACTUAL; los delistados/fracasados del pasado no están en la muestra.
- **Puntuación recortada en backtest**: sin libro de órdenes ni confirmación multi-exchange (máx 80/100 frente a 100 en vivo): la señal backtesteada es más estricta que la real; en este aspecto la ventaja estimada es conservadora.
- **Comisiones sin verificar** contra docs oficiales de BingX (regla 2); el slippage es una hipótesis, no una medición.
- **Funding**: costo constante 0.01%/8h (histórico no disponible en la API pública).
- La liquidación no se modela (el SL va holgado por diseño; verificar en VST).
- Ventanas de régimen aisladas: el equity se reinicia; los resultados no son aditivos entre regímenes.
- En el full periodo la exposición combinada multi-símbolo sí se modela (caps de FASE 2); en los desgloses por símbolo, no.
