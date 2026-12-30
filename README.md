# Detector de pumps — MEXC y BingX

Revisa todos los pares USDT (spot y futuros perpetuos) de MEXC y BingX y avisa por Telegram de las subidas que vienen acompañadas de volumen y liquidez. Si el token también existe en un DEX, comprueba además su contrato con GoPlus y le pone un **Trust Score** de 0 a 100. Incluye un dashboard web con las señales y sus resultados reales. **Por defecto solo avisa: no opera y no necesita claves de los exchanges.**

## Trading opcional en futuros perpetuos de BingX (por fases, ver PROGRESO.md)

El bot puede abrir posiciones LONG en futuros perpetuos de BingX a partir de las señales PUMP, con una capa de ejecución a prueba de fallos (órdenes idempotentes con `clientOrderId`, SL en el exchange verificado al abrir —si falla, cierra la posición—, gestión de llenados parciales, reconciliación periódica con el exchange, estado persistente y apagado limpio). Modos, de más seguro a menos:

| Configuración | Qué hace |
|---|---|
| `ENABLE_TRADING=false` (por defecto) | Solo detección y avisos. Sin claves. |
| `ENABLE_TRADING=true` + `DRY_RUN=true` (por defecto) | Paper-trading: exchange simulado con precios públicos reales de BingX. Nunca envía órdenes reales. El estado simulado persiste en `sim_state.db`. |
| `ENABLE_TRADING=true` + `DRY_RUN=false` + `BINGX_VST=true` | Entorno demo VST de BingX (requiere `BINGX_API_KEY`/`BINGX_API_SECRET`). |
| `ENABLE_TRADING=true` + `DRY_RUN=false` + `BINGX_VST=false` | **Real.** Solo tras cumplir los mínimos de las FASES 3-4 (backtest honesto con advantage demostrada). Sin claves, el arranque falla de forma explícita: no hay fallback silencioso a simulado. |

Verificación de endpoints (solo lectura, no coloca órdenes): `python main.py --verify-bingx` (añade `--vst` para el demo). **Aviso honesto: la ventaja estadística de la señal NO está demostrada todavía**; el backtest honesto es la FASE 3 del plan (PROGRESO.md). No actives trading real antes de que la FASE 4 lo justifique con datos.

### Gestión de riesgo (FASE 2)

- **Tamaño por riesgo fijo**: `RISK_PER_TRADE_PCT` (0,5 % por defecto) de la cuenta arriesgado por operación según la distancia al SL.
- **Caps**: máximo de posiciones (`MAX_OPEN_POSITIONS`), exposición total y por dirección como % del equity (`MAX_TOTAL_EXPOSURE_PCT`, `MAX_DIRECTION_EXPOSURE_PCT`).
- **Kill switches**: pérdida diaria máxima (`MAX_DAILY_LOSS_PCT`, PnL realizado UTC) y drawdown desde el pico de equity (`MAX_DRAWDOWN_PCT`). 0 = desactivado. Detienen aperturas; las posiciones abiertas siguen protegidas por su SL. Se levantan solo manualmente.
- **Apalancamiento**: `TRADE_LEVERAGE` capado por `MAX_LEVERAGE`; el SL debe caber holgado antes de la liquidación aproximada (`SL_LIQ_SAFETY_RATIO`).
- **Filtros**: profundidad del libro (`RISK_MIN_DEPTH_USD`), spread (`RISK_MAX_SPREAD_PCT`) y funding adverso (`RISK_MAX_FUNDING_PCT`).

### Comandos de Telegram (solo tu chat ID)

`/status` — modo, equity, pico, PnL de hoy y posiciones abiertas. `/pnl` — PnL realizado de hoy (UTC) y total. `/pause` — detener aperturas nuevas (las abiertas mantienen SL/TP). `/resume` — reanudar (levanta también el kill switch). `/close_all` — pedir cierre total; se confirma con `/close_all confirm` en 60 segundos. Los comandos de otros chats se ignoran y se loguean. Requieren `TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID` y `TELEGRAM_COMMANDS=true` (por defecto).

## Cómo decide

1. Cada 2 minutos mira los precios. Son candidatas las que suben **+15% en 24h** o **+5% en 10 minutos**, con al menos 1 M$ de volumen diario (analiza las 25 más fuertes).
2. Para cada una lee velas de 5 min y 1 h, libro de órdenes y funding, y la puntúa de 0 a 100:

| Señal | Puntos |
|---|---|
| Volumen de la última hora frente a lo normal | 30 |
| Subida en 1 h | 15 |
| Presión compradora (velas de 5 min) | 15 |
| Subida en 15 min | 10 |
| Cerca del máximo de 24h | 10 |
| Más compras que ventas en el libro | 10 |
| Volumen en MEXC y BingX a la vez | 10 |

3. Si sale como PUMP o TRAMPA, busca el token en DexScreener y lo revisa en GoPlus (ver más abajo). Un riesgo grave del contrato convierte el PUMP en TRAMPA.

| Resultado | Cuándo | ¿Avisa? |
|---|---|---|
| 🚀 PUMP CONFIRMADO | 60 puntos o más, volumen ≥ 3x lo normal y subiendo en la última hora | Sí |
| ⚠️ POSIBLE TRAMPA | Libro fino, spread ancho, rechazo con volumen o riesgo grave en el contrato | Solo con `ALERT_TRAPS=true` |
| 📉 Agotado | Cae más del 12% desde el máximo | En el resumen |
| 👀 Sin confirmar | El resto | En el resumen |

Al arrancar y cada 4 horas envía un resumen de los pumps del día.

## Seguridad on-chain: Trust Score

Solo se consulta para señales PUMP o TRAMPA, y solo para tokens EVM (Ethereum, BSC, Polygon, Arbitrum, Base, Optimism, Avalanche). El token del DEX se acepta únicamente si el símbolo coincide **y** su precio se parece al del exchange (mismo símbolo no implica mismo token). Si no hay coincidencia, el bot sigue sin esa parte y no inventa datos.

El Trust Score solo puntúa lo que GoPlus sabe: un dato desconocido no cuenta como seguro.

| Factor | Puntos |
|---|---|
| Código abierto | +15 |
| No es proxy (+5 si lo es pero no puede recuperar el control) | +10 |
| No es mintable | +15 |
| Impuestos no modificables | +10 |
| Transferencias no pausables | +10 |
| Impuestos: menos de 5% / menos de 10% / más de 20% | +15 / +10 / −20 |
| Top 10 holders (sin contratos ni quema): menos de 30% / menos de 50% / más | +15 / +5 / −15 |
| Liquidez DEX bloqueada o quemada: más de 80% / más de 50% / nada | +15 / +10 / −30 |
| Más de 1000 holders / más de 100 | +5 / +3 |

Honeypot, imposibilidad de vender todo el saldo, estafa de airdrop o un dueño que puede modificar saldos dan **0** directamente.

**Riesgos graves (→ TRAMPA, riesgo CRÍTICO):** los cuatro anteriores, impuesto de venta superior a `MAX_TAX_PCT` (20%) y Trust Score por debajo de `MIN_TRUST_SCORE` (30).

**Avisos (no cambian el tipo):** impuestos altos, contrato sin verificar, mintable, proxy, impuestos modificables, transferencias pausables, lista negra, holders concentrados, liquidez sin bloquear, liquidez DEX baja o muy pequeña frente al market cap, par creado hace pocos días, y futuros moviendo más de `FUTURES_SPOT_RATIO` veces el volumen spot.

El **riesgo** de cada señal (LOW, MEDIUM, HIGH, CRITICAL) sale de todo lo anterior: CRITICAL si hay riesgo grave del contrato; HIGH si hay cualquier otro riesgo o el Trust Score es menor de 50; MEDIUM si hay 2 avisos o más, o el Trust Score es menor de 70; LOW en el resto.

El Trust Score mide el contrato, no la fuerza del pump: son dos números distintos y el bot no los mezcla.

## Dashboard

Una página con las últimas señales (filtrables por tipo y riesgo), el medidor de Trust Score de cada una y la tabla de resultados medidos. Se actualiza sola cada 30 segundos.

- En local: <http://localhost:8080> al ejecutar `python main.py`.
- En Railway: la URL que generes en Networking (paso 5 de abajo).
- Si la URL es pública, define `DASHBOARD_PASSWORD` (usuario `admin`, o el que pongas en `DASHBOARD_USER`).
- `ENABLE_DASHBOARD=false` lo desactiva. Si el dashboard fallara, el bot sigue funcionando.
- `/health` responde siempre, sin contraseña, por si quieres vigilarlo con un monitor externo.

## Instalación local (Python 3.11)

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # Windows: copy .env.example .env
```

En `.env` pon `TELEGRAM_BOT_TOKEN` (lo da @BotFather con `/newbot`) y `TELEGRAM_CHAT_ID` (escribe a tu bot y abre `https://api.telegram.org/bot<TOKEN>/getUpdates`). **No subas nunca `.env` a GitHub.**

```bash
python main.py --once              # un escaneo por pantalla, sin Telegram (para probar)
python main.py                     # en marcha continua (con dashboard)
python main.py --stats             # qué habría pasado con las señales anteriores
python main.py --verify-bingx      # endpoints de BingX, solo lectura (añade --vst para demo)
python -m pytest                   # TODAS las pruebas (108), sin red
python -m ruff check .             # lint
python backtest.py --help          # backtest honesto (ver BACKTEST_REPORT.md y EXPERIMENTOS.md)
python backtest.py --strategy lsr --report-out BACKTEST_REPORT_LSR.md ...
                                    # estrategia alternativa LSR (Pine V6), SOLO backtest:
                                    # evaluada en E12 y RECHAZADA (no mejora a PUMP)
python paper_compare.py --since-days 28   # paper-trading vs backtest (FASE 6)
```

**Antes de desplegar o de tocar el trading real: lee `CHECKLISTS.md`** (gate de paso a real, despliegue Railway y checklist de emergencia).

La configuración se **valida al arrancar** (pydantic-settings): tipos, rangos y la regla cruzada «trading real sin claves» fallan con un mensaje claro en vez de romperse a mitad de ejecución. Los secretos nunca se imprimen en logs (`repr` enmascarado).

### Observabilidad (FASE 5)

- `LOG_FORMAT=json` → logs estructurados JSON (recomendado en Railway); `text` por defecto.
- Los errores (ERROR+) se reenvían a Telegram con throttle (`ERROR_ALERT_COOLDOWN_SECONDS`, 15 min por origen por defecto). Un Telegram caído nunca bloquea el bot.
- `HEARTBEAT_INTERVAL_SECONDS` (300 por defecto): latido con uptime y modo en los logs; `HEARTBEAT_TELEGRAM_HOURS` (0 = desactivado) añade un aviso periódico por Telegram.

## Subir a GitHub

```bash
git init
git add .
git commit -m "Bot de pumps con Trust Score y dashboard"
git branch -M main
git remote add origin https://github.com/TU_USUARIO/TU_REPO.git
git push -u origin main
```

`.gitignore` ya excluye `.env` y las bases de datos. Comprueba con `git status` que `.env` no aparece antes de hacer commit.

## Desplegar en Railway

1. Sube el proyecto a GitHub (paso anterior).
2. En Railway: **New Project → Deploy from GitHub repo** y elige el repositorio. Railway detecta el `Dockerfile` y lo construye solo.
3. En la pestaña **Variables** del servicio añade `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID`. Recomendado: `DASHBOARD_PASSWORD`. El resto es opcional (todas las variables de `.env.example` valen).
4. **Crea un volumen** (clic derecho en el lienzo del proyecto → Volume, conéctalo al servicio) con ruta de montaje `/data`. El bot detecta el volumen y guarda ahí `bot_history.db`. Sin volumen, el historial se borra en cada despliegue y las estadísticas nunca llegan a acumularse.
5. En **Settings → Networking → Generate Domain** para abrir el dashboard desde el navegador (Railway le asigna el puerto).
6. Mira **Deployments → Logs**: debe aparecer `Base de datos lista: /data/bot_history.db` y, en Telegram, el mensaje «Bot de pumps MEXC/BingX iniciado».

Si Telegram falla al arrancar, el proceso termina con un mensaje claro en los logs; Railway reinicia el servicio (`railway.json`: `restartPolicyType=ALWAYS`, apagado limpio con SIGTERM). Si los logs muestran errores 403 o 451 de los exchanges, prueba a cambiar la región del servicio en Settings.

Checklist de despliegue y de emergencia: ver `PROGRESO.md` (FASE 6).

## Afinar con datos reales

Los umbrales son un punto de partida, **no están validados**. El bot guarda cada señal (también las trampas no avisadas) y, 24 h después, comprueba con velas reales si el precio tocó antes +10% o -5%. Tras unos días mira `--stats` o la tabla «Resultados medidos» del dashboard: si PUMP no sale claramente mejor que TRAMPA, o el stop salta más que el objetivo, sube `MIN_SCORE` / `MIN_RVOL` o no te fíes de la señal. Lo mismo vale para el Trust Score: no hay evidencia de que prediga nada hasta que lo midas aquí.

## Archivos

- `main.py`: bucle, comandos, arranque del dashboard, cableado de la ejecución y apagado limpio SIGTERM
- `config.py`: ajustes validados al arrancar con pydantic-settings (`.env` o variables de Railway)
- `exchanges.py`: datos de MEXC, BingX y CoinGecko
- `detectors.py`: candidatas y puntuación (delegan en `strategy.py`)
- `strategy.py`: señal pura sobre velas CERRADAS — mismo código en vivo y backtest
- `onchain.py`: DexScreener, GoPlus y Trust Score
- `notify.py`: mensajes de Telegram (formato y envío)
- `commands.py`: comandos de Telegram restringidos a tu chat ID
- `storage.py`: historial, resultados, consultas del dashboard y estado de ejecución (órdenes/posiciones/eventos)
- `execution.py`: capa de ejecución de BingX (idempotencia, SL verificado, reconciliación, reintentos)
- `risk.py`: sizing por riesgo fijo, caps, kill switches y filtros (FASE 2)
- `sim_exchange.py`: exchange BingX simulado (DRY_RUN y tests)
- `logging_setup.py`: logs estructurados, alertas de error a Telegram y heartbeat
- `backtest.py`, `experiments.py`: backtest honesto y rejilla de hipótesis (FASES 3-4)
- `lsr_strategy.py`: port del Pine "Liquidity Sweep Reversal PRO V6" (SOLO backtest; evaluada y rechazada en E12)
- `paper_compare.py`: comparación paper vs backtest con heurísticas de desviación (FASE 6)
- `dashboard.py`, `index.html`, `style.css`, `script.js`: dashboard web
- `Dockerfile`, `railway.json`, `pyproject.toml`, `requirements.txt`: despliegue y herramientas
- `test_core.py`, `test_execution.py`, `test_risk.py`, `test_commands.py`, `test_backtest.py`, `test_paper_compare.py`: pruebas sin red (`python -m pytest`)
- `CHECKLISTS.md`: gate de paso a real, despliegue y emergencia (FASE 6)
- `AUDITORIA.md`, `PROGRESO.md`, `EXPERIMENTOS.md`, `BACKTEST_REPORT.md`, `.clinerules/reglas.md`: proceso del encargo por fases

Todo está en una sola carpeta, sin subcarpetas. Los archivos que empiezan por punto (`.gitignore`, `.env.example`, `.dockerignore`) están ocultos en algunos sistemas: actívalos en el explorador si no los ves.

## Limitaciones

- Necesita estar en marcha para cazar arrancadas (los primeros minutos no tiene referencia).
- La seguridad on-chain solo cubre tokens EVM con par en un DEX. Para Solana y para monedas que solo existen en el exchange no hay Trust Score (se muestra «Sin datos on-chain»).
- GoPlus y DexScreener son APIs gratuitas con límites no garantizados. Las respuestas se guardan en memoria (10 min y 6 h) para no repetir consultas; si fallan, el bot sigue sin esos datos.
- Las acciones y divisas tokenizadas se filtran por nombre y etiquetas; alguna podría colarse.
- El volumen de los exchanges puede estar inflado; el bot solo lo advierte cuando es desproporcionado frente al libro de órdenes.
- Si un exchange cambia su API, actualiza `ccxt` (`pip install -U ccxt`).

## Aviso

Herramienta informativa, no es asesoramiento financiero. Muchos pumps se desploman en minutos.
