"""多上游 CLI。所有写入与 Web 共用同一把文件锁。"""

import argparse
import getpass
import json
import os
import sys
from contextlib import closing, nullcontext
from pathlib import Path

from autosync.clients.local_newapi import Local
from autosync.config import load
from autosync.engine.option_writer import Writer
from autosync.engine.orchestrator import execute
from autosync.engine.write_lock import write_lock
from autosync.security import Vault
from autosync.storage.db import connect
from autosync.storage.repo import save_key


def run(
    path,
    action,
    code=None,
    group="",
    secret=None,
    snapshot=None,
    keyfile="/run/secrets/vault.key",
    trigger="cli",
    expected=None,
    force=False,
):
    path = Path(path).resolve()
    folder = path.parent
    with nullcontext() if action == "dry" else write_lock(folder):
        cfg = load(path)
        u = next((s for s in cfg["upstreams"] if s["code"] == code), None)
        if (code is not None or action in ("secret", "rollback")) and not u:
            raise ValueError("请选择上游")
        if expected is not None and expected != u:
            raise ValueError("配置已变化")
        with closing(connect(folder)) as db:
            vault = Vault(db, keyfile)
            if action == "secret":
                if group:
                    save_key(vault, u, group, secret)
                elif u["access_mode"] == "auto":
                    vault.put(u, "", secret)
                else:
                    raise ValueError("手工模式必须指定分组")
                return {"saved": True}
            site = Local(cfg["local_site"], os.environ["LOCAL_ACCESS_TOKEN"])
            if action == "rollback":
                w = Writer(db, site, code, None)
                w.recover()
                w.rollback(snapshot)
                return {"rolled_back": snapshot}
            if action not in ("once", "dry", "billing", "force"):
                raise ValueError("操作无效")
            return execute(
                folder,
                vault,
                cfg,
                site,
                dry=action == "dry",
                force=bool(force or action == "force"),
                only=code,
                billing=action == "billing",
                trigger=trigger,
                locked=True,
            )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--config", default="data/config.json")
    p.add_argument("--upstream")
    p.add_argument("--group", default="")
    p.add_argument("--key-file", default="/run/secrets/vault.key")
    p.add_argument("--force", action="store_true", help="忽略涨跌与下架比例熔断（不绕过隔离、底价与止损）")
    a = p.add_mutually_exclusive_group(required=True)
    for flag, action in [
        ("once", "once"),
        ("dry-run", "dry"),
        ("reconcile", "billing"),
        ("set-secret", "secret"),
    ]:
        a.add_argument("--" + flag, dest="action", action="store_const", const=action)
    a.add_argument("--rollback", type=int)
    args = p.parse_args()
    try:
        if args.group and args.action != "secret":
            p.error("--group 仅适用于 --set-secret")
        secret = None
        if args.action == "secret":
            if not sys.stdin.isatty():
                raise ValueError("需要交互终端")
            secret = getpass.getpass("请输入凭据（不回显） ")
        result = run(
            args.config,
            args.action or "rollback",
            args.upstream,
            args.group,
            secret,
            args.rollback,
            args.key_file,
            force=args.force,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return int(
            any(
                isinstance(x, dict) and x.get("status") == "failed"
                for x in result.values()
            )
        )
    except Exception as e:  # noqa: BLE001 - 隔离单站故障，只返回异常类型
        print("执行失败，请检查配置、凭据和写锁", type(e).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
