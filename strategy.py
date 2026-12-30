"""Señal de trading pura (FASE 3): EL MISMO CÓDIGO en vivo y en backtest.

Diseño (AUDITORIA.md, defecto C2): la señal se calcula SOLO con velas CERRADAS.
El código anterior usaba la vela aún en formación (m5[-1] en curso), lo que
repintaba la puntuación durante la vela y hacía imposible un backtest honesto.
Ahora detectors.analyze (vivo) y backtest.py (backtest) llaman a compute_signal
con la misma semántica: la ventana termina en la última vela cerrada.

Entradas no reproducibles históricamente (libro de órdenes y confirmación
multi-exchange) son parámetros opcionales:
- book=None (backtest): se usa un libro neutral. El componente buy_share puntúa
  0 y se omiten los riesgos de profundidad/spread. La escala sigue siendo 0-100
  pero el máximo del backtest es 80 (libro 10 + confirmado 10): la señal del
  backtest es MÁS ESTRICTA que la en vivo. La asimetría es conservadora y se
  documenta en el informe.
- confirmed=False (backtest solo-BingX): 0 puntos.

candidate_from_candles es el análogo honesto del filtro de candidatas en vivo
(select_candidates usa tickers): reproducible desde velas históricas.
"""
from statistics import median

from config import MAX_DROP_FROM_HIGH_PCT, MAX_SPREAD_PCT, MIN_DEPTH_USD, MIN_RVOL, MIN_SCORE

# Libro neutral para backtest: profundidad "infinita" (sin riesgo de libro fino)
# y compra/venta equilibradas (buy_share 0.5 -> 0 puntos en ese componente).
NEUTRAL_BOOK = {"bid_usd": 1e12, "ask_usd": 1e12, "spread_pct": 0.0}


def _clamp(x: float) -> float:
    return max(0.0, min(1.0, x))


def indicators(m5: list, h1: list) -> dict:
    """m5: velas de 5 min (3 h). h1: velas de 1 h (hasta 200). TODAS cerradas."""
    last = m5[-1][4]
    def usd(c):
        return c[5] * c[4]
    recent = m5[-12:]
    baseline = median(usd(c) for c in h1[:-1]) if len(h1) >= 25 else 0

    flow = volume = 0.0
    for _, _, high, low, close, vol in recent:
        if high > low:
            flow += ((close - low) - (high - close)) / (high - low) * vol
            volume += vol
    _, o, h, lo, c, _ = max(recent, key=lambda k: k[5])  # vela con más volumen
    total = sum(k[5] for k in m5)
    vwap = sum((k[2] + k[3] + k[4]) / 3 * k[5] for k in m5) / total if total else last
    top = max(k[2] for k in h1[-24:] + recent)
    window = h1[-15:]
    ranges = [max(k[2] - k[3], abs(k[2] - p[4]), abs(k[3] - p[4]))
              for p, k in zip(window, window[1:], strict=False)]
    return {
        "price": last,
        "chg_15m": (last / m5[-4][4] - 1) * 100,
        "chg_1h": (last / m5[-13][4] - 1) * 100,
        "rvol": sum(map(usd, recent)) / baseline if baseline else None,  # volumen 1h vs normal
        "from_high": (last / top - 1) * 100,
        "vs_vwap": (last / vwap - 1) * 100,
        "cmf": flow / volume if volume else 0.0,  # >0 compras, <0 ventas
        "rejection": h > lo and (h - max(o, c)) / (h - lo) > 0.6,
        "atr_pct": sum(ranges) / len(ranges) / last * 100 if ranges else None,
        "new_listing": len(h1) < 168,
    }


def evaluate(ind: dict, book: dict, change_24h: float, volume_usd: float, funding, confirmed: bool):
    """Devuelve (puntuación 0-100, tipo, riesgos graves, avisos). Idéntico al
    código original de detectors.py (movido aquí para que sea el único sitio)."""
    depth = min(book["bid_usd"], book["ask_usd"])
    both = book["bid_usd"] + book["ask_usd"]
    buy_share = book["bid_usd"] / both if both else 0
    rvol = ind["rvol"] or 0
    score = round(
        30 * _clamp(rvol / 8)
        + 15 * _clamp(ind["chg_1h"] / 8)
        + 10 * _clamp(ind["chg_15m"] / 3)
        + (10 if ind["from_high"] > -3 else 5 if ind["from_high"] > -7 else 0)
        + 15 * _clamp(ind["cmf"] / 0.3)
        + 10 * _clamp((buy_share - 0.5) / 0.15)
        + (10 if confirmed else 0))

    risks = []
    if depth < MIN_DEPTH_USD:
        risks.append(f"Libro muy fino: ${depth:,.0f} a ±2%")
    if book["spread_pct"] > MAX_SPREAD_PCT:
        risks.append(f"Spread ancho: {book['spread_pct']:.2f}%")
    if ind["rejection"] and ind["cmf"] < 0:
        risks.append("Rechazo con volumen (mecha superior larga)")
    faded = ind["from_high"] < -MAX_DROP_FROM_HIGH_PCT

    warnings = []
    if faded:
        warnings.append(f"Ya cae {-ind['from_high']:.0f}% desde el máximo")
    if change_24h > 100:
        warnings.append("Muy extendido: más de 100% en 24h")
    if funding and funding > 0.001:
        warnings.append(f"Longs saturados: funding {funding * 100:.2f}%")
    if ind["new_listing"]:
        warnings.append("Listada hace menos de 7 días")
    if ind["cmf"] < 0:
        warnings.append("Presión vendedora en la última hora")
    if depth and volume_usd / depth > 500:
        warnings.append("Volumen 24h desproporcionado al libro: posible volumen inflado")

    if risks:
        kind = "TRAMPA"
    elif faded:
        kind = "AGOTADO"
    elif score >= MIN_SCORE and rvol >= MIN_RVOL and ind["chg_1h"] > 0:
        kind = "PUMP"
    else:
        kind = "DEBIL"
    return score, kind, risks, warnings


def compute_signal(m5, h1, book=None, confirmed=False, change_24h=0.0,
                   volume_usd=0.0, funding=None):
    """Señal sobre velas CERRADAS. m5/h1: listas [ts,o,h,l,c,v] SIN la vela en
    curso. Devuelve None si no hay historial suficiente; si no, dict con score,
    kind, risks, warnings e ind (indicadores). Función pura: determinista,
    sin red ni E/S. La usan detectors.analyze (vivo) y backtest.py (backtest)."""
    if len(m5) < 13 or len(h1) < 2:
        return None
    ind = indicators(m5, h1)
    score, kind, risks, warnings = evaluate(
        ind, book if book is not None else NEUTRAL_BOOK,
        change_24h, volume_usd, funding, confirmed)
    return {"score": score, "kind": kind, "risks": risks, "warnings": warnings, "ind": ind}


def candidate_from_candles(m5, h1, min_change_24h, min_change_short,
                           min_volume_usd, short_window_minutes=10):
    """Filtro de candidatas reproducible desde velas (el backtest no tiene
    tickers ni PriceHistory). Devuelve (es_candidata, change_24h, volume_usd,
    move_corto). change_24h ≈ close vs close de hace 24 velas de 1h;
    volume_usd ≈ suma de volumen citado de las últimas 24 h;
    move_corto ≈ close vs close de hace short_window_minutes/5 velas de 5m."""
    if len(m5) < 3 or len(h1) < 25:
        return False, 0.0, 0.0, 0.0
    last_close = m5[-1][4]
    ref_24h = h1[-25][4]
    change_24h = (last_close / ref_24h - 1) * 100 if ref_24h else 0.0
    candles_24h = m5[-288:] if len(m5) >= 288 else m5
    volume_usd = sum(c[5] * c[4] for c in candles_24h)
    n_short = max(1, int(short_window_minutes // 5))
    ref_short = m5[-1 - n_short][4] if len(m5) > n_short else 0.0
    move = (last_close / ref_short - 1) * 100 if ref_short else 0.0
    es_candidata = (volume_usd >= min_volume_usd
                    and (change_24h >= min_change_24h or move >= min_change_short))
    return es_candidata, change_24h, volume_usd, move
