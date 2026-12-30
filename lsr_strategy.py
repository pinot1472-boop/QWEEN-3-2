"""Liquidity Sweep Reversal (LSR) — port fiel a Python del Pine Script.

Fuente: "Liquidity Sweep Reversal PRO V6" (© ReubenMiles, MPL-2.0).
Semántica de Pine reproducida EXACTAMENTE (testejada en test_lsr_strategy.py):
- ta.pivothigh/ta.pivotlow con swingLen a cada lado: el pivot de la vela j SOLO
  se conoce en la vela j+swingLen (retardo de confirmación; sin lookahead).
- Nivel BSL (encima) / SSL (debajo) activo hasta que se barre:
  BSL: high > nivel y close < nivel  -> sweep bajista (candidato SELL/short).
  SSL: low  < nivel y close > nivel  -> sweep alcista  (candidato BUY/long).
  El nivel se elimina al barerse (como el Pine borra línea/label).
- Confirmación de vela en la barra del sweep: engulfing, mecha de rechazo
  (>= 1.5x cuerpo) o "Reclaim Only" (siempre true).
- Cooldown de N velas entre señales (estricto: bar_index - ultima > cooldown).
- Filtros opcionales EMA (close>ema para BUY) y RSI (Wilder, como ta.rsi),
  desactivados por defecto igual que el Pine.
- Solo velas CERRADAS: equivale a barstate.isconfirmed del Pine.

Diferencias documentadas con el Pine (sin impacto en señales):
- Sin líneas/labels/dashboard (solo precios y señales).
- Si una misma vela barriera BSL y SSL a la vez, se prioriza SELL (el Pine
  evalúa el bloque BSL primero; el motor de órdenes admite una posición/símbolo).
- maxLevels por lado: se descarta el nivel más antiguo al exceder (igual).
"""


CONFIRMATIONS = ("Engulfing or Rejection", "Engulfing Only", "Rejection Only", "Reclaim Only")


class LsrConfig:
    """Parámetros del LSR (mismos defaults que los inputs del Pine V6)."""

    def __init__(self, swing_len=8, max_levels=12, confirmation="Engulfing or Rejection",
                 cooldown=5, use_ema=False, ema_len=50, use_rsi=False,
                 buy_rsi=50, sell_rsi=50):
        if confirmation not in CONFIRMATIONS:
            raise ValueError(f"confirmation debe ser una de {CONFIRMATIONS}")
        self.swing_len = int(swing_len)
        self.max_levels = int(max_levels)
        self.confirmation = confirmation
        self.cooldown = int(cooldown)
        self.use_ema = bool(use_ema)
        self.ema_len = int(ema_len)
        self.use_rsi = bool(use_rsi)
        self.buy_rsi = int(buy_rsi)
        self.sell_rsi = int(sell_rsi)


def ema_series(closes, length):
    """ta.ema de Pine: sembrado con la SMA de las primeras `length` velas;
    antes, None (en Pine sería na y la condición del filtro falla)."""
    out = [None] * len(closes)
    if length < 1 or len(closes) < length:
        return out
    alpha = 2.0 / (length + 1)
    out[length - 1] = sum(closes[:length]) / length
    for i in range(length, len(closes)):
        out[i] = alpha * closes[i] + (1 - alpha) * out[i - 1]
    return out


def rsi_series(closes, length):
    """ta.rsi de Pine: suavizado Wilder (RMA); primer valor en el índice length."""
    out = [None] * len(closes)
    if length < 1 or len(closes) < length + 1:
        return out
    gains = losses = 0.0
    avg_g = avg_l = None
    for i in range(1, len(closes)):
        change = closes[i] - closes[i - 1]
        gain, loss = max(change, 0.0), max(-change, 0.0)
        if i <= length:
            gains += gain
            losses += loss
            if i == length:
                avg_g, avg_l = gains / length, losses / length
        else:
            avg_g = (avg_g * (length - 1) + gain) / length
            avg_l = (avg_l * (length - 1) + loss) / length
        if avg_g is not None:
            out[i] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    return out


def is_bull_engulf(o, c, po, pc):
    return c > o and pc < po and o <= pc and c >= po


def is_bear_engulf(o, c, po, pc):
    return c < o and pc > po and o >= pc and c <= po


def is_bull_reject(o, h, lo, c):
    body = abs(c - o)
    return c > o and body > 0 and (min(o, c) - lo) >= body * 1.5


def is_bear_reject(o, h, lo, c):
    body = abs(c - o)
    return c < o and body > 0 and (h - max(o, c)) >= body * 1.5


class LSRState:
    """Máquina de estados por símbolo: una vela CERRADA a la vez (el vivo y el
    backtest usan EXACTAMENTE esta clase). on_bar devuelve 'BUY'/'SELL'/None."""

    def __init__(self, cfg: LsrConfig = None):
        self.cfg = cfg or LsrConfig()
        self._hist = []          # [(o, h, l, c)] de velas cerradas, en orden
        self.bsl = []            # precios de nivel (más nuevos al final)
        self.ssl = []
        self.last_signal_bar = None

    def on_bar(self, o, h, lo, c, ema=None, rsi=None):
        cfg = self.cfg
        self._hist.append((o, h, lo, c))
        i = len(self._hist) - 1
        # 1) pivotes confirmados EN ESTA vela (retardo = swingLen, como ta.pivot*)
        if i >= 2 * cfg.swing_len:
            p = i - cfg.swing_len
            left = self._hist[p - cfg.swing_len: i + 1]
            highs = [x[1] for x in left]
            lows = [x[2] for x in left]
            pivot_high = self._hist[p][1]
            pivot_low = self._hist[p][2]
            others_h = highs[:cfg.swing_len] + highs[cfg.swing_len + 1:]
            others_l = lows[:cfg.swing_len] + lows[cfg.swing_len + 1:]
            if others_h and pivot_high > max(others_h):   # estricto, como Pine
                self._push(self.bsl, pivot_high, cfg.max_levels)
            if others_l and pivot_low < min(others_l):
                self._push(self.ssl, pivot_low, cfg.max_levels)
        # 2) sweeps de esta vela (BSL primero, como el Pine)
        swept_bsl = self._sweep(self.bsl, h, c, above=True)
        swept_ssl = self._sweep(self.ssl, lo, c, above=False)
        # 3) confirmación + filtros + cooldown
        can_signal = (self.last_signal_bar is None
                      or i - self.last_signal_bar > cfg.cooldown)
        buy_filter = ((not cfg.use_ema or (ema is not None and c > ema))
                      and (not cfg.use_rsi or (rsi is not None and rsi >= cfg.buy_rsi)))
        sell_filter = ((not cfg.use_ema or (ema is not None and c < ema))
                       and (not cfg.use_rsi or (rsi is not None and rsi <= cfg.sell_rsi)))
        if i >= 1:
            po, pc = self._hist[i - 1][0], self._hist[i - 1][3]
        else:
            po, pc = o, c
        bull = self._confirm(o, h, lo, c, po, pc, buy=True)
        bear = self._confirm(o, h, lo, c, po, pc, buy=False)
        buy_signal = swept_ssl and bull and buy_filter and can_signal
        sell_signal = swept_bsl and bear and sell_filter and can_signal
        if buy_signal or sell_signal:
            self.last_signal_bar = i
        if sell_signal:
            return "SELL"
        if buy_signal:
            return "BUY"
        return None

    def _confirm(self, o, h, lo, c, po, pc, buy: bool) -> bool:
        mode = self.cfg.confirmation
        if mode == "Reclaim Only":
            return True
        if buy:
            engulf = is_bull_engulf(o, c, po, pc)
            reject = is_bull_reject(o, h, lo, c)
        else:
            engulf = is_bear_engulf(o, c, po, pc)
            reject = is_bear_reject(o, h, lo, c)
        if mode == "Engulfing Only":
            return engulf
        if mode == "Rejection Only":
            return reject
        return engulf or reject

    @staticmethod
    def _push(levels, price, max_levels):
        levels.append(price)
        while len(levels) > max_levels:
            levels.pop(0)

    @staticmethod
    def _sweep(levels, extreme, close, above: bool) -> bool:
        """True si AL MENOS un nivel se barrió en esta vela; los barridos se
        eliminan (como el Pine, que borra línea/label y el precio del array)."""
        swept = False
        for price in list(levels):
            if ((above and extreme > price and close < price)
                    or (not above and extreme < price and close > price)):
                levels.remove(price)
                swept = True
        return swept


def compute_lsr_signals(m5, cfg: LsrConfig = None):
    """Señales sobre una serie de velas 5m CERRADAS. m5: [[ts,o,h,l,c,v], ...].
    Devuelve [(índice_de_vela, 'BUY'|'SELL')]: la señal de la vela i se ejecuta
    en el open de i+1 (misma garantía no-lookahead que el resto del backtest)."""
    cfg = cfg or LsrConfig()
    closes = [c[4] for c in m5]
    emas = ema_series(closes, cfg.ema_len) if cfg.use_ema else [None] * len(m5)
    rsis = rsi_series(closes, 14) if cfg.use_rsi else [None] * len(m5)
    state = LSRState(cfg)
    signals = []
    for i, candle in enumerate(m5):
        side = state.on_bar(candle[1], candle[2], candle[3], candle[4],
                            ema=emas[i], rsi=rsis[i])
        if side:
            signals.append((i, side))
    return signals
