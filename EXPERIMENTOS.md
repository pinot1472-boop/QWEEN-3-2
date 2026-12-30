# EXPERIMENTOS — FASE 4: mejorar la ventaja

Protocolo (reglas del encargo):
- Hipótesis de una en una. Cada experimento se registra aquí, incluido lo que falla.
- Un cambio se acepta solo si mejora out-of-sample. **ESTADO ACTUAL: el histórico
  público de BingX (~45 días de 5m) hace imposible validar out-of-sample.** El
  usuario eligió explícitamente relajar la señal ahora, sabiendo que los cambios
  quedan SIN VALIDAR hasta disponer de ≥6 meses de datos (ver PROGRESO.md, Fase 3).
- Por tanto, todo lo de este documento es evidencia IN-SAMPLE provisional. Ninguna
  relajación aplica dinero real; el bot sigue en DRY_RUN=true.
- Backtest: `backtest.py` (motor honesto, costes, SL>TP, no-lookahead) sobre datos
  cacheados en `backtest_cache.db`. Runners de experimentos: `experiments.py`.
- Criterio de aceptación provisional (muestra diminuta): más trades sin colapso
  claro del PnL neto y de la expectativa en R; pocos parámetros, zonas estables.

## Universo (selección a priori, sin mirar resultados)

- Criterio: top 15 perpetuos USDT de BingX por volumen 24h (excluidas stables Y
  activos tokenizados de mercados tradicionales con prefijo `NC*` — oro/plata/
  Nasdaq/EUR sintéticos: no son cripto y la lógica de pump no aplica; decisión
  documentada ANTES de ver ningún resultado), 2026-12-29 21:4x UTC.
- Lista final (volumen 24h en USD al seleccionarlos):
  1. BTC/USDT:USDT 920,452,579 · 2. ETH/USDT:USDT 306,943,797 ·
  3. ZEC/USDT:USDT 125,724,856 · 4. SOL/USDT:USDT 117,970,026 ·
  5. MAGMA/USDT:USDT 77,979,439 · 6. HYPE/USDT:USDT 52,738,796 ·
  7. XRP/USDT:USDT 37,225,378 · 8. STRK/USDT:USDT 36,533,513 ·
  9. NEAR/USDT:USDT 25,459,586 · 10. BNB/USDT:USDT 24,726,908 ·
  11. INJ/USDT:USDT 24,538,943 · 12. 1000PEPE/USDT:USDT 23,685,909 ·
  13. LINK/USDT:USDT 21,534,050 · 14. DOGE/USDT:USDT 21,222,757 ·
  15. AAVE/USDT:USDT 20,972,703
- Nota: `select_symbols` de `backtest.py` NO excluye `NC*` (criterio genérico);
  para estos experimentos se pasa la lista explícita vía `--symbols`.

## Registro de experimentos

Formato: hipótesis / cambio / resultado real / decisión. Todos sobre la MISMA
ventana cacheada (~42 días operables tras warmup, 15 símbolos, runner
`experiments.py`, semilla fija, datos offline del caché). Fecha: 2026-12-29.

**Advertencia general (regla 10):** 12 experimentos con ~42 días de datos y
59-74 trades son una muestra diminuta. Las diferencias entre experimentos son
en su mayoría ruido; NADA de esto está validado out-of-sample (la columna "OOS"
es el último 30 % de la MISMA ventana, no una validación independiente). El
usuario eligió explícitamente relajar la señal sabiendo esto.

| # | Hipótesis | Cambio | Trades | Neto % | Expect. R | PF | Max DD % | OOS neto % | Decisión |
|---|---|---|---|---|---|---|---|---|---|
| E0 | baseline | (ninguno) | 59 | +0.94 | +0.037 | 1.048 | 4.5 | +3.01 | referencia |
| E1 | score más bajo | MIN_SCORE 60→55 | 67 | +2.83 | +0.089 | 1.130 | 5.9 | +5.00 | mejora |
| E2 | score aún más bajo | MIN_SCORE 60→50 | 74 | +2.15 | +0.063 | 1.087 | 7.0 | +3.90 | mejora pero DD mayor y neto menor que E1/E9/E10 |
| E3 | rvol más bajo | MIN_RVOL 3→2.5 | 59 | +0.94 | +0.037 | 1.048 | 4.5 | +3.01 | IDÉNTICO al baseline: no aporta (el score ya integra rvol) |
| E4 | rvol aún más bajo | MIN_RVOL 3→2 | 59 | +0.94 | +0.037 | 1.048 | 4.5 | +3.01 | IDÉNTICO: no aporta |
| E5 | cambio corto más laxo | MIN_CHANGE_SHORT 5→4 | 60 | +0.41 | +0.019 | 1.021 | 4.5 | +3.00 | EMPEORA: rechazar |
| E6 | cambio corto aún más laxo | MIN_CHANGE_SHORT 5→3 | 64 | -1.66 | -0.047 | 0.924 | 5.0 | +2.43 | EMPEORA (neto negativo): rechazar |
| E7 | cambio 24h más laxo | MIN_CHANGE_24H 15→12 | 62 | -0.63 | -0.015 | 0.970 | 4.5 | +2.46 | EMPEORA (neto negativo): rechazar |
| E8 | cambio 24h aún más laxo | MIN_CHANGE_24H 15→10 | 62 | -0.63 | -0.015 | 0.970 | 4.5 | +2.46 | EMPEORA: rechazar |
| E9 | zona estable baja | MIN_SCORE 60→52 | 69 | +3.29 | +0.100 | 1.146 | 6.5 | +4.51 | mejora; zona 52-57 estable |
| E10 | pico del optimizador | MIN_SCORE 60→57 | 64 | +4.44 | +0.141 | 1.217 | 5.4 | +5.59 | el mejor in-sample, pero es el PICO: la regla pide zona estable, no pico → NO se elige |
| E11 | combinación score+rvol | MIN_SCORE 55 + MIN_RVOL 2.5 | 67 | +2.83 | +0.089 | 1.130 | 5.9 | +5.00 | IDÉNTICO a E1: rvol no aporta nada |

Nº total de pruebas ejecutadas: 12 (más las 2 corridas de la rejilla, la misma
configuración; los números de la tabla son de la segunda corrida, idénticos en
E0-E8 a la primera).

## Decisión adoptada (PROVISIONAL, sin validar)

- **MIN_SCORE 60 → 55** (config.py y .env.example). Criterio: zona estable
  52-57 (E1/E9/E10 todos positivos y similares entre sí), evitando el pico del
  optimizador (57, que dio +4.44 % in-sample pero es exactamente el sobreajuste
  que las reglas prohíben). Más trades (59→67) con mejor expectativa que el
  baseline en esta ventana diminuta.
- **MIN_RVOL se queda en 3**: relajarlo no cambia nada (E3/E4/E11 idénticos).
- **MIN_CHANGE_SHORT y MIN_CHANGE_24H se quedan** (5 y 15): relajarlos empeora
  el neto (E5-E8).
- SL/TP (5 %/10 %), costes y caps de riesgo: SIN cambios en esta fase.

## Qué NO se puede concluir (honestidad)

- Con 59-74 trades en 42 días, la diferencia E0 (+0.94 %) vs E1 (+2.83 %) no es
  estadísticamente significativa. La relajación se adopta por la decisión
  explícita del usuario ("más trades, menos estricta"), NO por evidencia robusta.
- El veredicto de la Fase 3 sigue en pie: **no hay ventaja demostrada**. Los
  mínimos de la Fase 4 (PF ≥ 1.3, DD ≤ 20 %, ≥ 200 trades, expectativa > 0)
  NO se cumplen: PF ~1.1, 67 trades.
- Al pasar a MIN_SCORE=55 el bot en vivo (DRY_RUN) avisará/operará más veces;
  sigue sin dinero real.
- Pendiente: re-ejecutar esta rejilla cuando haya ≥6 meses de velas 5m y
  comparar contra una validación out-of-sample real (ventanas temporales
  independientes, no el split 70/30 de la misma ventana).

---

## E12 — Estrategia LSR (Liquidity Sweep Reversal, port del Pine V6) — 2026-12-29

- **Hipótesis**: el port fiel del Pine "Liquidity Sweep Reversal PRO V6"
  (© ReubenMiles, MPL-2.0) a Python (`lsr_strategy.py`: pivotes con retardo
  swing=8, sweeps BSL/SSL, confirmación engulfing/rechazo, cooldown 5, filtros
  off como el Pine) supera a la estrategia PUMP en la misma ventana.
- **Cambio**: modo `--strategy lsr` en `backtest.py` (motor extendido a SHORT:
  entrada al open+slippage, SL arriba / TP abajo, funding a favor del short,
  mark-to-market direccional; 15 tests offline). MISMA ventana, mismos
  símbolos (los 15 de arriba), mismos costes y caps. Informe:
  `BACKTEST_REPORT_LSR.md`.
- **Resultado real (salida de `--summary-json`, funding fallback 0.01 %/8h)**:

  | | Trades | Neto % | Expect. R | PF | Max DD % | Win % |
  |---|---|---|---|---|---|---|
  | PUMP (full) | 67 | +2.84 | +0.089 | 1.130 | 5.9 | 37.3 |
  | PUMP (IS 70 %) | 39 | −2.16 | −0.107 | 0.845 | 5.4 | 30.8 |
  | PUMP (OOS 30 %) | 28 | +5.00 | +0.362 | 1.635 | 0.6 | 46.4 |
  | **LSR (full)** | 59 | **+2.08** | **+0.077** | **1.114** | 6.6 | 37.3 |
  | **LSR (IS 70 %)** | 48 | **−3.75** | −0.155 | 0.782 | 6.6 | 29.2 |
  | **LSR (OOS 30 %)** | 11 | +5.83 | +1.087 | 6.509 | 0.2 | 72.7 |

  2716 señales LSR crudas en 15 símbolos → solo 59 operaciones ejecutadas
  (caps de 3 posiciones y exposición del 100 %).
- **Decisión: NO adoptar.** LSR no mejora a PUMP en esta ventana (neto menor,
  expectativa menor, drawdown mayor y IS peor). El OOS de LSR (+5.83 %, PF 6.5)
  son **11 trades**: ruido puro, y con el mismo sesgo de selección que ya
  documenta esta sección. Ninguna de las dos cumple los mínimos (≥200 trades
  OOS). La estrategia LSR queda disponible SOLO para backtest
  (`--strategy lsr`); NO se integra en vivo (shorts en execution/risk) porque
  las reglas 7 y 10 lo prohíben sin ventaja demostrada.
- Nº total de pruebas ejecutadas: 13 (E0-E11 + E12).