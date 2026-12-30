"""Comparación paper-trading vs backtest (FASE 6).

Lee las posiciones CERRADAS del libro del bot (tabla `positions` de storage,
escrita por el executor real o simulado) y calcula las mismas métricas que el
backtest: expectancy en R, profit factor, win rate, drawdown del PnL realizado,
frecuencia de trades y desglose por motivo de cierre / símbolo.

Si existe una referencia del backtest (JSON con trades/days/win_rate/
expectancy_r), compara y señala desviaciones con heurísticas conservadoras.
La comparación es ORIENTATIVA: el paper y el backtest no ven el mismo universo
exacto (el backtest usa velas 5m cerradas y caps de portfolio; el paper opera
con el flujo real de señales y libro), pero una divergencia grande exige
explicación ANTES de pasar a real (regla 10).

Uso:
  python paper_compare.py                      # informe desde bot_history.db
  python paper_compare.py --since-days 28      # solo las últimas 4 semanas
  python paper_compare.py --ref-json ref.json  # comparar contra backtest
  python paper_compare.py --json-out paper.json
"""
import argparse
import json
import logging
import sqlite3
import statistics
import time
from contextlib import closing
from datetime import datetime, timezone

import storage

logger = logging.getLogger("paper_compare")


def load_closed_positions(db_path: str = None, since_ts: float = None) -> list:
    """Posiciones CERRADAS del libro del bot (ordenadas por cierre)."""
    sql = ("SELECT symbol, side, amount, entry_price, exit_price, sl_price, tp_price, "
           "realized_pnl, close_reason, opened_ts, closed_ts "
           "FROM positions WHERE status='CLOSED'")
    params = ()
    if since_ts is not None:
        sql += " AND closed_ts>=?"
        params = (since_ts,)
    sql += " ORDER BY closed_ts"
    with closing(sqlite3.connect(db_path or storage.DB_PATH, timeout=15)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def summarize(closed: list) -> dict:
    """Métricas del paper sobre posiciones cerradas. Función pura."""
    trades = []
    for pos in closed:
        entry, exit_ = pos.get("entry_price") or 0.0, pos.get("exit_price") or 0.0
        amount = pos.get("amount") or 0.0
        pnl = pos.get("realized_pnl")
        if pnl is None:
            pnl = ((exit_ - entry) if pos.get("side") == "long" else (entry - exit_)) * amount
        sl = pos.get("sl_price")
        risk_usd = amount * abs(entry - sl) if sl else None
        trades.append({
            "symbol": pos["symbol"], "pnl": float(pnl), "risk_usd": risk_usd,
            "r": (float(pnl) / risk_usd) if risk_usd else None,
            "reason": pos.get("close_reason") or "?",
            "hold_h": ((pos.get("closed_ts") or 0) - (pos.get("opened_ts") or 0)) / 3600.0,
            "closed_ts": pos.get("closed_ts") or 0.0})
    if not trades:
        return {"trades": 0, "net_pnl": 0.0, "win_rate": 0.0, "profit_factor": None,
                "expectancy_r": None, "max_dd_pnl": 0.0, "avg_hold_hours": 0.0,
                "trades_per_day": 0.0, "by_reason": {}, "by_symbol": {}}
    pnls = [t["pnl"] for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    gross_win, gross_loss = sum(wins), -sum(losses)
    rs = [t["r"] for t in trades if t["r"] is not None]
    # Drawdown sobre el PnL realizado ACUMULADO (ignora no realizados: el paper
    # real sí los tiene; aquí es aproximación simple y conservadora).
    cum = peak = 0.0
    max_dd = 0.0
    for pnl in pnls:
        cum += pnl
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
    span_days = (max(1.0, (trades[-1]["closed_ts"] - trades[0]["closed_ts"]) / 86400.0)
                 if len(trades) > 1 else 1.0)
    by_reason, by_symbol = {}, {}
    for t in trades:
        by_reason.setdefault(t["reason"], []).append(t["pnl"])
        by_symbol.setdefault(t["symbol"], []).append(t["pnl"])
    return {
        "trades": len(trades),
        "net_pnl": sum(pnls),
        "win_rate": len(wins) / len(trades) * 100.0,
        "profit_factor": (gross_win / gross_loss) if gross_loss > 0
                         else (float("inf") if gross_win > 0 else None),
        "expectancy_r": statistics.mean(rs) if rs else None,
        "max_dd_pnl": max_dd,
        "avg_hold_hours": statistics.mean(t["hold_h"] for t in trades),
        "trades_per_day": len(trades) / span_days,
        "by_reason": {k: {"n": len(v), "pnl": sum(v)} for k, v in by_reason.items()},
        "by_symbol": {k: {"n": len(v), "pnl": sum(v)} for k, v in by_symbol.items()}}


def compare(paper: dict, ref: dict) -> list:
    """Compara paper vs backtest. Devuelve [(métrica, paper, ref, veredicto)]."""
    rows = []

    def fmt(v):
        if v is None:
            return "—"
        if v == float("inf"):
            return "∞"
        return f"{v:+.2f}" if isinstance(v, float) else str(v)

    def add(name, pv, rv, verdict):
        rows.append((name, fmt(pv), fmt(rv), verdict))

    # Trades/día: el backtest filtra con velas cerradas y caps; el paper ve el
    # flujo real. Divergencia >3x o <1/3 -> investigar universo/filtros.
    if ref.get("trades") and ref.get("days"):
        ref_tpd = ref["trades"] / max(1.0, ref["days"])
        ratio = paper["trades_per_day"] / ref_tpd if ref_tpd else None
        if ratio is None:
            verdict = "sin referencia"
        elif ratio > 3 or ratio < 1 / 3:
            verdict = f"⚠️ diverge {ratio:.1f}x — investigar universo/filtros"
        else:
            verdict = f"ok ({ratio:.1f}x)"
        add("trades/día", paper["trades_per_day"], ref_tpd, verdict)
    if ref.get("win_rate") is not None:
        diff = paper["win_rate"] - ref["win_rate"]
        verdict = ("⚠️ |Δ|>15 pp — investigar" if abs(diff) > 15
                   else f"ok (Δ {diff:+.1f} pp)")
        add("win rate %", paper["win_rate"], ref["win_rate"], verdict)
    if ref.get("expectancy_r") is not None and paper["expectancy_r"] is not None:
        diff = paper["expectancy_r"] - ref["expectancy_r"]
        if paper["expectancy_r"] <= 0 < ref["expectancy_r"]:
            verdict = "🚨 paper EN PÉRDIDAS y backtest positivo — NO pasar a real"
        elif abs(diff) > 0.15:
            verdict = f"⚠️ |Δ|>0.15R — investigar (Δ {diff:+.3f}R)"
        else:
            verdict = f"ok (Δ {diff:+.3f}R)"
        add("expectancy R", paper["expectancy_r"], ref["expectancy_r"], verdict)
    return rows


def report(paper: dict, rows: list, since_days: float) -> str:
    lines = ["# Paper vs backtest (FASE 6)", ""]
    if since_days > 0:
        lines.append(f"Ventana: últimos {since_days:g} días. ")
    if paper["trades"] == 0:
        lines.append("**No hay posiciones cerradas todavía.** El paper-trading necesita "
                     "señales reales: deja el bot en DRY_RUN (ENABLE_TRADING=true) el "
                     "tiempo necesario (mínimo 4 semanas) y vuelve a ejecutar esto.")
        return "\n".join(lines)
    pf = paper["profit_factor"]
    exp = "—" if paper["expectancy_r"] is None else f"{paper['expectancy_r']:+.3f}R"
    pf_s = "∞" if pf == float("inf") else (f"{pf:.2f}" if pf else "—")
    lines += [
        f"- Trades cerrados: **{paper['trades']}** ({paper['trades_per_day']:.2f}/día)",
        f"- PnL neto realizado: **{paper['net_pnl']:+.2f} USDT** · drawdown del realizado: "
        f"{paper['max_dd_pnl']:.2f} USDT",
        f"- Win rate: {paper['win_rate']:.1f}% · PF: {pf_s} · expectancy: {exp}",
        f"- Tenencia media: {paper['avg_hold_hours']:.1f} h",
        "",
        "## Cierres por motivo",
        ""]
    for reason, info in sorted(paper["by_reason"].items()):
        lines.append(f"- {reason}: {info['n']} × {info['pnl']:+.2f} USDT")
    lines += ["", "## Por símbolo", ""]
    for symbol, info in sorted(paper["by_symbol"].items(), key=lambda kv: -kv[1]["n"]):
        lines.append(f"- {symbol}: {info['n']} × {info['pnl']:+.2f} USDT")
    if rows:
        lines += ["", "## Comparación con el backtest (referencia)", "",
                  "| Métrica | Paper | Backtest | Veredicto |", "|---|---|---|---|"]
        lines += [f"| {a} | {b} | {c} | {d} |" for a, b, c, d in rows]
        lines += ["", "Desviaciones grandes exigen explicación ANTES de dinero real "
                    "(regla 10). El paper y el backtest no ven el mismo flujo exacto.",
                  "", f"Generado: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}"]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Comparar paper-trading con el backtest")
    parser.add_argument("--since-days", type=float, default=0,
                        help="ventana en días hacia atrás (0 = todo el histórico)")
    parser.add_argument("--ref-json", default="", help="JSON de referencia del backtest")
    parser.add_argument("--json-out", default="", help="escribir métricas del paper en JSON")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    since_ts = time.time() - args.since_days * 86400 if args.since_days > 0 else None
    closed = load_closed_positions(since_ts=since_ts)
    paper = summarize(closed)
    ref = {}
    if args.ref_json:
        with open(args.ref_json, encoding="utf-8") as fh:
            ref = json.load(fh)
    rows = compare(paper, ref) if ref else []
    print(report(paper, rows, args.since_days))
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(paper, fh, indent=2, ensure_ascii=False, default=str)
        print(f"\n(métricas escritas en {args.json_out})")


if __name__ == "__main__":
    main()
