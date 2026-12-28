"""多上游 CLI。所有写入与 Web 共用同一把文件锁。"""

import argparse
import getpass
import json
import os
import sys
from contextlib import closing, nullcontext
from pathlib import Path

from autosync.adapters import doc_feed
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
    p.add_argument("--doc-file", help="配合 --import-doc 使用：本地文档/表格/CSV/JSON 文件路径")
    p.add_argument("--doc-url", help="配合 --import-doc 使用：公开文档 HTTPS 网址")
    p.add_argument("--price-scale", type=float, default=1.0, help="配合 --import-doc 使用：文档价换算系数（默认 1.0）")
    p.add_argument("--use-ai", action="store_true", help="配合 --import-doc 使用：调用 AI 提取并内部复检（凭据读密库或 DOC_AI_API_KEY）")
    p.add_argument("--ai-url", default="", help="配合 --use-ai 使用：覆盖 AI 中转站 HTTPS 根地址")
    p.add_argument("--ai-model", default="", help="配合 --use-ai 使用：覆盖 AI 模型名")
    p.add_argument("--auto-sync", action="store_true", help="配合 --import-doc --apply --doc-url 使用：开启定时巡检 AI 自动跟进")
    p.add_argument("--apply", action="store_true", help="配合 --import-doc 使用：确认写入 data/feeds/<code>.json（默认仅预览）")
    p.add_argument("--merge", action="store_true", help="配合 --import-doc --apply 使用：合并到现有文档价而非覆盖")
    a = p.add_mutually_exclusive_group(required=True)
    for flag, action in [
        ("once", "once"),
        ("dry-run", "dry"),
        ("reconcile", "billing"),
        ("set-secret", "secret"),
        ("import-doc", "import_doc"),
    ]:
        a.add_argument("--" + flag, dest="action", action="store_const", const=action)
    a.add_argument("--rollback", type=int)
    args = p.parse_args()
    try:
        if args.group and args.action != "secret":
            p.error("--group 仅适用于 --set-secret")
        if args.action == "import_doc":
            if not args.upstream:
                p.error("--import-doc 必须指定 --upstream")
            if bool(args.doc_file) == bool(args.doc_url):
                p.error("--import-doc 必须二选一指定 --doc-file 或 --doc-url")
            cfg_path = Path(args.config).resolve()
            cfg = load(cfg_path)
            if not any(u["code"] == args.upstream for u in cfg["upstreams"]):
                raise ValueError("上游不存在")
            html_tables = []
            source_url = ""
            if args.doc_url:
                source_url = args.doc_url.strip()
                raw_text, html_tables = doc_feed.fetch_doc_url(source_url)
            else:
                raw_text = Path(args.doc_file).read_text(encoding="utf-8")
                if "<table" in raw_text[:4096].lower():
                    plain, html_tables = doc_feed.extract_html_content(raw_text)
                    if plain:
                        raw_text = plain
            if args.use_ai:
                with closing(connect(cfg_path.parent)) as db:
                    vault = Vault(db, args.key_file)
                    ai_base, ai_model, ai_key = doc_feed.resolve_doc_ai_credentials(
                        db,
                        vault,
                        cfg,
                        override_base_url=args.ai_url,
                        override_model=args.ai_model,
                    )
                preview = doc_feed.parse_with_ai_and_audit(
                    raw_text,
                    base_url=ai_base,
                    api_key=ai_key,
                    model=ai_model,
                    html_tables=html_tables,
                    price_scale=args.price_scale,
                )
            else:
                preview = doc_feed.parse_deterministic(
                    raw_text, html_tables=html_tables, price_scale=args.price_scale
                )
            if args.apply:
                verified_models = {
                    it["model"]: it["entry"]
                    for it in preview["items"]
                    if it["verified"]
                }
                if not verified_models:
                    raise ValueError("未解析到通过原文核对的有效价格条目")
                with write_lock(cfg_path.parent):
                    saved = doc_feed.save_feed(
                        cfg_path.parent,
                        args.upstream,
                        verified_models,
                        source_mode=preview["engine"],
                        source_url=source_url,
                        price_scale=args.price_scale,
                        merge=args.merge,
                        auto_sync=True if (args.auto_sync and source_url) else None,
                        doc_hash=preview.get("doc_hash"),
                        last_audit_summary=preview.get("audit_summary"),
                        last_error="",
                    )
                preview["applied"] = True
                preview["saved_count"] = len(saved["models"])
            else:
                preview["applied"] = False
            print(json.dumps(preview, ensure_ascii=False, indent=2))
            return 0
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
