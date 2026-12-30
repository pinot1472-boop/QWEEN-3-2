# PROGRESO — Bot profesional de futuros perpetuos BingX

Repo: `QWEEN-3-main` (detector de pumps MEXC/BingX → objetivo: bot de trading).
Ramas de trabajo: `fase-0-auditoria` → `fase-1-ejecucion` → `fase-2-riesgo` →
`fase-3-backtest` (la repo no era git; se inicializó el 2026-12-29 con el estado
original en `master`, commit `9bc4fe2`).
Reglas del encargo: ver `.clinerules/reglas.md`. Auditoría: ver `AUDITORIA.md`.

## Estado de fases

| Fase | Estado | Notas |
|---|---|---|
| FASE 0 — Auditoría | **HECHA y OK'd por el usuario** | Doc: `AUDITORIA.md`. Sin cambios de código. |
| FASE 1 — Ejecución a prueba de fallos | **HECHA y OK'd por el usuario** | Detalle abajo. |
| FASE 2 — Riesgo | **HECHA y OK'd por el usuario** | Detalle abajo. |
| FASE 3 — Backtest honesto | **HECHA y OK'd por el usuario** | Ver detalle abajo: veredicto negativo honesto. |
| FASE 4 — Ventaja | **HECHA (parcial), OK'd por el usuario** | Relajación PROVISIONAL de MIN_SCORE 60→55 por decisión explícita del usuario; SIN validar (ver abajo). |
| FASE 5 — Ingeniería | **HECHA y OK'd por el usuario** | Detalle abajo (rama `fase-5-ingenieria`). |
| FASE 6 — Paso a real | **PREPARADA; en espera de datos/tiempo/keys del usuario** | Herramientas y checklists hechos; los gates (validación OOS, VST con claves, paper ≥4 sem.) requieren al usuario. Detalle abajo. |
| EXTRA — Estrategia LSR | **EVALUADA y RECHAZADA (rama `lsr-strategy`)** | Port fiel del Pine "Liquidity Sweep Reversal PRO V6" + motor de backtest con shorts. Backtest honesto E12: NO mejora a PUMP → no se integra en vivo (ver EXPERIMENTOS.md). |

## FASE 6 — Detalle (rama `fase-6-paso-a-real`)

Commits:
1. `feat(paper-compare)`: `paper_compare.py` — lee las posiciones CERRADAS del
   libro del bot (tabla `positions`) y calcula trades/día, PnL neto, win rate,
   PF, expectancy en R, drawdown del realizado, tenencia media y desgloses por
   motivo/símbolo. `--ref-json` compara contra el backtest con heurísticas
   (paper en pérdidas y backtest positivo → 🚨 NO pasar a real; divergencias de
   frecuencia/win rate/expectancy → ⚠️ investigar). 10 tests offline.
   Suite completa: **118 tests OK**, ruff limpio.
2. `docs(checklists)`: `CHECKLISTS.md` (gate de paso a real, despliegue Railway,
   emergencia) + PROGRESO/README.

Salidas reales (2026-12-29):
- `python paper_compare.py --since-days 28` → exit 0: "No hay posiciones
  cerradas todavía…" (la DB aún no tiene trading; honesto y esperado).
- `python -m pytest` → `118 passed`.

Qué NO se puede hacer desde aquí (y por qué, sin maquillaje):
- **Paper-trading ≥4 semanas**: es tiempo calendario. El usuario debe dejar el
  bot en Railway con `ENABLE_TRADING=true` + `DRY_RUN=true` + volumen.
- **Verificación VST con claves privadas**: requiere `BINGX_API_KEY/SECRET` del
  usuario (solo lectura primero: `python main.py --verify-bingx --vst`).
- **Comisiones reales de BingX**: se leen en VST y se actualizan
  `BACKTEST_TAKER/MAKER_FEE_PCT` para re-ejecutar el backtest (gate A.2).
- **Dinero real**: BLOQUEADO hasta que el gate A.1 (validación OOS con ≥200
  trades) esté en verde. Veredicto Fase 3/4: NO se cumple hoy.

Protocolo de paper-trading (cuando el usuario lo arranque):
1. Railway: `ENABLE_TRADING=true`, `DRY_RUN=true`, volumen montado, heartbeat.
2. Semanal: `python paper_compare.py --since-days 7` y mirar logs/Telegram.
3. A las ≥4 semanas: `python paper_compare.py --since-days 28 --ref-json ref.json`
   (ref = métricas del backtest: trades, days, win_rate, expectancy_r).
4. Desviaciones ⚠️/🚨 explicadas antes de tocar el gate A.

## FASE 5 — Detalle (rama `fase-5-ingenieria`)

Commits (uno por cambio lógico):
1. `refactor`: renombrado de módulos a la nomenclatura del encargo
   (database→storage, alerts→notify, exchanges→exchange) + script de migración.
2. `feat(config)`: pydantic-settings. Validación al arrancar (tipos, rangos,
   EXCHANGES conocido, regla cruzada ENABLE_TRADING+DRY_RUN=false sin claves
   falla explícitamente), `repr` con secretos enmascarados, constantes de
   módulo derivadas de la instancia validada (compatibilidad con
   `from config import X` en todo el repo).
3. `feat(observabilidad)`: `logging_setup.py` (JsonFormatter, setup_logging,
   TelegramErrorAlerts con throttle+cola acotada+hilo daemon, Heartbeat
   con stats estructuradas y aviso Telegram opcional). Integrado en main.py:
   logs por LOG_FORMAT (text/json), handler de errores ERROR+, heartbeat
   arranca con el bot y para en el apagado limpio. Nuevas vars: LOG_FORMAT,
   HEARTBEAT_INTERVAL_SECONDS, HEARTBEAT_TELEGRAM_HOURS,
   ERROR_ALERT_COOLDOWN_SECONDS.
4. `chore(ingenieria)`: requirements.txt FIJADO (ccxt==4.5.97, pydantic==2.12.5,
   pydantic-settings==2.13.1, requests/flask/waitress/dotenv fijados),
   pyproject.toml (pytest testpaths + ruff), railway.json (restartPolicyType
   ALWAYS + startCommand), Dockerfile python:3.11-slim (versión probada en
   local), lint limpio (ruff: 62 errores → 0; E741/E731/B905 corregidos a mano,
   B006 ignorado con justificación: patrón de firma del propio ccxt).
5. `docs`: README actualizado (instalación 3.11, pytest/ruff, observabilidad,
   Railway ALWAYS, lista de archivos real) + PROGRESO.md.

Cómo probarlo (salidas reales del 2026-12-29):
- `python -m pytest` → `108 passed in 6.56s` (también con unittest).
- `python -m ruff check .` → `All checks passed!`
- Smoke de observabilidad (JSON + alerta + throttle + heartbeat + sender caído):
  los 5 checks OK (salida JSON real verificada).
- `python main.py --once` → sigue funcionando con la config nueva (2810
  mercados, 5 candidatas, PUMP CLO 72/100).
- Validación config: min_score=150, exchanges=binance, trading real sin claves
  y log_format inválido → rechaza al arrancar; secretos enmascarados en repr.

Riesgos pendientes de Fase 5:
- La imagen Docker NO se ha construido aquí (no hay Docker en este equipo);
  el Dockerfile es 3.11-slim = la versión local probada, pero la primera
  construcción en Railway debe vigilarse.
- railway.json usa restartPolicyType ALWAYS (cambio del original ON_FAILURE):
  el bot se reinicia siempre; si hubiera un fallo de config fatal, Railway
  reintentará en bucle — los logs dirán por qué.
- El heartbeat solo se arranca en modo continuo (no en --once/--stats).

## FASE 4 — Detalle (rama `fase-4-ventaja`)

Contexto: la FASE 3 concluyó que no hay muestra suficiente (histórico 5m de
~45 días). El usuario eligió explícitamente la opción "relajar la señal ahora,
sabiendo que NO podrá validarse out-of-sample hasta tener datos".

Commits (uno por cambio lógico):
1. `fix(backtest)`: classify_regimes tenía LOOKAHEAD (la pendiente de la SMA usaba
   cierres futuros) y un IndexError con >62 días; reescrita sin lookahead (SMA
   atrasada), con foco en la ventana operable y 4 tests nuevos. Además: curvas de
   equity reales por segmento IS/OOS (antes el max DD de segmentos salía 0.0 por
   invento), colisión de nombres is/oos entre el periodo completo y el bucle de
   regímenes (el veredicto usaba los trades del régimen equivocado), y texto del
   veredicto actualizado.
2. `feat(signal)`: MIN_SCORE 60→55 (config.py + .env.example) + EXPERIMENTOS.md
   con el registro completo E0-E11 + experiments.py (runner de la rejilla).
3. `docs`: BACKTEST_REPORT.md regenerado (universo 15 símbolos) + PROGRESO.md.

Resultados de la rejilla (12 hipótesis, 45 días, 15 símbolos, tabla completa en
EXPERIMENTOS.md):
- E0 baseline: 59 trades, +0.94 %, PF 1.048.
- Relajar MIN_SCORE 60→55/52/57 mejora in-sample (E1: 67 trades, +2.83 %, PF 1.13;
  E10@57: +4.44 %, PF 1.217 pero es el PICO del optimizador → NO elegido).
- Relajar MIN_RVOL no aporta NADA (E3/E4/E11 idénticos al baseline).
- Relajar MIN_CHANGE_SHORT/24H EMPEORA (E5-E8, netos negativos) → rechazado.
- Decisión: MIN_SCORE=55 (zona estable 52-57, no el pico). PROVISIONAL.

Informe final con la configuración actual (67 trades, régimen "bear" detectado):
- Full: +2.83 %, PF 1.13, max DD 5.9 %, expectancy +0.089R, win 37.3 %.
- IS (primer 70 %): -2.17 %, PF 0.84. OOS (último 30 %): +5.00 %, PF 1.64,
  pero SOLO 28 trades y con sesgo de selección (los umbrales se eligieron mirando
  esta misma ventana): no es una validación independiente.
- Concentración: MAGMA aporta 26/67 trades y +3.06 %; STRK 33 trades y -0.59 %.
- Monte Carlo: P(terminar en pérdidas) 35.6 %; P(DD>20 %) 0 %.
- Veredicto: NO SE CUMPLEN los mínimos (28 trades OOS < 200). No procede real.

Riesgos pendientes de Fase 4:
- TODO lo de esta fase es in-sample y no significativo estadísticamente (42 días).
- La relajación aumenta la actividad del bot en DRY_RUN (más avisos/órdenes
  simuladas); sigue sin dinero real.
- El régimen "bear" del informe es la racha más larga que intersecta la ventana;
  su OOS son 2 trades (ruido).
- Pendiente real: ≥6 meses de velas 5m (acumulación propia o proveedor externo)
  para re-ejecutar la rejilla con validación out-of-sample de verdad.

Cómo probarlo (salidas reales del 2026-12-29):
- `python experiments.py` → rejilla E0-E11 con tabla comparativa (~3 min, offline).
- `python backtest.py --offline --symbols <15 símbolos> --days-back 45 --days-per-regime 28 --min-regime-days 10` → BACKTEST_REPORT.md + veredicto.
- `python -m unittest test_backtest test_risk test_commands test_execution test_core` → `Ran 108 tests ... OK`.

## FASE 3 — Detalle (rama `fase-3-backtest`)

Commits (uno por cambio lógico):
1. `305fb9b` feat(strategy): señal pura sobre velas CERRADAS (fix C2) en `strategy.py`; `detectors.analyze` delega en ella; params de backtest.
2. `6ea71a9` feat(backtest): motor honesto + caché SQLite + regímenes exógenos + informe + walk-forward.
3. `a296662` test(backtest): 15 tests offline de honestidad (no-lookahead, SL>TP, gaps, costes, caps, métricas).
4. `778dfde` test(core): Database usa base temporal aislada por prueba (orden de importación).
5. `9c1e2a5` fix(backtest): import BACKTEST_DAYS_PER_REGIME/MIN_REGIME_DAYS (NameError en CLI).
6. (final) feat(backtest): limitación de profundidad de histórico documentada en el informe.

Qué quedó implementado de la checklist de Fase 3:
- **Señal aislada en funciones puras** (`strategy.compute_signal`) usada EXACTAMENTE por el vivo (`detectors.analyze`) y por el backtest. Fix C2: velas CERRADAS en ambos (el vivo pide 37/201 velas y descarta la última, en formación).
- Histórico de BingX **cacheado en SQLite** (`backtest_cache.db`, paginado con `until`), varios símbolos (explícitos o top-N por volumen 24h, selección A PRIORI documentada), mercados por régimen (clasificación exógena por BTC: SMA30d + pendiente; sin mirar resultados de la estrategia).
- **Comisiones maker/taker, slippage y funding** modelados; si SL y TP caen en la misma vela, cuenta SL; gaps ejecutan al open (peor que el nivel); entrada en el open de la vela siguiente a la señal (no-lookahead, testeado).
- **In-sample/out-of-sample** (corte temporal 70/30) y **walk-forward** (ventanas rodantes 60d, paso 30d; parámetros fijos en Fase 3).
- Informe `BACKTEST_REPORT.md`: beneficio neto, expectativa en R, profit factor, max drawdown, Sharpe, win rate, nº de trades, desglose por símbolo y mes, long/short, y **Monte Carlo del drawdown** (2000 sims, semilla fija).

### VEREDICTO HONESTO (regla 10) — salida real del 2026-12-29

```
informe escrito en BACKTEST_REPORT.md (0 trades, 0 regímenes, 0 ventanas walk-forward)
AVISO: muestra insuficiente para concluir algo. La limitación es la
profundidad del histórico público de BingX (~45 días de 5m).
VEREDICTO OOS: NO cumple: profit factor — < 1.3; 0 trades < 200; expectativa +0.000R ≤ 0
```

**No se puede demostrar ventaja ni con el histórico disponible**: la API pública de
BingX solo sirve ~45 días de velas 5m y ~365 días de 1h (probe verificado: `since`
anterior a ~45 días devuelve 0 velas). En esos 42 días, con 5 símbolos de alto
volumen (BTC, SOL, BNB, XRP, DOGE — elegidos por volumen, sin mirar resultados),
la señal PUMP dispara 2 veces (SOL 2026-11-23 y 2026-12-04; DOGE 2026-12-07). Con
≥200 trades exigidos por la Fase 4, la muestra es inviable: 0 trades en el informe
porque la ventana común (warmup 1h de 12 días + historia 5m) deja ~30 días y la
señal es extremadamente rara en large caps (los pumps grandes son de altcoins
menores, que no tienen 45 días de histórico en el top de volumen de hoy).

**Conclusión sin maquillar**: NO hay evidencia de ventaja. La estrategia tampoco
puede refutarse (muestra ~0). Opciones para la Fase 4:
1. Proveedor externo de histórico de perpetuos de BingX (o de otro exchange con la
   misma señal) para ≥1 año de 5m.
2. Dejar el bot corriendo en DRY_RUN para acumular velas propias (cache) y
   re-ejecutar cuando haya ≥6 meses.
3. Reconsiderar la señal: con filtros actuales (RVOL≥3, score≥60, candado de
   volumen) es casi inoperante en large caps. FASE 4 podría relajar filtros
   explícitamente (con EXPERIMENTOS.md), pero sin datos suficientes NINGÚN cambio
   se podrá validar out-of-sample todavía.

Riesgos pendientes de Fase 3:
- Comisiones de BingX sin verificar contra docs oficiales (regla 2); slippage es hipótesis.
- Funding: la API pública no dio histórico → costo constante 0,01%/8h (documentado).
- Sesgo de supervivencia en la selección de símbolos (documentado en el informe).
- El ranking walk-forward está vacío (no hubo trades); el arnés queda listo para FASE 4.

Cómo probarlo (salidas reales del 2026-12-29):
- `python backtest.py --probe` → profundidad de histórico (5m: ~45 días; 1h: ~365 días).
- `python backtest.py --symbols BTC/USDT:USDT,SOL/USDT:USDT,BNB/USDT:USDT,XRP/USDT:USDT,DOGE/USDT:USDT --days-back 42 --days-per-regime 28 --min-regime-days 10 --offline` → informe + veredicto (arriba).
- `python -m unittest test_backtest test_risk test_commands test_execution test_core` → `Ran 104 tests ... OK` (15 backtest + 20 riesgo + 15 comandos + 28 ejecución + 26 núcleo).

## FASE 2 — Detalle (rama `fase-2-riesgo`)

Commits (uno por cambio lógico):
1. `d12d727` feat(config): parámetros de riesgo (riesgo fijo 0,5 %, caps de exposición, kill switches, filtros, comandos Telegram).
2. `cf23f27` feat(storage): `risk_state` persistente, PnL realizado por periodo y día UTC.
3. `0f862dd` feat(risk): `RiskManager` con sizing por riesgo fijo, caps, kill switches y filtros.
4. `036f5fb` feat(execution): sizing por riesgo, filtros y apalancamiento capado vía RiskManager.
5. `56ef97f` feat(commands): comandos Telegram `/status` `/pnl` `/pause` `/resume` `/close_all` (confirmación, solo chat propio) + cableado en main.
6. `2052f44` test(risk+commands): 35 pruebas (sizing, caps, kill switches, filtros, comandos con confirmación).
7. `7c61612` fix(sim): precisión Decimal en `amount_to_precision` (bug de `rstrip` que convertía '500' en '5').

Qué quedó implementado de la checklist de Fase 2:
- Tamaño por riesgo fijo: `qty = equity * RISK_PER_TRADE_PCT/100 / |entrada - SL|` (0,5 % por defecto).
- Máximo de posiciones (`MAX_OPEN_POSITIONS=3`) y exposición total/por dirección como % del equity.
- Pérdida diaria máxima (PnL realizado UTC) y kill switch por drawdown desde el pico persistido (0 = desactivado). El halt detiene APERTURAS; las posiciones abiertas mantienen su SL/TP. Se levanta solo con `/resume` manual.
- Tope de apalancamiento (`MAX_LEVERAGE` capado) y SL siempre holgado antes de la liquidación aproximada (`SL_LIQ_SAFETY_RATIO * 100/apalancamiento`).
- Filtros de liquidez (profundidad ±2 %), spread y funding adverso antes de abrir.
- Telegram: `/status` `/pnl` `/pause` `/resume` `/close_all` (con confirmación de 60 s), SOLO para `TELEGRAM_CHAT_ID`; otros chats se ignoran y loguean. Polling en hilo daemon, muerto por el apagado limpio.
- Estado de riesgo persistente en SQLite (`risk_state`): pausa/halt/pico sobreviven reinicios (testeado).

Cómo probarlo (salidas reales del 2026-12-29):
- `python -m unittest test_risk test_commands test_execution test_core` → `Ran 89 tests ... OK` (20 riesgo + 15 comandos + 28 ejecución + 26 núcleo).
- Prueba de humo end-to-end: señal PUMP → posición de 500 unidades (0,5 % de 10 000 USDT con SL 5 %), apalancamiento 3 aplicado, `/status` muestra la posición, chat ajeno ignorado, `/pause` bloquea aperturas, `/close_all` pide confirmación y cierra (razón `close_all`).

Riesgos pendientes de Fase 2:
- La liquidación es una APROXIMACIÓN (1/apalancamiento × ratio); la liquidación real de BingX (precio de liquidación por posición, margen de mantenimiento) se verificará en VST en FASE 6.
- El equity en DRY_RUN es el estático del simulado (10 000 USDT): los kill switches de drawdown/pérdida diaria no se ejercitan con PnL simulado real hasta FASE 6 (lógica testeada con equity inyectado).
- Funding: se usa el de la señal (mercado principal); si la señal es de MEXC spot, el funding puede no existir (None → no filtra).
- Solo LONG sigue siendo cierto; los caps por dirección están preparados para shorts futuros.
- La ventaja de la señal sigue sin demostrarse: FASE 3.

## FASE 1 — Detalle (rama `fase-1-ejecucion`)

Commits (uno por cambio lógico):
1. `9dfc316` feat(config): switches de trading con DRY_RUN=true por defecto y claves solo por env.
2. `48dfbb3` feat(storage): estado persistente de órdenes/posiciones/eventos y señal guardada antes de avisar (H2).
3. `c81ba80` feat(exchange): BingX simulado (DRY_RUN y tests) con SL/TP adjuntos, parciales, inyección de fallos y persistencia.
4. `03a2014` feat(execution): ejecución idempotente con SL verificado, parciales, reintentos con backoff, rate limiter y reconciliación.
5. `e49913d` test(execution): 25 pruebas offline + fix jerarquía de errores ccxt.
6. `2e97fc5` feat(main): integración (SIGTERM limpio, reconciliación periódica, --verify-bingx, señal→orden, fix H2 y codificación consola).

Qué quedó implementado de la checklist de Fase 1:
- Órdenes idempotentes con `clientOrderId` determinista (`qbs<señal>e`, `qbp<posición>x`); el exchange deduplica y el libro también (UNIQUE en DB). Un reinicio no duplica órdenes.
- SL en el exchange al abrir (adjunto vía `stopLossPrice`/`takeProfitPrice`, verificado en ccxt 4.5.97) y VERIFICADO tras el llenado; si no se puede verificar → cierra la posición y alerta CRITICAL. Nunca queda posición desnuda.
- Llenados parciales: polling con timeout; si queda parcial → cancela el resto y opera lo llenado. Órdenes rechazadas: registradas + alerta, sin operar.
- Reconciliación al arrancar (`Executor.startup()`) y periódica (`RECONCILE_INTERVAL_SECONDS`, defecto 60 s): el exchange manda; posiciones ajenas sin SL se cierran; posiciones cerradas en el exchange se cierran en el libro con PnL estimado (`fetch_my_trades`).
- Estado persistente en SQLite (volumen Railway): tablas `orders`, `positions`, `events` + `sim_state.db` para el exchange simulado (paper-trading resistente a redeplloys).
- Reintentos con backoff exponencial + jitter SOLO para errores transitorios (`OperationFailed` y derivados en ccxt 4.5.97); errores de auth/fondos/orden no se reintentan. Rate limiter propio (`RATE_LIMIT_MIN_INTERVAL`) además del `enableRateLimit` de ccxt.
- Apagado limpio con SIGTERM/SIGINT/SIGBREAK: el bucle deja de aceptar trabajo; los SL/TP se quedan en el exchange para proteger posiciones.
- `DRY_RUN=true` por defecto y sin fallback silencioso: `DRY_RUN=false` sin claves → `SystemExit` explícito.
- Fixes de la auditoría: H2 (señal registrada antes de avisar), M5 (resumen no salta en el primer minuto), plus UnicodeEncodeError de consola Windows en `--once`.

Cómo probarlo (salidas reales del 2026-12-29):
- `python -m unittest test_execution test_core` → `Ran 54 tests ... OK` (28 de ejecución + 26 núcleo).
- `python main.py --verify-bingx` → producción TODO OK (fetch_time, ticker BTC 47939.8, book 20 niveles, funding 0.0001, 3637 mercados).
- `python main.py --verify-bingx --vst` → demo VST TODO OK (open-api-vst, 1258 mercados).
- `python main.py --once` → 2816 mercados revisados, 4 candidatas (detección intacta tras los cambios).

Riesgos pendientes de Fase 1:
- Endpoints privados de BingX NO verificados en vivo (hacen falta claves del usuario): forma exacta de los campos SL/TP en `fetch_order`/`fetch_positions`, rate limits oficiales, precisiones/cantidades mínimas por símbolo, modo de margen. La verificación de SL es conservadora (si no hay evidencia → cierra), así que el peor caso es cerrar posiciones prematuramente en VST, no dejarlas desnudas.
- El sizing sigue siendo nocional fijo (`TRADE_NOTIONAL_USD`, defecto 25 USDT): el riesgo fijo por distancia al SL es FASE 2.
- Solo LONG (la señal detecta pumps); shorts no existen todavía.
- La ventaja de la señal sigue sin demostrarse: FASE 3.

## Hallazgo clave de la Fase 0 (leer antes de continuar)

El repo **no es un bot de trading**: es un detector de pumps que solo avisa por
Telegram (sin claves, sin órdenes, sin posiciones). Hoy nada puede perder dinero.
La capa de trading/riesgo/backtest hay que construirla de cero (FASES 1-3). La
ventaja estadística de la señal NO está demostrada; si el backtest dice que pierde
dinero, se comunicará sin maquillar (regla 10).

## Entorno de desarrollo verificado (2026-12-29)

- Python 3.11.9 (el Dockerfile usa 3.12-slim;compatible).
- Dependencias instaladas: ccxt 4.5.97, requests, python-dotenv, flask.
  `waitress` NO instalado en el entorno local (el dashboard se importa de forma
  perezosa; los tests no lo necesitan). En Railway sí se instala via requirements.txt.
- Suite de tests ejecutada: `python -m unittest test_core -v` →
  `Ran 26 tests in 0.267s ... OK` (salida real, 2026-12-29).
- Nota: el entorno local tiene ccxt 4.5.97 pero `requirements.txt` fija 4.5.94;
  al fijar versiones en FASE 5 unificar.

## Pendientes known-issues para las próximas fases

- H1-H7, C1-C4 y M1-M6 detallados en `AUDITORIA.md` (cada uno con archivo/línea).
- Verificación de endpoints BingX contra docs oficiales: el portal es una SPA JS no
  extraíble desde este entorno; se validará en vivo contra VST en FASE 1 (regla 2).
- El bot original corre en un solo proceso con dashboard; al añadir ejecución real
  hay que decidir si el dashboard sigue en el mismo servicio (FASE 5).

## Cómo retomar en otra sesión

1. Leer `.clinerules/reglas.md`, `AUDITORIA.md`, `PROGRESO.md`, `EXPERIMENTOS.md` y `BACKTEST_REPORT.md`.
2. Comprobar rama: `git branch --show-current` (la última fue `fase-4-ventaja`).
3. Ejecutar tests: `python -m unittest test_backtest test_risk test_commands test_execution test_core` (esperado: 108 OK antes de tocar código).
4. FASE 4 hecha de forma PROVISIONAL (MIN_SCORE=55, sin validar). El siguiente paso real sigue siendo conseguir ≥6 meses de velas 5m (acumulación propia en DRY_RUN o proveedor externo) y re-ejecutar `python experiments.py` con validación out-of-sample independiente.
5. Para verificar endpoints de BingX con claves del usuario: `python main.py --verify-bingx --vst` (privados de lectura; no coloca órdenes).