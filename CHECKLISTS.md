# Checklists de despliegue y emergencia (FASE 6)

Estado honesto al 2026-12-29: **la ventaja estadística de la señal NO está
demostrada** (Fase 3/4: muestra insuficiente, veredicto negativo/no concluyente).
El dinero real está **bloqueado** hasta cumplir los gates de abajo. Nada de
esto autoriza a activarlo por iniciativa propia: cada gate lo levanta el usuario
con datos delante.

## A. Gate de paso a real (orden estricto — no se salta pasos)

1. [ ] **Señal validada**: ≥6 meses de velas 5m (acumulación propia en DRY_RUN o
       proveedor externo), rejilla de hipótesis re-ejecutada con
       out-of-sample genuino y **≥200 trades OOS**, PF ≥ 1.3, max DD ≤ 20 %,
       expectativa > 0 (mínimos FASE 4). Si no se cumple: NO hay real, punto.
2. [ ] **Verificación VST con claves privadas** (solo lectura primero):
       `BINGX_VST=true` + claves de demo → `python main.py --verify-bingx --vst`.
       Depois: comisiones taker/maker REALES de BingX → actualizar
       `BACKTEST_TAKER_FEE_PCT`/`BACKTEST_MAKER_FEE_PCT` y re-ejecutar backtest.
       También: precio de liquidación real vs `SL_LIQ_SAFETY_RATIO`, modo
       hedge/one-way (`set_position_mode`), `contractSize` y precisiones.
3. [ ] **Paper-trading ≥ 4 semanas** en Railway con `ENABLE_TRADING=true`,
       `DRY_RUN=true` (nunca órdenes reales) y el volumen creado:
       - [ ] heartbeat visible en logs y aviso de arranque en Telegram
       - [ ] reconciliación periódica sin discrepancias sin explicar
       - [ ] sin posición sin SL verificado en ningún momento (`/status`)
       - [ ] estado sobreviviendo a un redeploy (mira `positions` antes/después)
4. [ ] **Comparación paper vs backtest**: `python paper_compare.py --since-days 28`
       (+ `--ref-json` con las métricas del backtest). Desviaciones grandes
       (🚨/⚠️) exigidas explicadas ANTES de continuar (regla 10).
5. [ ] **Real con tamaño mínimo**: solo con OK explícito del usuario y gates
       anteriores en verde. `ENABLE_TRADING=true`, `DRY_RUN=false`,
       `TRADE_NOTIONAL_USD` mínimo que permita BingX, `MAX_LEVERAGE` bajo.
6. [ ] **Subida de tamaño solo por métricas**: revisar semanalmente; si expectancy
       o PF degradan de forma sostenida (p. ej. 3 semanas negativas o DD >
       `MAX_DRAWDOWN_PCT`), volver a tamaño mínimo o parar. Nunca "recuperar"
       subiendo tamaño.

## B. Checklist de despliegue en Railway

1. [ ] Repo en GitHub con `.env` EXCLUIDO (`.gitignore` lo cubre; verifica con
       `git status` que no aparece).
2. [ ] New Project → Deploy from GitHub repo (detecta `Dockerfile`).
3. [ ] Variables: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `DASHBOARD_PASSWORD`,
       `LOG_FORMAT=json`, `HEARTBEAT_INTERVAL_SECONDS=300`. El resto por defecto
       (`.env.example` documenta todas). **Nunca** `ENABLE_TRADING=true` +
       `DRY_RUN=false` sin haber pasado el gate A.
4. [ ] **Volumen creado y montado** (p. ej. `/data`): sin él, `bot_history.db` y
       `sim_state.db` se pierden en cada despliegue.
5. [ ] Networking → Generate Domain (dashboard; `/health` sin contraseña).
6. [ ] Logs del primer despliegue: `Base de datos lista: /data/...`, mensaje de
       arranque en Telegram, heartbeat cada 5 min, sin ERROR.
7. [ ] Probar `/status` y `/pause`+`/resume` desde TU chat ID.
8. [ ] Probar el apagado: redeploy manual → el log debe mostrar "Bot detenido
       limpiamente" tras SIGTERM y las posiciones conservan SL/TP.

## C. Checklist de emergencia (qué hacer, en orden)

**Parada total (recomendada ante cualquier duda):**
1. [ ] Telegram `/pause` (deja de abrir; lo abierto mantiene SL/TP) — o
2. [ ] Railway → Settings → desactivar el servicio / `Disable` del deploy, o
       borrar `TELEGRAM_BOT_TOKEN` y redeployar (el arranque fallará de forma
       segura sin operar).

**Cierre de todo:**
3. [ ] Telegram `/close_all` → `/close_all confirm` en 60 s (solo tu chat ID).
4. [ ] Verificar en la app de BingX que no queda posición ni orden reduceOnly.

**Si el bot no responde / Railway caído:**
5. [ ] Entrar en la app de BingX y cerrar posiciones manualmente (tienen SL/TP
       adjuntos en el exchange: el peor caso ya está protegido).
6. [ ] Cancelar órdenes abiertas manualmente.

**Si hay pérdida diaria o drawdown descontrolado:**
7. [ ] Los kill switches (`MAX_DAILY_LOSS_PCT`, `MAX_DRAWDOWN_PCT`) detienen
       aperturas automáticamente y NOTIFICAN por Telegram; NO reinicies con
       `/resume` sin entender la causa.
8. [ ] Revisar logs (JSON en Railway): heartbeat presente = proceso vivo;
       busca `kind=trade_close`, `reconcile_closed`, errores CRITICAL.
9. [ ] El estado está en el volumen (`positions`/`orders`/`risk_state`): un
       redeploy NO lo borra. No borres el volumen.

**Después de cualquier incidente:**
10. [ ] Anotar en `EXPERIMENTOS.md`/`PROGRESO.md` qué pasó y por qué.
11. [ ] No reactivar trading hasta explicar la causa raíz.

## D. Reglas que NUNCA cambian (de .clinerules/reglas.md)

- DRY_RUN=true por defecto; claves solo por variables de entorno.
- Ningún cambio de estrategia sin comparar antes/después con backtest.
- Si la estrategia pierde dinero, se dice claro; no se maquilla.
- El SL siempre en el exchange y verificado; si no se puede verificar, cerrar.