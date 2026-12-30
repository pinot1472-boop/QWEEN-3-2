"""Logs estructurados, heartbeat y alertas de error a Telegram (FASE 5).

- `setup_logging`: logging raíz en texto (local) o JSON estructurado (Railway).
- `TelegramErrorAlerts`: handler que envía ERROR+ a Telegram con throttle y en
  background; un Telegram caído NUNCA bloquea ni mata el bucle del bot.
- `Heartbeat`: latido periódico (log estructurado + aviso Telegram opcional).

La instrumentación nunca debe lanzar hacia arriba: no puede tumbar al bot.
"""
import json
import logging
import queue
import sys
import threading
import time


class JsonFormatter(logging.Formatter):
    """Formatter JSON estructurado. Campos extra vía extra={'fields': {...}}."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": round(record.created, 3),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        extra = getattr(record, "fields", None)
        if isinstance(extra, dict):
            payload.update(extra)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging(level: str = "INFO", json_format: bool = False,
                  stream=sys.stdout) -> logging.Logger:
    """Configura el logging raíz. Idempotente: sustituye los handlers previos."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler(stream)
    if json_format:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    root.addHandler(handler)
    return root


class TelegramErrorAlerts(logging.Handler):
    """Handler que alerta errores a Telegram con throttle y envío en background.

    - Solo levels >= min_level (defecto ERROR).
    - Throttle por origen (logger + primera palabra): máx 1 aviso cada
      cooldown_seconds por origen (defecto 900s).
    - Cola acotada (defecto 50): si se llena, se descarta (nunca bloquea).
    - El envío corre en un hilo daemon; las excepciones del sender se tragan.
    """

    def __init__(self, sender, cooldown_seconds: float = 900.0,
                 min_level: int = logging.ERROR, max_queue: int = 50,
                 start_worker: bool = True):
        super().__init__(level=min_level)
        self.sender = sender
        self.cooldown_seconds = float(cooldown_seconds)
        self._last: dict = {}
        self._lock = threading.Lock()
        self._queue: "queue.Queue[str]" = queue.Queue(maxsize=max_queue)
        self._stop = threading.Event()
        self._worker = None
        if start_worker:
            self._worker = threading.Thread(target=self._run, daemon=True,
                                            name="error-alerts")
            self._worker.start()

    @staticmethod
    def _origin(record: logging.LogRecord) -> str:
        first_word = record.getMessage().strip().split(" ")[0][:40]
        return f"{record.name}:{first_word}"

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if record.levelno < self.level:
                return
            now = time.monotonic()
            origin = self._origin(record)
            with self._lock:
                if now - self._last.get(origin, 0.0) < self.cooldown_seconds:
                    return
                self._last[origin] = now
            text = ("\U0001f6a8 <b>Error del bot</b>\n"
                    f"<code>{origin}</code>\n{record.getMessage()[:600]}")
            try:
                self._queue.put_nowait(text)
            except queue.Full:
                pass  # colapsar avisos es mejor que bloquear el logging
        except Exception:  # noqa: BLE001 - la instrumentación nunca lanza
            self.handleError(record)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                text = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            self._deliver(text)

    def _deliver(self, text: str) -> None:
        try:
            self.sender(text)
        except Exception:  # noqa: BLE001 - un Telegram caído no mata el hilo
            pass

    def process_pending(self) -> int:
        """Drena la cola de forma síncrona (tests y apagado limpio). Devuelve cuántos."""
        delivered = 0
        while True:
            try:
                text = self._queue.get_nowait()
            except queue.Empty:
                break
            self._deliver(text)
            delivered += 1
        return delivered

    def stop(self) -> None:
        self._stop.set()
        self.process_pending()


class Heartbeat:
    """Latido de vida periódico: log estructurado + (opcional) aviso Telegram.

    `interval_seconds` <= 0 desactiva el latido. `telegram_hours` <= 0 desactiva
    el aviso Telegram (el log sigue). `stats_fn` devuelve un dict de métricas que
    se añade como campos estructurados (y al aviso Telegram). El hilo respeta
    `shutdown` (threading.Event) para morir limpiamente.
    """

    def __init__(self, interval_seconds: float = 300.0, telegram_hours: float = 0.0,
                 sender=None, stats_fn=None, logger_name: str = "heartbeat",
                 shutdown: threading.Event = None):
        self.interval_seconds = float(interval_seconds)
        self.telegram_hours = float(telegram_hours)
        self.sender = sender
        self.stats_fn = stats_fn
        self.logger = logging.getLogger(logger_name)
        self.shutdown = shutdown if shutdown is not None else threading.Event()
        self._thread = None
        self.started_at = time.time()

    def start(self) -> None:
        if self.interval_seconds <= 0:
            return
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="heartbeat")
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self.shutdown.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def _run(self) -> None:
        next_tg = (time.time() + self.telegram_hours * 3600
                   if self.telegram_hours > 0 else None)
        while not self.shutdown.is_set():
            deadline = time.time() + self.interval_seconds
            while time.time() < deadline and not self.shutdown.is_set():
                time.sleep(min(1.0, max(0.05, deadline - time.time())))
            if self.shutdown.is_set():
                break
            self._beat()
            if next_tg is not None and time.time() >= next_tg:
                self._telegram_beat()
                next_tg = time.time() + self.telegram_hours * 3600

    def _stats(self) -> dict:
        stats = {"uptime_s": round(time.time() - self.started_at, 1)}
        if self.stats_fn is not None:
            try:
                extra = self.stats_fn()
                if isinstance(extra, dict):
                    stats.update(extra)
            except Exception:  # noqa: BLE001 - unas métricas no pueden tumbar el latido
                pass
        return stats

    def _beat(self) -> None:
        self.logger.info("heartbeat", extra={"fields": self._stats()})

    def _telegram_beat(self) -> None:
        if self.sender is None:
            return
        stats = self._stats()
        lines = ["\U0001f493 <b>Heartbeat</b>", f"uptime: {stats['uptime_s']}s"]
        lines += [f"{k}: {v}" for k, v in stats.items() if k != "uptime_s"]
        try:
            self.sender("\n".join(lines))
        except Exception:  # noqa: BLE001
            pass
