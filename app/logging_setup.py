"""JSON logs, one object per line. Every line carries the request id.
Rule: never log a full PAN or a bearer token. Nothing here reads request
bodies or headers other than X-Request-Id.

The same lines are also kept in a small in-memory ring buffer so GET /logs
can show them without platform access. Per process, lost on restart."""
import collections
import contextvars
import json
import logging
import sys
import threading
import time

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

# Attributes every LogRecord has; anything else was passed via extra={...}.
_STANDARD = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime", "color_message"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": request_id_var.get(),
        }
        for key, value in record.__dict__.items():
            if key not in _STANDARD and not key.startswith("_"):
                out[key] = value
        if record.exc_info:
            out["exc_type"] = record.exc_info[0].__name__ if record.exc_info[0] else None
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)


BUFFER_MAX = 2000
_buffer: collections.deque[str] = collections.deque(maxlen=BUFFER_MAX)
_buffer_lock = threading.Lock()


class RingBufferHandler(logging.Handler):
    """Keeps the most recent formatted lines in memory. It holds only lines
    that were already written to stdout, so it is not a new leak path."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
        except Exception:
            self.handleError(record)
            return
        with _buffer_lock:
            _buffer.append(line)


def recent_logs(limit: int) -> list[dict]:
    """The most recent lines, oldest first, parsed back into objects."""
    with _buffer_lock:
        lines = list(_buffer)[-limit:]
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            out.append({"raw": line})
    return out


def setup_logging(level: str = "INFO") -> None:
    formatter = JsonFormatter()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    # Same formatter instance, so /logs shows byte-for-byte what stdout shows.
    buffered = RingBufferHandler()
    buffered.setFormatter(formatter)
    root = logging.getLogger()
    root.handlers = [handler, buffered]
    root.setLevel(level)
    # Route uvicorn's own logs through the same JSON format.
    for name in ("uvicorn", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
    logging.getLogger("uvicorn.access").disabled = True  # we write our own access log
