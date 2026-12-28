"""多上游同步总控台 Web + 后台定时巡检入口。"""

import argparse
import os
import signal
import sys
import threading
from pathlib import Path

from autosync.config import load
from autosync.log_buffer import get_logger
from autosync.web.auth import AuthManager, BoundedThreadingHTTPServer
from autosync.web.handlers import make_handler
from autosync.web.service import ControlService

log = get_logger("autosync.web")


def main():
    p = argparse.ArgumentParser(description="多上游同步总控台 + 后台定时巡检服务")
    p.add_argument("--config", default=os.getenv("SYNC_CONFIG", "data/config.json"))
    p.add_argument("--host", default=os.getenv("WEB_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.getenv("WEB_PORT", "8787")))
    p.add_argument(
        "--key-file", default=os.getenv("VAULT_KEY_FILE", "/run/secrets/vault.key")
    )
    p.add_argument("--schedule", action="store_true", help="首次启动时默认开启定时巡检")
    args = p.parse_args()

    cfg_path = Path(args.config).resolve()
    if not cfg_path.exists():
        example = Path(__file__).resolve().parent / "config.example.json"
        if example.exists():
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
            log.info("未找到配置文件，已从示例模板初始化: %s", cfg_path)

    load(cfg_path)
    password = (os.environ.get("WEB_ADMIN_PASSWORD") or "").strip()
    if len(password) < 12:
        raise SystemExit("启动被拒绝：WEB_ADMIN_PASSWORD 未设置或长度不足 12 位")

    trust_proxy = (os.environ.get("TRUST_PROXY") or "0").strip() == "1"
    service = ControlService(
        cfg_path, keyfile=args.key_file, default_scheduled=args.schedule
    )
    handler = make_handler(
        cfg_path,
        AuthManager(password),
        keyfile=args.key_file,
        scheduled=not service.scheduler_paused,
        service=service,
        trust_proxy=trust_proxy,
    )
    server = BoundedThreadingHTTPServer((args.host, args.port), handler, 32)

    def _shutdown(signum, _frame):
        log.info("收到退出信号 (%s)，等待当前任务安全结束...", signum)
        service.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _shutdown)
        signal.signal(signal.SIGINT, _shutdown)

    service.start()
    log.info(
        "多上游同步总控台已启动: http://%s:%d | 定时巡检=%s",
        args.host,
        args.port,
        "已暂停" if service.scheduler_paused else "运行中",
    )
    try:
        server.serve_forever()
    finally:
        service.stop()
        service.wait_for_active_sync(timeout=45.0)
        server.server_close()
        log.info("总控台已安全退出。")


if __name__ == "__main__":
    sys.exit(main())
