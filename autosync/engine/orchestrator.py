import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext

from ..adapters.doc_feed import (
    collect_upstream_group_models,
    load_feed_meta,
    refresh_upstream_doc_feed,
)
from ..clients.http_base import RemoteError
from ..clients.local_newapi import MENU, PRICES
from ..clients.upstream_api import Upstream
from ..log_buffer import get_logger
from ..naming import channel_name, safe
from ..storage import repo
from ..storage.db import transaction
from . import channel_reconciler as ch
from . import pricing_guard as guard
from .circuit_breaker import plan
from .key_provisioner import provision
from .option_writer import Writer, groups_ok
from .video_plugin_sync import spec_from_expr, sync_video_plugin
from .write_lock import write_lock

log = get_logger("autosync.orchestrator")


def preflight(site, writer, opts, u, plans, old):
    code = u["code"]
    groups_ok(opts, [p.group for p in plans])
    owners = writer.owned()
    known = {r["local_channel_id"]: r for r in old.values()}
    seen = {}
    for p in plans:
        channel_name(u, p.origin)
        if any(n != m and n in p.names for m, n in p.names.items()):
            raise ValueError("模型映射冲突")
        for kind, origin, n in [("group", p.origin, p.group)] + [
            ("model", m, v) for m, v in p.names.items()
        ]:
            if seen.setdefault((kind, n), origin) != origin:
                raise ValueError("清洗后名称重复")
            for k in ("GroupRatio", MENU) if kind == "group" else PRICES[1:]:
                owner = owners.get((k, n))
                if owner and (
                    owner["upstream_code"] != code or owner["origin"] != origin
                ):
                    raise ValueError("受管键冲突")
                if n in opts[k] and not owner:
                    raise ValueError("手工选项冲突")
    for c in site.channels():
        row = known.get(c["id"])
        if row:
            continue
        if any(
            (kind, x) in seen
            for kind, col in [("group", "group"), ("model", "models")]
            for x in ch.csv(c[col])
        ):
            raise ValueError("外部渠道名称冲突")
    existing = {}
    for g, row in old.items():
        existing[g] = ch.owned(site, row, code)
    return existing


def cleanup(writer, site, targets):
    refs = {"group": set(), "model": set()}
    for c in site.channels():
        for kind, col in [("group", "group"), ("model", "models")]:
            refs[kind].update(ch.csv(c[col]))
    changes = {}
    for (k, n), owner in writer.owned().items():
        if owner["upstream_code"] != writer.code or k == MENU:
            continue
        kind = "group" if k == "GroupRatio" else "model"
        if n in refs[kind] or (k, n) in targets:
            continue
        if kind == "group" and n in site.options()[MENU]:
            continue
        changes[k, n] = (owner["origin"], None)
    writer.apply(changes)


def sync_one(vault, cfg, u, site, api, source, run, dry, report, force=False):
    db = vault.db
    code = u["code"]
    writer = Writer(db, site, code, run)
    menu = cfg["local_site"]["sync_usable_group"]
    if not dry:
        writer.recover()
    old = repo.channels(db, code)
    plans, prices, updates, missing = plan(db, cfg, u, source, report, force=force)
    opts = site.options()
    existing_channels = preflight(site, writer, opts, u, plans, old)
    bg = repo.baselines(db, code, "group")
    bm = repo.baselines(db, code, "model")
    report["candidates"] = {p.origin: len(p.names) for p in plans}
    pending = []
    ready = []
    for p in plans:
        try:
            p.key = provision(
                vault,
                u,
                p.origin,
                api,
                cfg["defaults"]["upstream_key_name_prefix"],
                dry,
            )
        except (RuntimeError, ValueError, OSError):
            report["waiting_for_key"] = pending + [p.origin]
            report["warnings"].append("密钥核验失败，请核对分组或手工录入")
            raise
        if not p.key:
            pending.append(p.origin)
            if p.origin in old and not dry:
                raise ValueError("已有渠道缺少密钥")
        if p.key or (dry and u["access_mode"] == "auto"):
            ready.append(p)
    report.update(
        waiting_for_key=pending,
        groups=len(ready),
        models=sum(len(p.names) for p in ready),
        balance=source.balance,
    )
    changes = {}
    aliases = []
    descriptions = {}
    for p in ready:
        g = p.origin
        previous = bg.get(g, (p.group, None))[0]
        aliases.append(("group", g, previous, p.group))
        changes["GroupRatio", p.group] = (g, p.ratio)
        desc = opts[MENU].get(previous, channel_name(u, g))
        if menu:
            try:
                descriptions[g] = safe(u, desc)
            except ValueError:
                report["warnings"].append("分组说明含敏感词")
        for m, n in p.names.items():
            aliases.append(("model", m, bm.get(m, (n, None))[0], n))
            maps = {k: {} for k in PRICES[1:]}
            guard.apply_resolved_pricing(n, prices[m], *maps.values())
            for k, values in maps.items():
                if values:
                    changes[k, n] = (m, values[n])
    writer.validate(opts, changes)
    diff_changes = [
        (k, n, opts[k].get(n), v)
        for (k, n), (_, v) in changes.items()
        if opts[k].get(n) != v
    ]
    report["changes"] = diff_changes
    report["group_ratio_changes"] = [
        [n, old_v, new_v] for k, n, old_v, new_v in diff_changes if k == "GroupRatio"
    ]
    report["model_price_changes"] = [
        [k, n, old_v, new_v]
        for k, n, old_v, new_v in diff_changes
        if k != "GroupRatio" and k != MENU
    ]
    changed_models = {n for k, n, _, _ in diff_changes if k != "GroupRatio" and k != MENU}
    all_ready_models = {n for p in ready for n in p.names.values()}
    report["unchanged"] = len(all_ready_models - changed_models)
    report["missing_groups"] = sorted(missing)
    report["renames"] = [x for x in aliases if x[2] != x[3]]
    channel_changes = []
    writes = []
    protocol_hints = []
    channel_type_decisions = {}
    for g in sorted(missing):
        if (
            old[g]["missing_group_streak"] + 1
            >= cfg["defaults"]["channel_sync"]["group_disable_after_misses"]
        ):
            channel_changes.append(
                f"停用渠道 {old[g]['local_channel_name']} ({old[g]['local_group']})"
            )
    for p in ready:
        row = old.get(p.origin)
        existing = existing_channels.get(p.origin)
        raw_existing_type = existing.get("type") if existing else None
        existing_type = (
            raw_existing_type
            if type(raw_existing_type) is int and raw_existing_type > 0
            else None
        )
        decision = ch.resolve_channel_type(
            u,
            p.origin,
            list(p.names.keys()),
            source.api.get("models"),
            p.modalities,
            existing_type=existing_type,
        )
        p.channel_type = decision.channel_type
        p.channel_type_decision = decision
        channel_type_decisions[p.origin] = {
            "current_type": existing_type,
            "target_type": decision.channel_type,
            "reason": decision.reason,
            "reason_label": decision.reason_label,
        }
        if decision.warning:
            report["warnings"].append(decision.warning)
        if decision.protocol_hint:
            protocol_hints.append(decision.protocol_hint)

        target_models = set(p.names.values())
        type_label = ch.format_channel_type(decision.channel_type)
        if not row:
            channel_changes.append(
                f"新建渠道 {channel_name(u, p.origin)}（{p.group}, {len(target_models)}模型, 类型 {type_label}，依据：{decision.reason_label}）"
            )
        else:
            display_name = (
                (existing.get("name") if existing else None)
                or row["local_channel_name"]
            )
            prev_models = set(json.loads(row["last_models_json"] or "{}").values())
            added = target_models - prev_models
            removed = prev_models - target_models
            type_changed = (
                existing_type is not None and existing_type != decision.channel_type
            )
            if row["status"] == "disabled_by_sync":
                if type_changed:
                    type_desc = (
                        f"类型 {ch.format_channel_type(existing_type)} → {type_label}"
                    )
                else:
                    type_desc = f"类型 {type_label}"
                channel_changes.append(
                    f"启回渠道 {display_name}（{p.group}, {len(target_models)}模型, {type_desc}，依据：{decision.reason_label}）"
                )
            else:
                parts = []
                if row["local_group"] != p.group:
                    parts.append(f"分组 {row['local_group']}->{p.group}")
                if added:
                    parts.append(f"+{len(added)}")
                if removed:
                    parts.append(f"-{len(removed)}")
                if type_changed:
                    parts.append(
                        f"类型 {ch.format_channel_type(existing_type)} → {type_label}，依据：{decision.reason_label}"
                    )
                if parts:
                    channel_changes.append(
                        f"更新渠道 {display_name}（{', '.join(parts)}）"
                    )
    report["channel_changes"] = channel_changes
    report["channel_type_decisions"] = channel_type_decisions
    report["protocol_hints"] = protocol_hints
    report["writes"] = writes

    managed_video_plugin = bool(cfg["local_site"].get("managed_video_plugin", False))
    video_plugin_models: dict[str, dict] = {}
    if managed_video_plugin:
        ready_origins = {p.origin for p in ready}
        for p in ready:
            for m, n in p.names.items():
                pr = prices.get(m)
                if pr and pr.get("kind") == "tiered_expr":
                    spec = spec_from_expr(m, pr.get("expr", ""))
                    if spec:
                        video_plugin_models[n] = spec
        # 保留仍在线但本轮因防抖/熔断未进入 ready 的受管渠道视频模型，防止误从插件摘除
        for g, row in old.items():
            if g in ready_origins or row["status"] != "enabled":
                continue
            if (
                g in missing
                and row["missing_group_streak"] + 1
                >= cfg["defaults"]["channel_sync"]["group_disable_after_misses"]
            ):
                continue
            prior_map = json.loads(row["last_models_json"] or "{}")
            for orig_m, local_m in prior_map.items():
                if local_m in video_plugin_models:
                    continue
                old_p = bm.get(orig_m, (None, None))[1]
                if old_p and old_p.get("kind") == "tiered_expr":
                    spec = spec_from_expr(orig_m, old_p.get("expr", ""))
                    if spec:
                        video_plugin_models[local_m] = spec

    if dry:
        if managed_video_plugin:
            report["video_plugin"] = sync_video_plugin(
                site, cfg, u, video_plugin_models, dry=True
            )
        return
    with transaction(db):
        for args in aliases:
            repo.stage_alias(db, code, *args)
        for g, row in old.items():
            count = row["missing_group_streak"] + 1 if g in missing else 0
            db.execute(
                "UPDATE managed_channels SET missing_group_streak=? WHERE upstream_code=? AND upstream_group=?",
                (count, code, g),
            )
        for g, (counts, events) in updates.items():
            db.execute(
                "UPDATE managed_channels SET model_miss_counts_json=? WHERE upstream_code=? AND upstream_group=?",
                (json.dumps(counts), code, g),
            )
    if managed_video_plugin:
        vp_res = sync_video_plugin(site, cfg, u, video_plugin_models, dry=False)
        report["video_plugin"] = vp_res
        if vp_res.get("would_write"):
            writes.append("video_plugin")
    remove = {}
    for g in missing:
        if (
            old[g]["missing_group_streak"] + 1
            >= cfg["defaults"]["channel_sync"]["group_disable_after_misses"]
        ):
            ch.disable(db, site, code, g)
            writes.append("channel:disable:" + old[g]["local_group"])
            n = old[g]["local_group"]
            if menu and (MENU, n) in writer.owned():
                remove[MENU, n] = (g, None)
    if remove:
        writer.apply(remove, opts)
        writes.append(MENU)
    if changes:
        writer.apply(changes, opts)
        for opt_k in sorted({k for k, _, _, _ in diff_changes}):
            if opt_k not in writes:
                writes.append(opt_k)
    add = {}
    for p in ready:
        if site.options() != opts:
            raise ValueError("渠道写入前价格发生变化")
        c = ch.reconcile(db, site, u, p)
        g = p.origin
        if g in updates:
            db.execute(
                "UPDATE managed_channels SET remove_events_24h_json=? WHERE upstream_code=? AND upstream_group=?",
                (json.dumps(updates[g][1]), code, g),
            )
        try:
            safe(u, c["name"])
        except ValueError:
            report["warnings"].append("人工渠道名含敏感词")
            continue
        if (
            menu
            and c["status"] == 1
            and g in descriptions
            and p.group not in opts[MENU]
        ):
            add[MENU, p.group] = (g, descriptions[g])
    if channel_changes:
        writes.append("channels")
    if add:
        writer.apply(add, opts)
        if MENU not in writes:
            writes.append(MENU)
    fresh = repo.channels(db, code)
    for p in ready:
        c = ch.owned(site, fresh[p.origin], code)
        if (
            c["group"] != p.group
            or ch.csv(c["models"]) != set(p.names.values())
            or c.get("type") != p.channel_type
        ):
            raise ValueError("关联渠道切换未完成")
    if menu:
        drops = {
            (MENU, a): (o, None)
            for kind, o, a, b in aliases
            if kind == "group"
            and a != b
            and (MENU, a) in writer.owned()
            and b in opts[MENU]
        }
        if drops:
            writer.apply(drops, opts)
    if ready:
        cleanup(writer, site, changes)
    with transaction(db):
        for p in ready:
            repo.remember(db, code, "group", p.origin, p.group, p.ratio)
            for m, n in p.names.items():
                repo.remember(db, code, "model", m, n, prices[m])


def execute(
    folder,
    vault,
    cfg,
    site,
    *,
    dry=False,
    force=False,
    only=None,
    billing=False,
    factory=Upstream,
    trigger="cli",
    locked=False,
):
    db = vault.db
    chosen = [
        u for u in cfg["upstreams"] if u["enabled"] and (not only or u["code"] == only)
    ]
    if billing and dry:
        raise ValueError("演练禁止执行止损")
    if not chosen:
        raise ValueError("没有符合条件的上游")
    mode_tag = "对账" if billing else ("演练" if dry else ("强制同步" if force else "正式同步"))
    log.info(
        "开始执行[%s] | 触发=%s | 目标上游=%s",
        mode_tag,
        trigger,
        ",".join(u["code"] for u in chosen),
    )
    t_all = time.monotonic()
    result = {}
    with nullcontext() if (dry or locked) else write_lock(folder):
        run_trigger = "dry" if dry else ("force" if force and trigger == "cli" else trigger)
        run = db.execute(
            "INSERT INTO sync_runs(trigger,overall_status) VALUES(?,'running')",
            (run_trigger,),
        ).lastrowid
        futures = {}
        with ThreadPoolExecutor(
            max_workers=cfg["scheduler"]["max_concurrent_upstreams"]
        ) as pool:
            for u in chosen:
                code = u["code"]
                result[code] = {
                    "blocked": {},
                    "warnings": [],
                    "status": "failed",
                    "dry_run": bool(dry),
                    "force": bool(force),
                }
                try:
                    if not dry:
                        from .billing_reconciler import enforce

                        enforce(db, site, u, cfg)
                    token = None if u["access_mode"] == "manual" else vault.get(u)
                    if not token and u["access_mode"] == "auto":
                        raise ValueError("需要系统令牌")
                    api = factory(u, token)
                    futures[code] = (
                        api,
                        None if billing else pool.submit(api.collect, u),
                    )
                except Exception as e:  # noqa: BLE001 - 隔离单站故障，只返回异常类型
                    result[code]["error"] = type(e).__name__
                    log.error("[%s] 前置初始化失败: %s", code, type(e).__name__)
            for u in chosen:
                code = u["code"]
                report = result[code]
                t0 = time.monotonic()
                if code in futures:
                    api, f = futures[code]
                    try:
                        if billing:
                            from .billing_reconciler import reconcile

                            report.update(reconcile(db, site, api, u, cfg))
                            log.info(
                                "[%s] 对账完成 | 状态=%s | 异常=%s | 毛利=%s",
                                code,
                                report.get("status"),
                                report.get("anomalies", 0),
                                report.get("profit"),
                            )
                        else:
                            source = f.result()
                            feed_meta = load_feed_meta(folder, code)
                            scope_info = None
                            allowed_model_groups = None
                            if (
                                feed_meta
                                and feed_meta["auto_sync"]
                                and feed_meta["source_url"]
                            ):
                                try:
                                    scope_info = collect_upstream_group_models(
                                        u, db, vault, parsed_api=source.api
                                    )
                                    allowed_model_groups = scope_info["model_groups"]
                                except Exception as scope_exc:  # noqa: BLE001
                                    report["warnings"].append(
                                        f"AI 文档巡检跳过（无法获取上游分组模型清单：{type(scope_exc).__name__}），已沿用上一版文档价"
                                    )
                                    scope_info = None
                            if (
                                feed_meta
                                and feed_meta["auto_sync"]
                                and feed_meta["source_url"]
                                and allowed_model_groups is None
                            ):
                                doc_sync = {
                                    "status": "failed",
                                    "models": dict(feed_meta["models"]),
                                    "warnings": [],
                                }
                            else:
                                doc_sync = refresh_upstream_doc_feed(
                                    folder,
                                    db,
                                    vault,
                                    cfg,
                                    code,
                                    dry=dry,
                                    force=force,
                                    allowed_model_groups=allowed_model_groups,
                                    scope_info=scope_info,
                                )
                            for w in doc_sync.get("warnings") or []:
                                if w not in report["warnings"]:
                                    report["warnings"].append(w)
                            if doc_sync.get("status") != "skipped":
                                report["doc_feed_sync"] = {
                                    k: v for k, v in doc_sync.items() if k != "models"
                                }
                            feed_models = doc_sync.get("models") or {}
                            if feed_models:
                                merged_doc = dict(feed_models)
                                if source.doc:
                                    merged_doc.update(source.doc)
                                source.doc = merged_doc
                            sync_one(
                                vault,
                                cfg,
                                u,
                                site,
                                api,
                                source,
                                run,
                                dry,
                                report,
                                force=force,
                            )
                            report["status"] = "protected" if report["frozen"] else "ok"
                            if (
                                source.balance is not None
                                and source.balance
                                < cfg["defaults"]["min_balance_alert_usd"]
                            ):
                                report["warnings"].append("余额不足")
                            log.info(
                                "[%s] %s完成 | 状态=%s | 分组=%d | 模型=%d | 倍率更新=%d | 底价更新=%d | 渠道变动=%d | 拦截=%d | 保护=%d",
                                code,
                                mode_tag,
                                report["status"],
                                report.get("groups", 0),
                                report.get("models", 0),
                                len(report.get("group_ratio_changes", [])),
                                len(report.get("model_price_changes", [])),
                                len(report.get("channel_changes", [])),
                                len(report.get("blocked", {})),
                                len(report.get("frozen", [])),
                            )
                    except Exception as e:  # noqa: BLE001 - 隔离单站故障，只返回异常类型
                        report["error"] = type(e).__name__
                        if isinstance(e, (RemoteError, ValueError)):
                            detail = re.sub(
                                r"sk-[A-Za-z0-9_-]{6,}", "sk-****", str(e).strip()
                            )[:160]
                        else:
                            detail = ""
                        if detail and detail != type(e).__name__:
                            log.error(
                                "[%s] %s失败: %s (%s)",
                                code,
                                mode_tag,
                                type(e).__name__,
                                detail,
                            )
                        else:
                            log.error("[%s] %s失败: %s", code, mode_tag, type(e).__name__)
                report["duration_ms"] = int((time.monotonic() - t0) * 1000)
                db.execute(
                    "INSERT INTO sync_upstream_runs VALUES(?,?,?,?)",
                    (run, code, report["status"], json.dumps(report)),
                )
                if (
                    not dry
                    and cfg["webhook"]["url"]
                    and (
                        report["status"] not in ("ok", "unavailable")
                        or report.get("changes")
                        or report["warnings"]
                        or report.get("anomalies")
                    )
                ):
                    try:
                        notify(cfg["webhook"], code, report)
                    except Exception:  # noqa: BLE001 - 服务边界禁止暴露远端正文
                        report["warnings"].append("通知失败")
                        log.warning("[%s] Webhook 告警发送失败", code)
        state = (
            "failed"
            if any(x["status"] == "failed" for x in result.values())
            else "done"
        )
        db.execute(
            "UPDATE sync_runs SET overall_status=?,finished_at=unixepoch(),summary_json=? WHERE run_id=?",
            (state, json.dumps(result), run),
        )
    log.info(
        "结束[%s] | 总结=%s | 耗时=%dms",
        mode_tag,
        state,
        int((time.monotonic() - t_all) * 1000),
    )
    return result


def send_webhook_text(hook, msg):
    from ..clients.http_base import Client
    from ..security import host

    url = (hook.get("url") or "").strip()
    wtype = (hook.get("type") or "telegram").strip().lower()
    if not url:
        raise ValueError("尚未配置 Webhook URL")
    h = host(url)
    if h not in guard.WEBHOOK_ALLOWED_HOSTS.get(wtype, set()):
        raise ValueError("Webhook 域名不在官方允许白名单内")
    base = "https://" + h
    payload = {"msg_type": "text", "content": {"text": msg}}
    if wtype == "telegram":
        if not str(hook.get("chat_id") or "").strip():
            raise ValueError("Telegram 通知必须填写 Chat ID")
        payload = {"chat_id": hook["chat_id"], "text": msg}
    elif wtype != "feishu":
        payload = {"msgtype": "text", "text": {"content": msg}}
    Client({"base_url": base}).call(url[len(base) :], payload, raw=True)


def notify(hook, code, r):
    msg = f"{code} {r['status']} 调价 {len(r.get('changes', []))} 异常 {r.get('anomalies', 0)} 告警 {len(r['warnings'])}"
    send_webhook_text(hook, msg)
