# Backtest honesto — futuros perpetuos de BingX (FASE 3)

- **Fecha de ejecución**: 2026-12-29 23:06 UTC
- **Equity inicial**: 10,000 USDT · riesgo por operación 0.5% (según distancia al SL) · SL 5.0% / TP 10.0%
- **Costes**: comisión taker 0.05% por lado (**sin verificar** contra docs oficiales; a validar en VST, FASE 6), slippage 5 bps por lado, funding cada 8h (costo constante 0.01%/8h (histórico no disponible en la API pública))
- **Símbolos** (explícitos (BACKTEST_SYMBOLS/--symbols); 2026-12-29 23:06 UTC): 1000PEPE/USDT:USDT, AAVE/USDT:USDT, BNB/USDT:USDT, BTC/USDT:USDT, DOGE/USDT:USDT, ETH/USDT:USDT, HYPE/USDT:USDT, INJ/USDT:USDT, LINK/USDT:USDT, MAGMA/USDT:USDT, NEAR/USDT:USDT, SOL/USDT:USDT, STRK/USDT:USDT, XRP/USDT:USDT, ZEC/USDT:USDT
- **Estrategia**: PUMP — detección de pumps (solo LONG)
- **Ejecución**: entrada en el open de la vela siguiente a la señal; SL y TP fijos del bot; si SL y TP caen en la misma vela, cuenta SL; gaps al open. Caps de posiciones/exposición como en vivo.
- **Regímenes** (clasificación exógena por BTC: SMA30d + pendiente; sin mirar resultados de la estrategia): bear 2026-11-17→2026-12-15

## Resumen global (rango completo)

| Segmento | Trades | Neto | Neto % | Expect. R | PF | Max DD % | Sharpe | Win % |
|---|---|---|---|---|---|---|---|---|
| Full periodo | 67 | +283.75 | +2.84% | +0.089 | 1.13 | 5.9 | 1.18 | 37.3% |
| In-sample (primer 70%) | 39 | -216.44 | -2.16% | -0.107 | 0.84 | 5.4 | -0.98 | 30.8% |
| Out-of-sample (último 30%) | 28 | +500.19 | +5.00% | +0.362 | 1.64 | 0.6 | 9.20 | 46.4% |

## Por régimen (ventanas aisladas; el equity se reinicia en cada una)

| Segmento | Trades | Neto | Neto % | Expect. R | PF | Max DD % | Sharpe | Win % |
|---|---|---|---|---|---|---|---|---|
| bear (full) | 39 | -216.44 | -2.16% | -0.107 | 0.84 | 5.4 | -1.00 | 30.8% |
| bear · IS | 37 | -114.98 | -1.15% | -0.058 | 0.91 | 4.0 | -0.25 | 32.4% |
| bear · OOS | 2 | -101.45 | -1.01% | -1.029 | — | 1.0 | -7.22 | 0.0% |

## Desglose por símbolo (trades del full periodo)

| Segmento | Trades | Neto | Neto % | Expect. R | PF | Max DD % | Sharpe | Win % |
|---|---|---|---|---|---|---|---|---|
| ETH/USDT:USDT | 1 | -50.76 | -0.51% | -1.031 | — | — | — | 0.0% |
| MAGMA/USDT:USDT | 26 | +306.45 | +3.06% | +0.239 | 1.39 | — | — | 42.3% |
| SOL/USDT:USDT | 1 | -50.76 | -0.51% | -1.031 | — | — | — | 0.0% |
| STRK/USDT:USDT | 33 | -58.69 | -0.59% | -0.030 | 0.95 | — | — | 33.3% |
| ZEC/USDT:USDT | 6 | +137.51 | +1.38% | +0.468 | 1.90 | — | — | 50.0% |

## Desglose por mes (UTC)

| Segmento | Trades | Neto | Neto % | Expect. R | PF | Max DD % | Sharpe | Win % |
|---|---|---|---|---|---|---|---|---|
| 2026-11 | 6 | -305.93 | -3.06% | -1.030 | — | — | — | 0.0% |
| 2026-12 | 61 | +589.68 | +5.90% | +0.199 | 1.31 | — | — | 41.0% |

## Long/short

Todas las operaciones son LONG (estrategia de pumps: solo detecta subidas).

## Monte Carlo del drawdown (remuestreo de múltiplos R)

- Simulaciones: 2000 (semilla 42)
- Max drawdown mediano: **5.0%** · p95: **9.7%**
- Probabilidad de drawdown > 20%: **0.0%**
- Probabilidad de terminar en pérdidas: **35.6%**

## Veredicto honesto (mínimos FASE 4: PF ≥ 1.3, max DD ≤ 20%, ≥ 200 trades, expectativa > 0)

**NO SE CUMPLEN los mínimos en out-of-sample.** Motivos: 28 trades < 200.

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
