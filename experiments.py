"""Runner de experimentos de la FASE 4 (ver EXPERIMENTOS.md).

Cada hipótesis se ejecuta como subproceso de `backtest.py --offline
--summary-json` con overrides de filtros vía variables de entorno (config.py
los lee en el import). La señal es UNA sola (strategy.py): los experimentos
solo mueven umbrales, nunca la lógica. Todo se registra en EXPERIMENTOS.md.

Uso:  python experiments.py
Requiere: histórico cacheado (backtest_cache.db) de los 15 símbolos del
universo (ver EXPERIMENTOS.md). Sin red.
"""
import json
import os
import subprocess
import sys

SYMBOLS = ("BTC/USDT:USDT,ETH/USDT:USDT,ZEC/USDT:USDT,SOL/USDT:USDT,"
           "MAGMA/USDT:USDT,HYPE/USDT:USDT,XRP/USDT:USDT,STRK/USDT:USDT,"
           "NEAR/USDT:USDT,BNB/USDT:USDT,INJ/USDT:USDT,1000PEPE/USDT:USDT,"
           "LINK/USDT:USDT,DOGE/USDT:USDT,AAVE/USDT:USDT")

#Overrides de filtros por hipótesis (None = valor por defecto de config.py).
#Una hipótesis a la vez (regla de la Fase 4); al final se prueba la combinación
#de las que hayan mejorado cada eje.
EXPERIMENTS = [
    ("E0_baseline", {}),
    ("E1_score_55", {"MIN_SCORE": "55"}),
    ("E2_score_50", {"MIN_SCORE": "50"}),
    ("E3_rvol_2.5", {"MIN_RVOL": "2.5"}),
    ("E4_rvol_2", {"MIN_RVOL": "2"}),
    ("E5_cambio_corto_4", {"MIN_CHANGE_SHORT": "4"}),
    ("E6_cambio_corto_3", {"MIN_CHANGE_SHORT": "3"}),
    ("E7_cambio_24h_12", {"MIN_CHANGE_24H": "12"}),
    ("E8_cambio_24h_10", {"MIN_CHANGE_24H": "10"}),
    # Zona estable del umbral de score (no el pico del optimizador) y
    # comprobación de que la relajación de rvol no aporta nada (E3/E4 idénticos
    # al baseline: con rvol<3 el score nunca llega al umbral de todas formas).
    ("E9_score_52", {"MIN_SCORE": "52"}),
    ("E10_score_57", {"MIN_SCORE": "57"}),
    ("E11_score_55_rvol_2.5", {"MIN_SCORE": "55", "MIN_RVOL": "2.5"}),
]


def run(name: str, overrides: dict):
    env = dict(os.environ)
    env.update(overrides)
    proc = subprocess.run(
        [sys.executable, "backtest.py", "--offline", "--summary-json",
         "--symbols", SYMBOLS, "--days-back", "45",
         "--days-per-regime", "28", "--min-regime-days", "10"],
        capture_output=True, text=True, env=env, encoding="utf-8", errors="replace")
    line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("SUMMARY_JSON ")), None)
    if line is None:
        return name, {"error": (proc.stderr or proc.stdout)[-400:]}
    return name, json.loads(line[len("SUMMARY_JSON "):])


def main():
    results = []
    for name, overrides in EXPERIMENTS:
        print(f"== {name} {overrides}", flush=True)
        results.append(run(name, overrides))
    print("\n| Experimento | Trades full | Neto % full | Expect. R | PF | Max DD % | "
          "Trades OOS | Neto % OOS | Expect. R OOS |")
    print("|---|---|---|---|---|---|---|---|---|")
    for name, r in results:
        if "error" in r:
            print(f"| {name} | ERROR: {r['error'][:80]} | | | | | | | |")
            continue
        f, o = r["full"], r["oos"]
        print(f"| {name} | {f['trades']} | {f['net_pct']:+.2f} | {f['expectancy_r']:+.3f} | "
              f"{f['pf']} | {f['max_dd_pct']:.1f} | {o['trades']} | {o['net_pct']:+.2f} | "
              f"{o['expectancy_r']:+.3f} |")


if __name__ == "__main__":
    main()
