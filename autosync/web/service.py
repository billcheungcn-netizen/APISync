"""Web 总控台后台调度与任务管理服务（持久化暂停状态、并发互斥、优雅退出）。"""

import os
import threading
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from ..config import load
from ..log_buffer import get_logger
from ..storage.db import connect
from ..storage.repo import get_setting, set_setting

log = get_logger("autosync.service")


class ControlService:
    def __init__(
        self,
        config_path: str | Path,
        keyfile: str = "/run/secrets/vault.key",
        default_scheduled: bool = False,
    ):
        self.config_path = Path(config_path).resolve()
        self.folder = self.config_path.parent
        self.keyfile = keyfile
        self._task_lock = threading.Lock()
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()

        self.running: bool = False
        self.current_mode: str = ""
        self.last_run_at: str | None = None
        self.last_duration_ms: int | None = None
        self.last_error: str | None = None

        with closing(connect(self.folder)) as db:
            saved = get_setting(db, "scheduler_paused")
            if saved is None:
                self.scheduler_paused: bool = not default_scheduled
            else:
                self.scheduler_paused = saved.lower() == "true"

        interval = self.get_interval_seconds()
        self.next_run_ts: float = time.time() + interval
        self.next_billing_ts: float = time.time() + self.get_billing_interval_seconds()
        self._thread: threading.Thread | None = None

    def get_interval_seconds(self) -> int:
        try:
            cfg = load(self.config_path)
            return max(60, int(cfg["scheduler"]["interval_seconds"]))
        except Exception:  # noqa: BLE001
            return 1800

    def get_billing_interval_seconds(self) -> int:
        try:
            cfg = load(self.config_path)
            return max(300, int(cfg["defaults"]["reconciliation"]["interval_seconds"]))
        except Exception:  # noqa: BLE001
            return 3600

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._scheduler_loop, name="autosync-scheduler", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def wait_for_active_sync(self, timeout: float = 45.0) -> None:
        deadline = time.monotonic() + timeout
        while self.running and time.monotonic() < deadline:
            time.sleep(0.2)

    def notify_config_changed(self) -> None:
        if not self.scheduler_paused:
            self.next_run_ts = min(
                self.next_run_ts, time.time() + self.get_interval_seconds()
            )
        self._wake_event.set()

    def set_scheduler_paused(self, paused: bool) -> bool:
        self.scheduler_paused = bool(paused)
        with closing(connect(self.folder)) as db:
            set_setting(db, "scheduler_paused", "true" if self.scheduler_paused else "false")
        if not self.scheduler_paused:
            self.next_run_ts = time.time() + self.get_interval_seconds()
            self.next_billing_ts = time.time() + self.get_billing_interval_seconds()
        self._wake_event.set()
        log.info(
            "后台定时巡检已%s（已持久化至数据库）",
            "暂停" if self.scheduler_paused else "恢复",
        )
        return self.scheduler_paused

    def state_snapshot(self) -> dict:
        now = time.time()
        interval = self.get_interval_seconds()
        next_in = (
            max(0, int(self.next_run_ts - now)) if not self.scheduler_paused else None
        )
        return {
            "running": self.running,
            "current_mode": self.current_mode,
            "scheduler_paused": self.scheduler_paused,
            "interval_seconds": interval,
            "next_run_in_seconds": next_in,
            "last_run_at": self.last_run_at,
            "last_duration_ms": self.last_duration_ms,
            "last_error": self.last_error,
        }

    def trigger_async(
        self,
        action: str,
        code: str | None = None,
        force: bool = False,
        trigger: str = "web",
    ) -> tuple[bool, str]:
        if action not in ("dry", "once", "force", "billing"):
            raise ValueError("不支持的任务类型")
        if not self._task_lock.acquire(blocking=False):
            return False, "当前已有一轮任务正在执行中，请等待本轮结束"
        self.running = True
        label_map = {
            "dry": "DRY-RUN 预览",
            "once": "强制同步 (--force)" if force else "正式同步",
            "force": "强制同步 (--force)",
            "billing": "账单对账",
        }
        target_label = code or "全部上游"
        self.current_mode = f"{label_map[action]} [{target_label}]"
        t = threading.Thread(
            target=self._run_locked,
            args=(action, code, bool(force or action == "force"), trigger),
            name="autosync-manual-task",
            daemon=True,
        )
        t.start()
        return True, f"已启动任务：{self.current_mode}"

    def _run_locked(self, action: str, code: str | None, force: bool, trigger: str) -> None:
        from sync import run

        t0 = time.monotonic()
        try:
            run(
                self.config_path,
                "once" if action == "force" else action,
                code=code,
                keyfile=self.keyfile,
                trigger=trigger,
                force=force,
            )
            self.last_run_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self.last_duration_ms = int((time.monotonic() - t0) * 1000)
            self.last_error = None
        except Exception as exc:  # noqa: BLE001
            self.last_run_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self.last_duration_ms = int((time.monotonic() - t0) * 1000)
            self.last_error = str(exc) or type(exc).__name__
            log.error("后台任务执行失败 (%s): %s", self.current_mode, type(exc).__name__)
        finally:
            self.running = False
            self.current_mode = ""
            if trigger == "timer":
                if action == "billing":
                    self.next_billing_ts = time.time() + self.get_billing_interval_seconds()
                else:
                    self.next_run_ts = time.time() + self.get_interval_seconds()
            self._task_lock.release()

    def _scheduler_loop(self) -> None:
        log.info(
            "后台定时巡检线程已启动（状态: %s，间隔 %d 秒）",
            "已暂停（需在总控台手动恢复）" if self.scheduler_paused else "运行中",
            self.get_interval_seconds(),
        )
        while not self._stop_event.is_set():
            now = time.time()
            wait_sec = max(1.0, min(5.0, self.next_run_ts - now))
            self._wake_event.wait(timeout=wait_sec)
            self._wake_event.clear()
            if self._stop_event.is_set():
                break
            if self.scheduler_paused:
                continue
            now = time.time()
            if now >= self.next_run_ts:
                if (os.environ.get("LOCAL_ACCESS_TOKEN") or "").strip():
                    started, _ = self.trigger_async("once", code=None, force=False, trigger="timer")
                    if not started:
                        self.next_run_ts = now + 30
                else:
                    log.warning("定时巡检触发但未配置 LOCAL_ACCESS_TOKEN，跳过本轮同步")
                    self.next_run_ts = now + self.get_interval_seconds()
            elif now >= self.next_billing_ts:
                try:
                    cfg = load(self.config_path)
                    if (
                        cfg["defaults"]["reconciliation"]["enabled"]
                        and (os.environ.get("LOCAL_ACCESS_TOKEN") or "").strip()
                        and any(
                            u["enabled"] and u["access_mode"] == "auto"
                            for u in cfg["upstreams"]
                        )
                    ):
                        self.trigger_async("billing", code=None, force=False, trigger="timer")
                    else:
                        self.next_billing_ts = now + self.get_billing_interval_seconds()
                except Exception:  # noqa: BLE001
                    self.next_billing_ts = now + 300
