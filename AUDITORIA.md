# AUDITORÍA — FASE 0 (sin modificar código)

Repo auditado: `QWEEN-3-main` (detector de pumps MEXC/BingX). Fecha: 2026-12-29.
Método: lectura completa de los 18 ficheros del repo, ejecución de la suite de tests
(`python -m unittest test_core` → **26 tests, OK**) e inspección del adaptador ccxt
4.5.97 instalado para verificar capacidades de la API de BingX.

## 1. Qué hace REALMENTE el código

**Este repositorio NO es un bot de trading.** Es un detector de pumps que solo envía
avisos por Telegram. No tiene claves de exchange, no coloca órdenes, no gestiona
posiciones ni SL/TP en el exchange. Lo confirma el propio README ("Solo avisa: no
opera y no necesita claves de los exchanges").

### Arquitectura real
- `main.py`: bucle síncrono (cada `SCAN_INTERVAL_SECONDS`=120 s) → `scan()` →
  Telegram + SQLite. Dashboard Flask/waitress en hilo aparte.
- `exchanges.py`: clientes ccxt **sin claves** (`create_clients()`, línea 46), solo
  datos públicos: tickers, velas, order book, funding, market caps (CoinGecko).
- `detectors.py`: candidatas, indicadores y puntuación 0-100.
- `onchain.py`: DexScreener + GoPlus → Trust Score (solo tokens EVM).
- `alerts.py`: mensajes Telegram (HTML).
- `database.py`: SQLite (historial + medición virtual de resultados).
- `dashboard.py` + HTML/JS/CSS: dashboard de solo lectura.

### "Estrategia" tal como está (es una señal, no un sistema de trading)
- **Entradas (señal PUMP)**: `detectors.evaluate()` (líneas 76-122): cambio 24h ≥ +15 %
  o movimiento ≥ +5 % en 10 min (`select_candidates`, l. 36), volumen 24h ≥ 1 M$, y
  puntuación ≥ 60 con RVOL ≥ 3x y `chg_1h > 0`. Puntos: volumen 30, chg_1h 15,
  presión compradora/CMF 15, chg_15m 10, cerca del máximo 10, libro 10, multi-exchange 10.
- **Salidas**: NO EXISTEN en el exchange. Solo hay una medición *virtual* posterior:
  24 h después, ¿tocó +10 % (TP) antes que −5 % (SL)? (`database.measure`, l. 53-68;
  `TAKE_PROFIT_PCT`/`STOP_LOSS_PCT` en `config.py`, l. 54-55). Si TP y SL caen en la
  misma vela de 5 min, cuenta SL (conservador, correcto).
- **Tamaño de posición**: no existe (no hay órdenes).
- **Filtros**: stables, tokens apalancados (3L/3S), acciones/TradFi, homónimos por
  precio (±5 %), profundidad ±2 % ≥ 20 k$, spread ≤ 0,8 %, riesgo on-chain → TRAMPA.

**Conclusión de quant**: el repo es una buena base de *datos y detección*, pero el
objetivo del encargo (bot profesional de futuros perpetuos con ventaja demostrada)
requiere construir de cero la capa de trading, riesgo y backtest honesto. Además, la
expectativa de la señal **no está validada**: el propio README dice que los umbrales
"no están validados" y que hay que medirlos. Perseguir subidas de +15 %/24 h en
perpetuos es un patrón concurrido y, tras comisiones+slippage+funding, cuya
rentabilidad es incierta; la FASE 3 lo dirá con datos. Si pierde dinero, se dirá.

## 2. Fallos por gravedad

**Nota honesta (regla 10): hoy nada puede perder dinero, porque no se envía ninguna
orden.** Lo siguiente son fallos que (a) harían perder dinero si el bot se operara
tal cual, o (b) invalidan la evidencia en que se decidiría operarlo.

### CRÍTICO
| # | Dónde | Fallo | Impacto | Solución |
|---|---|---|---|---|
| C1 | Todo el repo (`exchanges.py:46` sin claves; `main.py:50-52` solo `alerts.send`) | No existe capa de ejecución: sin órdenes, sin SL/TP en el exchange, sin posiciones | El objetivo (bot de futuros perpetuos) no está implementado; "posiciones sin SL en el exchange" es trivialmente cierto porque no hay posiciones | FASE 1: módulo execution con cliente autenticado BingX swap, DRY_RUN=true por defecto |
| C2 | `detectors.py:44-71` (`last = m5[-1][4]`, `recent = m5[-12:]`, `top` incluye velas en curso) | Las señales se calculan con la vela de 5 min y la de 1 h **aún sin cerrar** (repintado) | La puntuación cambia durante la vela; la señal no es reproducible ni backtesteable con este código; cualquier "ventaja" medida sería falsa | FASE 3: señales en funciones puras sobre velas CERRADAS, mismo código en vivo y backtest |
| C3 | `database.py:53-68` (`measure`) | La medición virtual ignora comisiones, slippage y funding; la entrada es el último trade del instante de la señal, no el precio ejecutable real; R:R 2:1 (+10/−5) exige >33 % de aciertos sin verificación | Las estadísticas del dashboard/`--stats` son optimistas; decidir operarlo con ellas sería decidir a ciegas | FASE 3: backtest con costes reales, entrada en el open siguiente, informe completo |
| C4 | `config.py` (no existe ningún parámetro de riesgo) | Sin gestión de riesgo: ni sizing, ni exposición máxima, ni pérdida diaria máxima, ni kill switch, ni tope de apalancamiento | Si se operara, una racha adversa o un evento de cola puede liquidar la cuenta | FASE 2: módulo risk completo |

### ALTO
| # | Dónde | Fallo | Impacto | Solución |
|---|---|---|---|---|
| H1 | `detectors.py:12-23` (`PriceHistory` en memoria) y `config.py:67-68` (SQLite fuera de volumen se pierde) | Estado que se pierde al reiniciar/redesplegar: tras un deploy, la detección de "movimiento 10 min" está ciega hasta 10 min; el historial y las estadísticas se borran sin volumen | Señales perdidas justo en el redeploy; evidencia histórica irrecuperable | FASE 1: estado persistente (el volumen Railway ya se usa para la DB; ampliarla con posiciones/órdenes/estado) |
| H2 | `main.py:45-52` | La señal solo se guarda en DB si el envío a Telegram tuvo éxito (`elif alerts.send(...)`): si Telegram falla, la señal no se registra y se reevalúa en el siguiente escaneo (posible aviso duplicado); al operar sería la misma clase de bug → órdenes duplicadas | Avisos duplicados o datos incompletos; sin idempotencia, órdenes duplicadas | FASE 1: registrar primero en DB (pending), enviar después; clientOrderId |
| H3 | `main.py:96-108` + `detectors.analyze` (hasta 25 candidatas × 2 velas + book + funding + DexScreener + GoPlus, todo secuencial, ccxt `timeout=20000`) | Un escaneo completo puede tardar minutos en el peor caso; el `time.sleep` final (l. 108) evita solaparse, pero las señales llegan tarde justo cuando el mercado se mueve rápido | Señales obsoletas en pumps velozes; para trading, entradas a precios peores | FASE 1: timeouts por llamamiento, presupuesto de escaneo |
| H4 | `alerts.py:20-23`, `exchanges.py:109`, `onchain.py:39,116` | Llamadas `requests` sin reintentos ni backoff (Telegram, CoinGecko, DexScreener, GoPlus). ccxt sí tiene `enableRateLimit=True` (bien) | Errores transitorios degradan el análisis en silencio (devuelven `[]`/`None`) | FASE 1: reintentos con backoff en todas las llamadas externas |
| H5 | `exchanges.py:87` (`contractSize or 1`) | La profundidad en USD de futuros multiplica por `contractSize`; si BingX no lo expone para un símbolo, el filtro `MIN_DEPTH_USD` es erróneo | Falsos PUMP/TRAMPA por libro mal cotizado | Verificar contra VST en FASE 1; para trading usar precisiones/min-notional de BingX |
| H6 | `exchanges.py:58` (`fetch_tickers(params={"type": kind})`) | Depende de que ccxt traduzca `type` para MEXC y BingX; si un exchange lo ignora, el filtro por sufijo (l. 63) salva spot/swap, pero conviene verificarlo en vivo | Mercados mal separados → datos incorrectos | Prueba en vivo con VST (FASE 1) |
| H7 | `main.py:76-77` (`database.init_db()`, `create_clients()` fuera de try) | Fallo al arrancar (DB no escribible, exchange inválido) ⇒ proceso muerto; Railway reintenta ×10 y luego se rinde | Bot parado silenciosamente | FASE 1: arranque validado + alerta Telegram |

### MEDIO
| # | Dónde | Fallo | Impacto | Solución |
|---|---|---|---|---|
| M1 | `requirements.txt` (`requests>=2.31`, `flask>=3.0`, `waitress>=3.0` sin fijar) | Build no reproducible en Railway | Un cambio de dependencias puede romper el deploy | FASE 5: versiones fijadas |
| M2 | `dashboard.py:22-30` | Basic auth sin rate-limit de intentos; contraseña opcional (vacía por defecto, solo warning) | Fuerza bruta si el dominio es público | FASE 5: límite de intentos + exigir contraseña en producción |
| M3 | `onchain.py:24` (`_cache` global sin eviction) | Crecimiento lento de memoria en semanas | Riesgo bajo (claves por símbolo) | FASE 5: TTL/LRU |
| M4 | `Dockerfile` | Sin usuario no-root ni HEALTHCHECK (Railway reinicia ON_FAILURE: aceptable) | Endurecimiento | FASE 5 |
| M5 | `main.py:95,100-105` | `next_eval`/`next_summary` arrancan en 0 ⇒ evaluación y resumen inmediatos en el primer bucle | Cosmético | Ajustar en FASE 1 |
| M6 | `exchanges.py:79` (`until` solo para BingX) | Comportamiento específico de ccxt/BingX no documentado en el repo; si ccxt cambia, se rompe en silencio | Velas mal acotadas | Tests con exchange simulado (FASE 5) |

### BAJO
- **Zonas horarias**: todo el código usa epoch UTC (`time.time()`); no se encontraron
  errores de TZ. El dashboard formatea en hora local del navegador: correcto.
- **Llamadas bloqueantes en async**: no hay `asyncio` en el repo; el modelo
  hilo+waitress es coherente. No aplica (migración explícita solo si se decide en FASE 5).
- **SQL**: consultas parametrizadas, sin inyección; `hmac.compare_digest` para la
  contraseña del dashboard: correcto.
- **Secretos**: el token de Telegram nunca se loguea (solo el tipo de excepción,
  `alerts.py:28`); `.env` excluido en `.gitignore`/`.dockerignore`: correcto.
- **Tests**: 26/26 en verde (ejecutados hoy; salida en PROGRESO.md); cobertura
  razonable de onchain/database/web/alerts, nula de `detectors.indicators/evaluate`
  y de `main.scan` (ampliar en FASE 5).
- **Excepciones que matan el bucle**: el bucle principal captura `Exception`
  (`main.py:106-107`) y `scan()` captura por candidata (l. 35-39): correcto. El
  riesgo real es H7 (arranque) y la falta de apagado limpio con SIGTERM (relevante
  al operar: FASE 1).

## 3. Verificación de la API de BingX (regla 2)

**Documentación oficial**: el portal `developers.bingx.com/api-docs` es una SPA
renderizada con JavaScript que NO se pudo extraer desde este entorno (intentado
hoy; `doc.bingx.com` no responde). **No puedo garantizar la validación
punto-por-punto contra la docs oficial todavía**; se hará en FASE 1 con pruebas en
vivo contra el entorno VST (demo) de BingX, citando cada endpoint verificado. Lo que
SÍ está verificado hoy, contra el código del adaptador ccxt 4.5.97 instalado (que
refleja la API real de BingX):

- Base URL: `https://open-api.{hostname}/openApi` (producción) y
  `https://open-api-vst.{hostname}/openApi` (**entorno VST/demo: existe**).
- `create_order` acepta `clientOrderId` (idempotencia), `stopLossPrice` y
  `takeProfitPrice` (adjuntos a la orden), `triggerPriceType` (last/mark),
  `positionSide` (`BOTH` one-way; `LONG`/`SHORT` hedge), `reduceOnly`.
- Métodos disponibles: `set_leverage`, `set_position_mode`, `fetch_positions`,
  `fetch_funding_rate`, `create_stop_loss_order`, `closePosition`, `closeAllPositions`,
  `fetch_open_orders` / órdenes canceladas y cerradas (reconciliación), `sandbox=True`.
- Pendiente de verificar en FASE 1 contra VST: rate limits oficiales, precisiones y
  cantidad mínima por símbolo, modo de margen, y el comportamiento exacto de
  `fetch_tickers(params={"type": ...})`.

## 4. Plan por fases priorizado

1. **FASE 0 (esta)**: auditoría + reglas + progreso. → PARAR y esperar OK.
2. **FASE 1 — Ejecución a prueba de fallos**: cliente autenticado solo BingX swap con
   DRY_RUN=true por defecto; órdenes idempotentes con clientOrderId; SL en el exchange
   al abrir y verificado (si falla, cerrar la posición); llenados parciales y órdenes
   rechazadas; reconciliación al arrancar y periódica (manda el exchange); estado
   persistente; reintentos con backoff, rate limiter y apagado limpio con SIGTERM.
3. **FASE 2 — Riesgo**: sizing por riesgo fijo (0,5 % de la cuenta por defecto según
   distancia al SL); máx. posiciones y exposición total/por dirección; pérdida diaria
   máxima y kill switch por drawdown (configurables, 0 = desactivado); tope de
   apalancamiento con SL siempre antes de la liquidación; filtros de liquidez, spread
   y funding; Telegram /status /pnl /pause /resume /close_all (con confirmación),
   solo para mi chat ID.
4. **FASE 3 — Backtest honesto**: señales aisladas en funciones puras (mismo código en
   vivo y backtest); histórico de BingX cacheado; varios símbolos elegidos sin mirar
   resultados; regímenes alcista/bajista/lateral; comisiones maker/taker, slippage y
   funding; SL antes que TP en la misma vela; in-sample/out-of-sample y walk-forward;
   informe completo (neto, expectativa en R, profit factor, max DD, Sharpe, win rate,
   nº de trades, desglose por símbolo/mes/long-short y Monte Carlo del drawdown).
5. **FASE 4 — Ventaja**: hipótesis de una en una (régimen, filtro BTC, ATR, volumen,
   horario, funding, parciales, break-even, trailing); solo se acepta un cambio si
   mejora out-of-sample; pocos parámetros en zonas estables; todo en EXPERIMENTOS.md;
   mínimos para real: PF ≥ 1,3, max DD ≤ 20 %, ≥ 200 trades y expectativa positiva.
6. **FASE 5 — Ingeniería**: módulos config/exchange/strategy/risk/execution/storage/
   notify/backtest; pydantic-settings + `.env.example`; logs estructurados, heartbeat y
   alertas de error a Telegram; pytest con exchange simulado (riesgo y ejecución) y
   ruff; requirements fijados, Railway y README de despliegue.
7. **FASE 6 — Paso a real**: VST de BingX (confirmado que existe en ccxt) o paper
   trading ≥ 4 semanas; comparar paper vs backtest y explicar desviaciones; real con
   tamaño mínimo y subir solo si las métricas aguantan; checklists de despliegue y
   emergencia.

**Riesgos transversales**: la ventaja de la señal no está demostrada (puede que no
exista); las APIs gratuitas (GoPlus/DexScreener/CoinGecko) no garantizan
disponibilidad; el pump-chasing en perpetuos sufre slippage y funding adversos
justo cuando la señal se activa; y el repo original ni siquiera era un repo git (se
inicializó hoy en la rama `fase-0-auditoria`).