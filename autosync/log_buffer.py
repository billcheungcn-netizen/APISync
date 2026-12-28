"""内存环形日志缓冲，用于总控台实时展示运行日志（绝不记录明文密钥）。"""

import collections
import logging
import re
import threading
from datetime import datetime

_SECRET_RE = re.compile(r"sk-[A-Za-z0-9_-]{6,}")


def sanitize_line(text: str) -> str:
    return _SECRET_RE.sub("sk-****", str(text))


class RingBufferLogHandler(logging.Handler):
    def __init__(self, max_lines: int = 600):
        super().__init__()
        self._buf: collections.deque[dict[str, str]] = collections.deque(
            maxlen=max_lines
        )
        self._lock = threading.RLock()
        self.setFormatter(
            logging.Formatter(
                "%(asctime)s [%(levelname)s] %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = sanitize_line(self.format(record))
            with self._lock:
                self._buf.append(
                    {
                        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "level": record.levelname,
                        "line": msg,
                    }
                )
        except Exception:  # noqa: BLE001
            return

    def get_logs(self, limit: int = 250) -> list[dict[str, str]]:
        with self._lock:
            items = list(self._buf)
        return items[-limit:] if limit > 0 else items

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()


LOG_BUFFER = RingBufferLogHandler(max_lines=600)


def get_logger(name: str = "autosync") -> logging.Logger:
    root = logging.getLogger("autosync")
    if LOG_BUFFER not in root.handlers:
        root.addHandler(LOG_BUFFER)
    if root.level == logging.NOTSET:
        root.setLevel(logging.INFO)
    return logging.getLogger(name)
