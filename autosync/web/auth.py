import hmac
import secrets
import threading
import time
from http.server import ThreadingHTTPServer

# 安全响应头（严格禁止内联脚本）
# =========================
SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; object-src 'none'"
    ),
}


class AuthManager:
    def __init__(
        self,
        password: str,
        session_ttl_seconds: int = 12 * 3600,
        idle_timeout_seconds: int = 30 * 60,
        max_sessions: int = 20,
    ):
        self.password = password
        self.session_ttl = session_ttl_seconds
        self.idle_timeout = idle_timeout_seconds
        self.max_sessions = max_sessions
        # token -> {"exp": float, "last_seen": float}
        self._sessions: dict[str, dict[str, float]] = {}
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.RLock()

    def _prune_locked(self, now: float) -> None:
        self._failures = {
            k: recent
            for k, v in self._failures.items()
            if (recent := [t for t in v if now - t < 300])
        }
        self._sessions = {
            tok: meta
            for tok, meta in self._sessions.items()
            if now <= meta["exp"] and (now - meta["last_seen"]) <= self.idle_timeout
        }

    def is_rate_limited(self, ip: str) -> bool:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            total = sum(len(v) for v in self._failures.values())
            return len(self._failures.get(ip, [])) >= 10 or total >= 200

    def record_failure(self, ip: str) -> None:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            self._failures.setdefault(ip, []).append(now)

    def verify_and_login(self, password: str, ip: str) -> str | None:
        if self.is_rate_limited(ip):
            return None
        if not password or not hmac.compare_digest(
            password.encode("utf-8"), self.password.encode("utf-8")
        ):
            self.record_failure(ip)
            return None
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            # 超过最大会话数时淘汰最久未活跃的会话
            while len(self._sessions) >= self.max_sessions:
                oldest_tok = min(
                    self._sessions.items(), key=lambda kv: kv[1]["last_seen"]
                )[0]
                self._sessions.pop(oldest_tok, None)
            self._sessions[token] = {"exp": now + self.session_ttl, "last_seen": now}
            self._failures.pop(ip, None)
        return token

    def validate_token(self, token: str) -> bool:
        if not token:
            return False
        now = time.time()
        with self._lock:
            meta = self._sessions.get(token)
            if not meta:
                return False
            if now > meta["exp"] or (now - meta["last_seen"]) > self.idle_timeout:
                self._sessions.pop(token, None)
                return False
            meta["last_seen"] = now
            return True

    def logout(self, token: str) -> None:
        if not token:
            return
        with self._lock:
            self._sessions.pop(token, None)


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, RequestHandlerClass, max_concurrent: int = 64):
        self._slots = threading.BoundedSemaphore(max_concurrent)
        super().__init__(server_address, RequestHandlerClass)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()
