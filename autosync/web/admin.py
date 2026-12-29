"""总控台的持久化操作。所有修改共用同步进程的文件锁。"""

import hashlib
import json
import math
import os
import re
import tempfile
from contextlib import closing
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from ..adapters import doc_feed
from ..adapters.standard_newapi import parse as parse_pricing
from ..clients.http_base import Client
from ..clients.local_newapi import MENU, Local
from ..config import load, validate
from ..engine import channel_reconciler as ch
from ..engine import pricing_guard as guard
from ..engine.option_writer import Writer
from ..engine.orchestrator import execute, send_webhook_text
from ..engine.write_lock import write_lock
from ..log_buffer import LOG_BUFFER, get_logger
from ..naming import local as local_name
from ..security import Vault, host
from ..storage import repo
from ..storage.db import connect, transaction

log = get_logger("autosync.admin")


class Notice(ValueError):
    """只包含可以直接展示的固定文案。"""


def check(condition, message):
    if not condition:
        raise Notice(message)


def revision(cfg):
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()


def mask_secret(raw: str) -> str:
    if not raw:
        return ""
    if len(raw) > 12:
        return f"{raw[:4]}****{raw[-4:]}"
    return "****"


def _req_bool(val, name):
    if not isinstance(val, bool):
        raise Notice(f"{name} 必须是开关布尔值。")
    return val


def _req_num(val, name, low=0.0, high=1e9, allow_zero=False):
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise Notice(f"{name} 必须是有效数字。")
    fv = float(val)
    if not math.isfinite(fv):
        raise Notice(f"{name} 不能为无效数值。")
    if (fv < low if allow_zero else fv <= low) or fv > high:
        raise Notice(f"{name} 超出允许范围。")
    return fv


def _req_int(val, name, low=1, high=1000000):
    if isinstance(val, bool) or not isinstance(val, int):
        raise Notice(f"{name} 必须是整数。")
    if val < low or val > high:
        raise Notice(f"{name} 必须在 {low} ~ {high} 之间。")
    return val


def _atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".config-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def save(path, cfg):
    path = Path(path).resolve()
    validate(cfg)
    if path.exists():
        try:
            _atomic_write(
                path.parent / "config.json.bak", path.read_text(encoding="utf-8")
            )
        except OSError:
            log.warning("备份旧配置文件失败（不影响主配置保存）")
    _atomic_write(
        path, json.dumps(cfg, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    )


def entries(db, code):
    return db.execute(
        """SELECT r.trigger,r.finished_at,s.summary_json FROM sync_runs r JOIN sync_upstream_runs s ON s.run_id=r.run_id
      WHERE s.upstream_code=? AND r.finished_at IS NOT NULL ORDER BY r.run_id DESC LIMIT 100""",
        (code,),
    )


def get_token_info():
    tok = (os.environ.get("LOCAL_ACCESS_TOKEN") or "").strip()
    overrides = [
        k
        for k in ("LOCAL_ACCESS_TOKEN", "WEB_HOST", "WEB_PORT", "TRUST_PROXY", "COOKIE_SECURE")
        if (os.environ.get(k) or "").strip()
    ]
    return {
        "set": bool(tok),
        "source": "env" if tok else "none",
        "masked": mask_secret(tok),
        "env_overrides": overrides,
    }


def get_full_config(path):
    cfg = load(path)
    rev = revision(cfg)
    ui_cfg = deepcopy(cfg)
    raw_wh_url = (ui_cfg.get("webhook", {}).get("url") or "").strip()
    wh_info = {"set": bool(raw_wh_url), "masked": mask_secret(raw_wh_url)}
    ui_cfg["webhook"]["url"] = ""
    return {
        "config": ui_cfg,
        "revision": rev,
        "token_info": get_token_info(),
        "webhook_info": wh_info,
    }


def save_full_config(path, incoming):
    path = Path(path).resolve()
    check(isinstance(incoming, dict), "配置格式无效。")
    with write_lock(path.parent):
        cur = load(path)
        check(
            incoming.get("revision") == revision(cur),
            "配置已被其他窗口修改，请刷新后再保存。",
        )
        merged = deepcopy(cur)

        if "local_site" in incoming:
            ls = incoming["local_site"]
            check(isinstance(ls, dict), "主站配置格式无效。")
            if "user_id" in ls:
                uid = str(ls["user_id"]).strip()
                check(uid.isdigit(), "主站管理员 User ID 必须是数字。")
                merged["local_site"]["user_id"] = uid
            if "sync_usable_group" in ls:
                merged["local_site"]["sync_usable_group"] = _req_bool(
                    ls["sync_usable_group"], "前台分组联动开关"
                )
            if "tiered_expr_multiplies_group_ratio" in ls:
                merged["local_site"]["tiered_expr_multiplies_group_ratio"] = _req_bool(
                    ls["tiered_expr_multiplies_group_ratio"], "阶梯价乘分组倍率开关"
                )
            if "managed_video_plugin" in ls:
                merged["local_site"]["managed_video_plugin"] = _req_bool(
                    ls["managed_video_plugin"], "托管通用视频任务插件开关"
                )

        if "scheduler" in incoming:
            sc = incoming["scheduler"]
            check(isinstance(sc, dict), "调度配置格式无效。")
            if "interval_seconds" in sc:
                merged["scheduler"]["interval_seconds"] = _req_int(
                    sc["interval_seconds"], "巡检间隔（秒）", 60, 86400
                )
            if "max_concurrent_upstreams" in sc:
                merged["scheduler"]["max_concurrent_upstreams"] = _req_int(
                    sc["max_concurrent_upstreams"], "并发上游数", 1, 10
                )

        if "defaults" in incoming:
            inc_d = incoming["defaults"]
            check(isinstance(inc_d, dict), "默认参数格式无效。")
            d = merged["defaults"]
            if "default_markup" in inc_d:
                d["default_markup"] = _req_num(
                    inc_d["default_markup"], "全局默认加价倍数", 0.0, 100.0
                )
            if "default_channel_type" in inc_d:
                d["default_channel_type"] = _req_int(
                    inc_d["default_channel_type"], "默认渠道类型", 1, 999
                )
            if "min_balance_alert_usd" in inc_d:
                d["min_balance_alert_usd"] = _req_num(
                    inc_d["min_balance_alert_usd"], "余额不足告警阈值", 0.0, 100000.0
                )
            if "circuit_breaker" in inc_d:
                cb = inc_d["circuit_breaker"]
                check(isinstance(cb, dict), "熔断参数无效。")
                if "enabled" in cb:
                    d["circuit_breaker"]["enabled"] = _req_bool(
                        cb["enabled"], "联合熔断开关"
                    )
                if "max_ratio" in cb:
                    d["circuit_breaker"]["max_ratio"] = _req_num(
                        cb["max_ratio"], "联合熔断最大变动倍数", 1.0, 50.0, allow_zero=False
                    )
            if "min_prices" in inc_d:
                mp = inc_d["min_prices"]
                check(isinstance(mp, dict), "最低实售价配置无效。")
                for k in ("image", "audio", "video", "text_ratio"):
                    if k in mp:
                        d["min_prices"][k] = _req_num(
                            mp[k], f"底价 {k}", 0.0, 1000.0
                        )
            if "group_ratio_sync" in inc_d:
                grs = inc_d["group_ratio_sync"]
                check(isinstance(grs, dict), "分组倍率安全区间无效。")
                if "min_group_ratio" in grs:
                    d["group_ratio_sync"]["min_group_ratio"] = _req_num(
                        grs["min_group_ratio"], "分组倍率下限", 0.0, 100.0
                    )
                if "max_empty_group_ratio" in grs:
                    d["group_ratio_sync"]["max_empty_group_ratio"] = _req_num(
                        grs["max_empty_group_ratio"], "分组倍率上限", 0.0, 10000.0
                    )
                check(
                    d["group_ratio_sync"]["max_empty_group_ratio"]
                    >= d["group_ratio_sync"]["min_group_ratio"],
                    "分组倍率上限必须大于等于下限。",
                )
            if "channel_sync" in inc_d:
                cs = inc_d["channel_sync"]
                check(isinstance(cs, dict), "渠道保护护栏配置无效。")
                for k, lo, hi in (
                    ("remove_after_misses", 1, 100),
                    ("group_disable_after_misses", 1, 100),
                    ("min_remaining_models", 1, 1000),
                    ("min_upstream_group_models", 1, 100),
                ):
                    if k in cs:
                        d["channel_sync"][k] = _req_int(cs[k], k, lo, hi)
                for k in (
                    "max_group_disappear_ratio",
                    "max_remove_ratio",
                    "max_24h_remove_ratio",
                ):
                    if k in cs:
                        d["channel_sync"][k] = _req_num(cs[k], k, 0.0, 1.0)
            if "reconciliation" in inc_d:
                rc = inc_d["reconciliation"]
                check(isinstance(rc, dict), "对账配置无效。")
                if "enabled" in rc:
                    d["reconciliation"]["enabled"] = _req_bool(
                        rc["enabled"], "自动对账总开关"
                    )
                for k, lo, hi in (
                    ("interval_seconds", 300, 86400),
                    ("lookback_minutes", 5, 1440),
                    ("settle_delay_minutes", 1, 120),
                    ("min_sample_requests", 1, 10000),
                ):
                    if k in rc:
                        d["reconciliation"][k] = _req_int(rc[k], k, lo, hi)
                for k, lo, hi in (
                    ("min_cost_usd_to_alert", 0.0, 10000.0),
                    ("low_margin_ratio_of_target", 0.0, 10.0),
                    ("high_margin_ratio_of_target", 0.0, 100.0),
                    ("ghost_cost_missing_ratio", 0.0, 1.0),
                ):
                    if k in rc:
                        d["reconciliation"][k] = _req_num(rc[k], k, lo, hi)
                d["reconciliation"]["auto_disable_on_severe_loss"] = False

        if "upstreams" in incoming:
            check(isinstance(incoming["upstreams"], list), "上游配置列表无效。")
            by_code = {u["code"]: u for u in merged["upstreams"]}
            for patch in incoming["upstreams"]:
                if not isinstance(patch, dict) or patch.get("code") not in by_code:
                    continue
                target = by_code[patch["code"]]
                if "default_markup" in patch:
                    target["default_markup"] = _req_num(
                        patch["default_markup"], f"{target['code']} 默认加价倍数", 0.0, 100.0
                    )
                if "default_channel_type" in patch:
                    target["default_channel_type"] = _req_int(
                        patch["default_channel_type"], f"{target['code']} 默认渠道类型", 1, 999
                    )
                for map_key in ("group_markups", "model_markups"):
                    if map_key in patch:
                        raw_map = patch[map_key]
                        check(isinstance(raw_map, dict), f"{map_key} 必须是键值对象。")
                        clean = {}
                        for k, v in raw_map.items():
                            ks = str(k).strip()
                            check(bool(ks), f"{map_key} 存在空键名。")
                            clean[ks] = _req_num(v, f"{map_key}[{ks}]", 0.0, 100.0)
                        target[map_key] = clean
                for list_key in ("locked_models", "exclude_groups", "exclude_models"):
                    if list_key in patch:
                        raw_list = patch[list_key]
                        check(isinstance(raw_list, list), f"{list_key} 必须是列表。")
                        cleaned = []
                        for item in raw_list:
                            s = str(item).strip()
                            if s and s not in cleaned:
                                cleaned.append(s)
                        target[list_key] = cleaned
                if "channel_type_overrides" in patch:
                    raw_cto = patch["channel_type_overrides"]
                    check(isinstance(raw_cto, dict), "渠道类型覆盖必须是键值对象。")
                    clean_cto = {}
                    for k, v in raw_cto.items():
                        ks = str(k).strip()
                        check(bool(ks), "渠道类型覆盖存在空分组名。")
                        clean_cto[ks] = _req_int(int(v), f"渠道类型[{ks}]", 1, 999)
                    target["channel_type_overrides"] = clean_cto
                if "model_modality_overrides" in patch:
                    raw_mmo = patch["model_modality_overrides"]
                    check(isinstance(raw_mmo, dict), "模型模态覆盖必须是键值对象。")
                    clean_mmo = {}
                    for k, v in raw_mmo.items():
                        ks = str(k).strip()
                        vs = str(v).strip().lower()
                        check(bool(ks), "模型模态覆盖存在空模型名。")
                        check(
                            vs in ("text", "audio", "image", "video"),
                            f"模态无效：{vs}，仅支持 text/audio/image/video。",
                        )
                        clean_mmo[ks] = vs
                    target["model_modality_overrides"] = clean_mmo
                if "manual_price_overrides" in patch:
                    raw_mpo = patch["manual_price_overrides"]
                    check(isinstance(raw_mpo, dict), "手工核实价配置必须是键值对象。")
                    clean_mpo = {}
                    for m_key, ov in raw_mpo.items():
                        ms = str(m_key).strip()
                        check(bool(ms) and isinstance(ov, dict), "手工核实价项无效。")
                        clean_mpo[ms] = _normalize_manual_override(ov)
                    target["manual_price_overrides"] = clean_mpo

        if "webhook" in incoming:
            wh = incoming["webhook"]
            check(isinstance(wh, dict), "Webhook 配置无效。")
            wtype = str(wh.get("type") or merged["webhook"]["type"] or "telegram").strip().lower()
            check(
                wtype in guard.WEBHOOK_ALLOWED_HOSTS,
                "不支持的 Webhook 渠道类型。",
            )
            if wh.get("clear_url") is True:
                next_url = ""
            else:
                raw_u = str(wh.get("url") or "").strip()
                next_url = raw_u if raw_u else str(merged["webhook"].get("url") or "").strip()
            if next_url:
                try:
                    h = host(next_url)
                except ValueError:
                    raise Notice("Webhook 地址必须是有效的 HTTPS 官方域名。") from None
                check(
                    h in guard.WEBHOOK_ALLOWED_HOSTS.get(wtype, set()),
                    f"Webhook 域名 {h} 不在 {wtype} 官方白名单内。",
                )
            merged["webhook"] = {
                "type": wtype,
                "url": next_url,
                "chat_id": str(wh.get("chat_id") or "").strip(),
            }

        save(path, merged)
        log.info("已通过总控台保存完整配置（新版本号 %s）", revision(merged)[:8])
        return get_full_config(path)


def overview(path, keyfile, scheduled):
    cfg = load(path)
    users = []
    with closing(connect(Path(path).resolve().parent)) as db:
        v = Vault(db, keyfile)
        for u in cfg["upstreams"]:
            code = u["code"]
            try:
                ready = bool(v.get(u))
            except ValueError:
                ready = False
            active = [
                c for c in repo.channels(db, code).values() if c["status"] == "enabled"
            ]
            balance = updated = None
            health = None
            for row in entries(db, code):
                r = json.loads(row["summary_json"])
                if (
                    health is None
                    and row["trigger"] != "dry"
                    and "anomalies" not in r
                    and r["status"] != "unavailable"
                ):
                    health = r["status"]
                if r.get("balance") is not None:
                    balance = r["balance"]
                    updated = row["finished_at"]
                    break
            public = {
                k: u[k]
                for k in (
                    "code",
                    "internal_name",
                    "public_name",
                    "base_url",
                    "access_mode",
                    "user_id",
                    "default_markup",
                    "enabled",
                    "auto_disable_on_severe_loss",
                    "group_aliases",
                    "model_aliases",
                )
            }
            users.append(
                dict(
                    **public,
                    access=ready,
                    active=len(active),
                    balance=balance,
                    balance_at=updated,
                    health=health,
                    isolated=len(repo.losses(db, code)),
                )
            )
    return {
        "users": users,
        "revision": revision(cfg),
        "interval": cfg["scheduler"]["interval_seconds"] if scheduled else 0,
        "menu": cfg["local_site"]["sync_usable_group"],
        "managed_video_plugin": cfg["local_site"].get("managed_video_plugin", False),
    }


def records(db, code):
    history = []
    for row in entries(db, code):
        r = json.loads(row["summary_json"])
        if r.get("status") == "unavailable":
            continue
        history.append(
            {
                "time": row["finished_at"],
                "trigger": row["trigger"],
                "billing": "anomalies" in r,
                "status": r["status"],
                "changes": len(r.get("changes", [])),
                "groups": r.get("groups"),
                "warnings": r.get("warnings", []),
                "error": r.get("error"),
                "frozen": r.get("frozen", []),
                "anomalies": r.get("anomalies"),
            }
        )
        if len(history) >= 15:
            break
    bills = []
    for bill in db.execute(
        "SELECT * FROM reconcile_runs WHERE upstream_code=? ORDER BY reconcile_id DESC LIMIT 10",
        (code,),
    ):
        items = [
            dict(x)
            for x in db.execute(
                "SELECT * FROM reconcile_items WHERE reconcile_id=? ORDER BY upstream_group,local_model",
                (bill["reconcile_id"],),
            )
        ]
        bills.append(dict(**bill, items=items))
    return {
        "history": history,
        "bills": bills,
        "losses": [dict(x) for x in repo.losses(db, code).values()],
    }


def global_history(db, limit=30):
    rows = db.execute(
        """SELECT r.run_id,r.trigger,r.started_at,r.finished_at,r.overall_status,s.upstream_code,s.status,s.summary_json
        FROM sync_runs r JOIN sync_upstream_runs s ON s.run_id=r.run_id
        WHERE r.finished_at IS NOT NULL
        ORDER BY r.run_id DESC, s.upstream_code ASC LIMIT ?""",
        (limit,),
    ).fetchall()
    out = []
    for row in rows:
        r = json.loads(row["summary_json"] or "{}")
        is_billing = "anomalies" in r
        changes = r.get("changes") or []
        gr_cnt = len(
            r.get("group_ratio_changes")
            or [x for x in changes if isinstance(x, list) and x and x[0] == "GroupRatio"]
        )
        mp_cnt = len(
            r.get("model_price_changes")
            or [
                x
                for x in changes
                if isinstance(x, list) and x and x[0] not in ("GroupRatio", MENU)
            ]
        )
        duration = r.get("duration_ms")
        if duration is None and row["finished_at"] and row["started_at"]:
            duration = max(0, (row["finished_at"] - row["started_at"]) * 1000)
        out.append(
            {
                "run_id": row["run_id"],
                "time": row["finished_at"],
                "upstream_code": row["upstream_code"],
                "trigger": row["trigger"],
                "billing": is_billing,
                "dry_run": bool(r.get("dry_run") or row["trigger"] == "dry"),
                "force": bool(r.get("force")),
                "status": row["status"],
                "duration_ms": duration or 0,
                "unchanged": r.get("unchanged", 0),
                "group_ratio_changes": gr_cnt,
                "model_price_changes": mp_cnt,
                "channel_changes": len(r.get("channel_changes") or []),
                "blocked": len(r.get("blocked") or {}),
                "pending_removals": len(r.get("pending_removals") or []),
                "frozen": len(r.get("frozen") or []),
                "anomalies": r.get("anomalies"),
                "writes": r.get("writes") or [],
                "warnings": r.get("warnings") or [],
                "error": r.get("error"),
            }
        )
    return out


def discover(path, keyfile, code=None):
    cfg = load(path)
    tok = (os.environ.get("LOCAL_ACCESS_TOKEN") or "").strip()
    local_groups = []
    local_channels = []
    local_ratio_map = {}
    usable_groups = {}
    local_error = None

    if tok:
        try:
            site = Local(cfg["local_site"], tok)
            opts = site.options()
            local_ratio_map = dict(opts.get("GroupRatio") or {})
            usable_groups = dict(opts.get(MENU) or {})
            raw_channels = site.channels()
            ch_group_counts = {}
            for c in raw_channels:
                models = sorted(ch.csv(c.get("models") or ""))
                tag = str(c.get("tag") or "")
                managed_by = tag.split(":", 1)[1] if tag.startswith("autosync:") else ""
                for cg in ch.csv(c.get("group") or ""):
                    ch_group_counts[cg] = ch_group_counts.get(cg, 0) + len(models)
                local_channels.append(
                    {
                        "id": c.get("id"),
                        "name": c.get("name"),
                        "group": c.get("group"),
                        "status": c.get("status"),
                        "tag": tag,
                        "managed_by": managed_by,
                        "model_count": len(models),
                    }
                )
            for g in sorted(set(local_ratio_map) | set(ch_group_counts) | set(usable_groups)):
                local_groups.append(
                    {
                        "name": g,
                        "ratio": local_ratio_map.get(g),
                        "usable_desc": usable_groups.get(g),
                        "model_count": ch_group_counts.get(g, 0),
                    }
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("拉取主站真实渠道与分组倍率失败: %s", type(exc).__name__)
            local_error = "拉取主站渠道与分组倍率失败，请检查 LOCAL_ACCESS_TOKEN 与主站连通性"
    else:
        local_error = "未配置 LOCAL_ACCESS_TOKEN，无法拉取主站私有渠道与管理员分组倍率"

    u = next((x for x in cfg["upstreams"] if x["code"] == code), None)
    if not u and cfg["upstreams"]:
        u = cfg["upstreams"][0]

    upstream_groups = []
    upstream_error = None
    if u:
        saved_keys = set()
        known_channels = {}
        with closing(connect(Path(path).resolve().parent)) as db:
            v = Vault(db, keyfile)
            for row in db.execute(
                "SELECT upstream_group FROM upstream_tokens WHERE upstream_code=?",
                (u["code"],),
            ):
                try:
                    if v.get(u, row[0]):
                        saved_keys.add(row[0])
                except ValueError:
                    pass
            known_channels = repo.channels(db, u["code"])
        try:
            raw = Client(u).call(u["pricing_path"], raw=True)
            parsed = parse_pricing(raw)
            counts = {}
            for info in parsed["models"].values():
                for g in info["enable_groups"]:
                    counts[g] = counts.get(g, 0) + 1
            for g, up_ratio in sorted(parsed["group_ratio"].items()):
                markup = float(u["group_markups"].get(g, u["default_markup"]))
                target_ratio = guard.round_num(
                    guard.to_decimal(up_ratio) * guard.to_decimal(markup)
                )
                try:
                    lg = local_name(u, "group", g)
                except ValueError:
                    lg = ""
                kc = known_channels.get(g)
                upstream_groups.append(
                    {
                        "upstream_group": g,
                        "local_group": lg,
                        "upstream_ratio": up_ratio,
                        "markup": markup,
                        "target_ratio": target_ratio,
                        "local_ratio": local_ratio_map.get(lg) if lg else None,
                        "model_count": counts.get(g, 0),
                        "excluded": g in u["exclude_groups"],
                        "has_key": g in saved_keys,
                        "channel_status": kc["status"] if kc else None,
                        "channel_name": kc["local_channel_name"] if kc else None,
                    }
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] 拉取上游公开分组倍率失败: %s", u["code"], type(exc).__name__)
            upstream_error = "拉取上游公开分组与倍率失败，请检查上游网络或域名"

    return {
        "upstream_code": u["code"] if u else "",
        "upstream_groups": upstream_groups,
        "upstream_error": upstream_error,
        "local_groups": local_groups,
        "local_channels": local_channels,
        "local_error": local_error,
        "has_admin_token": bool(tok),
    }


def reset_miss(path, code=None, group=None, model=None, clear_all=False):
    path = Path(path).resolve()
    with write_lock(path.parent), closing(connect(path.parent)) as db:
        repo.reset_miss_counts(
            db, code=code, group=group, model=model, clear_all=bool(clear_all)
        )
    if clear_all:
        log.info("已通过总控台清空下架防抖缺失计数 (范围: %s)", code or "全部上游")
    else:
        log.info("已通过总控台重置下架防抖计数: %s / %s / %s", code, group, model or "__group__")
    return {"reset": True}


def test_webhook(path):
    cfg = load(path)
    hook = cfg["webhook"]
    check(bool((hook.get("url") or "").strip()), "尚未保存 Webhook 地址，请先配置并保存。")
    msg = (
        "APISync 多上游同步总控台测试通知\n"
        f"发送时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"已接入上游数: {len(cfg['upstreams'])}"
    )
    try:
        send_webhook_text(hook, msg)
    except Exception as exc:  # noqa: BLE001
        log.warning("Webhook 测试发送失败: %s", type(exc).__name__)
        raise Notice("测试消息发送失败，请检查 Webhook 地址、Chat ID 与网络。") from None
    log.info("已发送 Webhook 测试消息 (%s)", hook["type"])
    return {"sent": True, "message": "测试消息发送成功！"}


def _normalize_manual_override(ov):
    kind = str(ov.get("kind") or "").strip()
    if kind == "model_price":
        return {
            "kind": "model_price",
            "price": _req_num(ov.get("price"), "按次底价", 0.0, 100000.0),
        }
    if kind == "token_ratio":
        return {
            "kind": "token_ratio",
            "model_ratio": _req_num(ov.get("model_ratio"), "输入倍率", 0.0, 100000.0),
            "completion_ratio": _req_num(
                ov.get("completion_ratio"), "输出补全倍率", 0.0, 100000.0
            ),
        }
    if kind == "tiered_expr":
        expr = str(ov.get("expr") or "").strip()
        check(0 < len(expr) <= 2000, "阶梯计费表达式不能为空且不能超过 2000 字符。")
        nums = guard.extract_numbers_from_expr(expr)
        check(
            bool(nums) and all(guard.is_valid_positive_number(n) for n in nums),
            "阶梯计费表达式中未识别到有效的正数价格。",
        )
        return {"kind": "tiered_expr", "expr": expr}
    raise Notice("不支持的计价类型，请选择按次底价、Token 倍率或阶梯表达式。")


def resolve_blocked_model(path, keyfile, data):
    path = Path(path).resolve()
    check(isinstance(data, dict), "请求格式无效。")
    with write_lock(path.parent), closing(connect(path.parent)) as db:
        cfg = load(path)
        check(
            data.get("revision") == revision(cfg),
            "配置已被其他窗口修改，请刷新后再试。",
        )
        code = str(data.get("code") or "").strip()
        model = str(data.get("model") or "").strip()
        strategy = str(data.get("strategy") or "").strip()
        check(bool(model), "缺少待修复模型名。")
        draft = deepcopy(cfg)
        u = next((x for x in draft["upstreams"] if x["code"] == code), None)
        check(u is not None, "上游不存在。")
        check(u["enabled"], "当前上游已暂停，请先启用后再重上架。")

        if strategy == "manual_price":
            ov = _normalize_manual_override(data.get("override") or {})
            u.setdefault("manual_price_overrides", {})[model] = ov
            mod = str(data.get("modality") or "").strip().lower()
            if mod in ("text", "audio", "image", "video"):
                u.setdefault("model_modality_overrides", {})[model] = mod
        elif strategy == "modality":
            mod = str(data.get("modality") or "").strip().lower()
            check(
                mod in ("text", "audio", "image", "video"),
                "请选择有效模态（text / image / audio / video）。",
            )
            u.setdefault("model_modality_overrides", {})[model] = mod
            u.setdefault("manual_price_overrides", {}).pop(model, None)
        elif strategy == "markup":
            mk = _req_num(data.get("markup"), "单模型加价倍数", 0.0, 100.0)
            u.setdefault("model_markups", {})[model] = mk
        elif strategy == "clear_model_markup":
            u.setdefault("model_markups", {}).pop(model, None)
        elif strategy == "unprefix":
            u.setdefault("model_aliases", {})[model] = model
        elif strategy == "unlock":
            pass
        else:
            raise Notice("未知的修复策略。")

        if model in u.get("locked_models", []):
            u["locked_models"] = [x for x in u["locked_models"] if x != model]
        if model in u.get("exclude_models", []):
            u["exclude_models"] = [x for x in u["exclude_models"] if x != model]

        validate(draft)
        vault = Vault(db, keyfile)
        site = Local(draft["local_site"], os.environ["LOCAL_ACCESS_TOKEN"])

        def run_sync(dry):
            return execute(
                path.parent,
                vault,
                draft,
                site,
                only=code,
                dry=dry,
                trigger="web",
                locked=True,
            )[code]

        preview = run_sync(True)
        if preview.get("status") == "failed":
            raise Notice("预检执行失败，请检查上游网络或主站令牌，本次未保存修改。")
        if model in (preview.get("blocked") or {}):
            detail_obj = (preview.get("blocked_details") or {}).get(model) or {}
            reason = detail_obj.get("reason") or preview["blocked"][model]
            raise Notice(f"预检未通过，模型仍被拦截：{reason}（请调整后重试，未改动配置）")

        save(path, draft)
        apply_now = bool(data.get("apply_now", True))
        final_report = run_sync(False) if apply_now else preview
        log.info(
            "[%s] 已通过向导修复被拦截模型 %s (策略=%s, 立即同步=%s)",
            code,
            model,
            strategy,
            apply_now,
        )
        return {
            "saved": True,
            "applied": apply_now,
            "report": final_report,
            "revision": revision(draft),
        }


def rollback_snapshot(path, keyfile, data):
    path = Path(path).resolve()
    with write_lock(path.parent), closing(connect(path.parent)) as db:
        cfg = load(path)
        check(data.get("revision") == revision(cfg), "配置已被其他窗口修改，请刷新。")
        code = data.get("code")
        u = next((x for x in cfg["upstreams"] if x["code"] == code), None)
        check(u is not None, "上游不存在。")
        check(data.get("confirmed") is True, "请先确认受管键级回滚操作。")
        sid = _req_int(data.get("snapshot_id"), "快照编号", 1, 10**9)
        site = Local(cfg["local_site"], os.environ["LOCAL_ACCESS_TOKEN"])
        w = Writer(db, site, code, None)
        w.recover()
        w.rollback(sid)
        log.info("[%s] 已完成受管键级价格快照回滚 (#%d)", code, sid)
        return {"rolled_back": sid}


def change_info(cfg, db, u, data):
    fields = (
        "internal_name",
        "public_name",
        "base_url",
        "user_id",
        "access_mode",
        "default_markup",
        "enabled",
    )
    values = {k: data[k] for k in fields}
    check(
        all(
            isinstance(values[k], str) and 0 < len(values[k]) <= 64
            for k in ("public_name", "internal_name")
        ),
        "请填写内部备注和对外名称，最多 64 字。",
    )
    code = data["code"]
    if u is None:
        check(not any(x["code"] == code for x in cfg["upstreams"]), "代号已存在。")
        check(
            not repo.channels(db, code)
            and not db.execute(
                "SELECT 1 FROM sync_upstream_runs WHERE upstream_code=?", (code,)
            ).fetchone(),
            "该代号有历史台账，请换一个代号。",
        )
        u = load(Path(__file__).parents[2] / "config.example.json")["upstreams"][0]
        u.update(
            code=code,
            group_markups={},
        )
        cfg["upstreams"].append(u)
    elif any(u[k] != values[k] for k in ("base_url", "user_id", "access_mode")):
        check(not repo.losses(db, code), "请先核查并处理现有止损隔离。")
        check(data.get("confirm_identity") is True, "切换账号或站点前请确认重新录密。")
        u["auto_disable_on_severe_loss"] = False
        values["enabled"] = False
    u.update(values)
    if u["access_mode"] == "manual":
        u["auto_disable_on_severe_loss"] = False
    if not u["enabled"]:
        u["auto_disable_on_severe_loss"] = False
    validate(cfg)


def release(db, code, i):
    with transaction(db):
        row = db.execute(
            "SELECT upstream_group FROM loss_quarantine WHERE id=? AND upstream_code=? AND released_at IS NULL",
            (i, code),
        ).fetchone()
        check(row is not None, "这条隔离记录已变化，请刷新。")
        db.execute(
            "UPDATE loss_quarantine SET released_at=unixepoch() WHERE id=?", (i,)
        )
        if not any(g == row[0] for g, _ in repo.losses(db, code)):
            db.execute(
                "UPDATE managed_channels SET status='disabled_by_sync' WHERE upstream_code=? AND upstream_group=? AND status='disabled_by_loss'",
                (code, row[0]),
            )
    log.info("[%s] 已人工解除止损隔离记录 #%s", code, i)


def retire(db, cfg, u, site):
    code = u["code"]
    check(not repo.losses(db, code), "仍有止损隔离，无法移除。")
    rows = repo.channels(db, code)
    w = Writer(db, site, code, None)
    w.recover()
    owners = w.owned()
    for row in rows.values():
        ch.owned(site, row, code)
    for g, row in rows.items():
        ch.disable(db, site, code, g)
        check(ch.owned(site, row, code)["status"] != 1, "停用未确认，保留上游配置。")
    if cfg["local_site"]["sync_usable_group"]:
        w.apply(
            {
                (MENU, r["local_group"]): (g, None)
                for g, r in rows.items()
                if (MENU, r["local_group"]) in owners
            }
        )
    cfg["upstreams"].remove(u)
    log.info("[%s] 已安全下线受管渠道并移除上游配置", code)


def change(path, keyfile, op, d):
    path = Path(path).resolve()
    with write_lock(path.parent), closing(connect(path.parent)) as db:
        cfg = load(path)
        check(d.get("revision") == revision(cfg), "配置已被其他窗口修改，请刷新。")
        code = d.get("code")
        u = next((x for x in cfg["upstreams"] if x["code"] == code), None)
        check(op in ("add", "menu") or u is not None, "上游不存在。")
        invalidate = op == "edit" and any(
            u[k] != d[k] for k in ("base_url", "user_id", "access_mode")
        )
        if op in ("add", "edit"):
            check(op != "add" or not u, "上游代号已存在。")
            change_info(cfg, db, u, d)
            log.info("[%s] 已%s上游基础信息", d.get("code"), "新增" if op == "add" else "编辑")
        elif op == "menu":
            check(type(d["value"]) is bool, "开关无效。")
            cfg["local_site"]["sync_usable_group"] = d["value"]
            log.info("前台分组联动开关已切为: %s", "开启" if d["value"] else "关闭")
        elif op == "stop":
            check(type(d["value"]) is bool, "开关无效。")
            if d["value"]:
                check(
                    u["access_mode"] == "auto"
                    and u["enabled"]
                    and cfg["defaults"]["reconciliation"]["enabled"],
                    "仅支持已启用且可完整对账的自动上游。",
                )
                bill = db.execute(
                    "SELECT * FROM reconcile_runs WHERE upstream_code=? ORDER BY reconcile_id DESC LIMIT 1",
                    (code,),
                ).fetchone()
                check(
                    bill
                    and bill["status"] == "ok"
                    and float(bill["total_upstream_usd"]) > 0
                    and d.get("bill") == bill["reconcile_id"],
                    "请先完成并核对有实际消费的完整账单。",
                )
                check(d.get("confirmed") is True, "请确认已核准结算口径。")
            u["auto_disable_on_severe_loss"] = d["value"]
            log.info("[%s] 自动止损开关已切为: %s", code, "开启" if d["value"] else "关闭")
        elif op == "release":
            check(d.get("confirmed") is True, "请确认解除隔离。")
            release(db, code, d["id"])
            return {"saved": True}
        elif op == "remove":
            check(d.get("confirm_code") == code, "请输入对应上游代号。")
            check(not repo.losses(db, code), "仍有止损隔离，无法移除。")
            # 若远端只停用一部分，定时任务不能自动启回已停的渠道。
            u["enabled"] = False
            u["auto_disable_on_severe_loss"] = False
            save(path, cfg)
            retire(
                db, cfg, u, Local(cfg["local_site"], os.environ["LOCAL_ACCESS_TOKEN"])
            )
        elif op == "rename":
            kind = d["kind"]
            check(
                kind in ("group", "model")
                and u["enabled"]
                and d.get("confirmed") is True,
                "请确认改名影响。",
            )
            orig = d["origin"]
            key = kind + "_aliases"
            value = d["value"].strip()
            check(orig in repo.baselines(db, code, kind), "只可修改有同步记录的项目。")
            if value:
                u[key][orig] = value
            else:
                u[key].pop(orig, None)
            validate(cfg)
            vault = Vault(db, keyfile)
            site = Local(cfg["local_site"], os.environ["LOCAL_ACCESS_TOKEN"])

            def sync(dry):
                return execute(
                    path.parent,
                    vault,
                    cfg,
                    site,
                    only=code,
                    dry=dry,
                    trigger="web",
                    locked=True,
                )[code]

            r = sync(True)
            check(
                r["status"] == "ok"
                and any(a == kind and b == orig for a, b, _, _ in r.get("renames", [])),
                "预检未通过，请检查重名、隔离、密钥或当前名称。",
            )
            save(path, cfg)
            log.info("[%s] 在线改名预检通过，正在同步: %s %s -> %s", code, kind, orig, value or "默认前缀")
            return {"saved": True, "report": sync(False)}
        else:
            raise Notice("未知操作。")
        save(path, cfg)
        if op == "remove" or invalidate:
            with transaction(db):
                db.execute("DELETE FROM upstream_tokens WHERE upstream_code=?", (code,))
                db.execute(
                    "DELETE FROM secrets_vault WHERE secret_key=? OR secret_key GLOB ?",
                    ("upstream_access:" + code, "upstream_sk:" + code + ":*"),
                )
        return {"saved": True}


_CHAT_BRANCH_RE = re.compile(r'tier\(\s*"([^"]+)"\s*,\s*([^)]+)\)')
_CHAT_TERM_RE = re.compile(r"\b(p|c|cr|cc12h|cc1h|cc)\s*\*\s*([0-9]+(?:\.[0-9]+)?)")
_LEN_COND_RE = re.compile(r"len\s*(<=|<)\s*([0-9]+)")
_VIDEO_RES_BRANCH_RE = re.compile(
    r'tier\(\s*"([^"]+)"\s*,\s*u\(\s*"seconds"\s*\)\s*\*\s*([0-9]+(?:\.[0-9]+)?)\s*\)'
)
_VIDEO_REQ_BRANCH_RE = re.compile(
    r'tier\(\s*"[^"]+"\s*,\s*(?:fixed\(([0-9]+(?:\.[0-9]+)?)\)|u\(\s*"requests"\s*\)\s*\*\s*([0-9]+(?:\.[0-9]+)?))\s*\)'
)
_CHAT_FIELD_LABELS = {
    "p": "输入",
    "c": "输出",
    "cr": "缓存读",
    "cc": "缓存写",
    "cc1h": "1h缓存写",
    "cc12h": "12h缓存写",
}


def _fmt_usd(val: Decimal) -> str:
    return "$" + guard.fmt_num(val, 6)


def _fmt_len_threshold(op: str, raw_num: str) -> str:
    n = int(raw_num)
    sym = "≤" if op == "<=" else "<"
    if n >= 1000 and n % 1000 == 0:
        return f"{sym}{n // 1000}k"
    return f"{sym}{n}"


def _format_effective_charge(payload: dict, factor: Decimal) -> tuple[str, str]:
    kind = payload.get("kind")
    nums = payload.get("base_nums") or []
    expr = str(payload.get("expr") or "").strip()
    if kind == "model_price" and nums:
        p = guard.to_decimal(nums[0]) * factor
        txt = f"{_fmt_usd(p)} /次"
        return txt, f"按次计费 {txt}"
    if kind == "token_ratio" and len(nums) >= 2:
        r = guard.to_decimal(nums[0])
        c = guard.to_decimal(nums[1])
        in_p = Decimal(2) * r * factor
        out_p = Decimal(2) * r * c * factor
        txt = f"入 {_fmt_usd(in_p)} / 出 {_fmt_usd(out_p)} /1M"
        return txt, f"按Token计费 输入 {_fmt_usd(in_p)} · 输出 {_fmt_usd(out_p)} /1M tokens"
    if kind == "tiered_expr" and expr:
        if guard.chat_tier(expr):
            branches = _CHAT_BRANCH_RE.findall(expr)
            cond_m = _LEN_COND_RE.search(expr)
            short_parts = []
            detail_parts = []
            for idx, (tier_name, body) in enumerate(branches):
                terms = {
                    k: guard.to_decimal(v) * factor
                    for k, v in _CHAT_TERM_RE.findall(body)
                }
                if not terms:
                    continue
                prefix = ""
                if len(branches) > 1:
                    if idx == 0 and cond_m:
                        prefix = _fmt_len_threshold(cond_m.group(1), cond_m.group(2)) + " "
                    elif idx > 0:
                        prefix = "长 "
                p_str = _fmt_usd(terms["p"]) if "p" in terms else "--"
                c_str = _fmt_usd(terms["c"]) if "c" in terms else "--"
                short_parts.append(f"{prefix}入 {p_str} / 出 {c_str}")
                all_terms = " · ".join(
                    f"{_CHAT_FIELD_LABELS.get(k, k)} {_fmt_usd(v)}"
                    for k, v in terms.items()
                )
                detail_parts.append(f"[{tier_name}] {all_terms}")
            if short_parts:
                return "；".join(short_parts) + " /1M", " | ".join(detail_parts) + " /1M tokens"
        res_branches = _VIDEO_RES_BRANCH_RE.findall(expr)
        if res_branches:
            if len(res_branches) == 1 and res_branches[0][0].lower() == "video":
                p = guard.to_decimal(res_branches[0][1]) * factor
                txt = f"{_fmt_usd(p)} /秒"
                return txt, f"按秒计费 {txt}"
            items = [
                f"{tier} {_fmt_usd(guard.to_decimal(val) * factor)}"
                for tier, val in res_branches
            ]
            txt = " · ".join(items) + " /秒"
            return txt, f"按分辨率时长 {txt}"
        req_m = _VIDEO_REQ_BRANCH_RE.search(expr)
        if req_m:
            raw_v = req_m.group(1) or req_m.group(2)
            p = guard.to_decimal(raw_v) * factor
            txt = f"{_fmt_usd(p)} /次"
            return txt, f"按次计费 {txt}"
        if nums:
            scaled = " / ".join(_fmt_usd(guard.to_decimal(v) * factor) for v in nums)
            return scaled, f"阶梯计费 {scaled}"
    return "—", ""


def build_model_pricing_map(u, rows, bg, bm):
    """按所属上游分组计算每个受管模型的上游最终扣费与主站最终扣费，供总控台表格核对。"""
    model_groups: dict[str, list[str]] = {}
    for r in rows:
        g = r["group"]
        for orig_m in (r.get("mapping") or {}):
            model_groups.setdefault(orig_m, [])
            if g not in model_groups[orig_m]:
                model_groups[orig_m].append(g)

    group_markups = u.get("group_markups") or {}
    model_markups = u.get("model_markups") or {}
    default_markup = u.get("default_markup", 1.5)
    out: dict[str, dict] = {}

    for orig_m, gs in model_groups.items():
        base_entry = bm.get(orig_m)
        if not base_entry:
            continue
        payload = base_entry[1]
        if not isinstance(payload, dict) or not payload.get("kind"):
            continue
        multiplies_gr = bool(payload.get("multiplies_gr", True))
        merged: list[dict] = []
        sig_index: dict[tuple[str, str, str], int] = {}
        for g in gs:
            g_entry = bg.get(g)
            local_gr_raw = g_entry[1] if g_entry else None
            if local_gr_raw is None or not guard.is_valid_positive_number(local_gr_raw):
                continue
            local_gr = guard.to_decimal(local_gr_raw)
            g_markup = guard.to_decimal(group_markups.get(g, default_markup))
            if g_markup <= 0:
                continue
            eff_markup = (
                guard.to_decimal(model_markups[orig_m])
                if orig_m in model_markups
                and guard.is_valid_positive_number(model_markups[orig_m])
                else g_markup
            )
            local_factor = local_gr if multiplies_gr else Decimal(1)
            upstream_factor = local_factor / eff_markup
            up_gr = local_gr / g_markup
            up_text, up_det = _format_effective_charge(payload, upstream_factor)
            local_text, local_det = _format_effective_charge(payload, local_factor)
            markup_str = guard.fmt_num(eff_markup, 4)
            up_ratio_note = (
                f"上游分组倍率 ×{guard.fmt_num(up_gr, 6)}"
                if multiplies_gr
                else "不乘分组倍率"
            )
            local_ratio_note = (
                f"主站分组倍率 ×{guard.fmt_num(local_gr, 6)}"
                if multiplies_gr
                else "不乘分组倍率"
            )
            sig = (up_text, local_text, markup_str)
            if sig in sig_index:
                merged[sig_index[sig]]["groups"].append(g)
            else:
                sig_index[sig] = len(merged)
                merged.append(
                    {
                        "groups": [g],
                        "upstream_text": up_text,
                        "upstream_detail": f"{up_ratio_note} | {up_det}" if up_det else up_ratio_note,
                        "local_text": local_text,
                        "local_detail": f"{local_ratio_note} | {local_det}" if local_det else local_ratio_note,
                        "markup": markup_str,
                    }
                )
        if merged:
            out[orig_m] = {"kind": payload.get("kind"), "items": merged}
    return out


def get_doc_feed_view(folder, code, channel_model_groups=None):
    meta = doc_feed.load_feed_meta(folder, code)
    if not meta:
        return {
            "exists": False,
            "updated_at": None,
            "source_mode": "",
            "source_url": "",
            "price_scale": 1.0,
            "auto_sync": False,
            "doc_hash": "",
            "last_checked_at": None,
            "last_audit_summary": None,
            "last_error": "",
            "count": 0,
            "items": [],
        }
    fallback_groups = channel_model_groups or {}
    items = [
        {
            "model": m,
            "groups": list(entry.get("groups") or fallback_groups.get(m) or []),
            "category": entry.get("category", ""),
            "billing": entry.get("billing", ""),
            "summary": doc_feed.format_entry_summary(entry, raw=False),
            "excerpt": entry.get("excerpt", ""),
            "entry": entry,
        }
        for m, entry in sorted(meta["models"].items())
    ]
    return {
        "exists": True,
        "updated_at": meta["updated_at"],
        "source_mode": meta["source_mode"],
        "source_url": meta["source_url"],
        "price_scale": meta["price_scale"],
        "auto_sync": meta["auto_sync"],
        "doc_hash": meta["doc_hash"],
        "last_checked_at": meta["last_checked_at"] or None,
        "last_audit_summary": meta["last_audit_summary"],
        "last_error": meta["last_error"],
        "count": len(items),
        "items": items,
    }


def save_doc_ai_settings(path, keyfile, data):
    path = Path(path).resolve()
    check(isinstance(data, dict), "请求格式无效。")
    with write_lock(path.parent):
        cfg = load(path)
        check(
            data.get("revision") == revision(cfg),
            "配置已被其他窗口修改，请刷新后再试。",
        )
        base_url = str(data.get("base_url") or "").strip()
        model = str(data.get("model") or "").strip()
        api_key = str(data.get("api_key") or "").strip()
        with closing(connect(path.parent)) as db:
            v = Vault(db, keyfile)
            try:
                doc_feed.save_doc_ai_config(
                    db, v, base_url=base_url, model=model, api_key=api_key
                )
            except ValueError as exc:
                raise Notice(str(exc)) from None
            status = doc_feed.get_doc_ai_status(db, v, cfg)
        log.info(
            "已保存 AI 文档抓取中转站配置（地址=%s，模型=%s，凭据来源=%s）",
            status["base_url"],
            status["model"],
            status["key_source"],
        )
        return {"saved": True, "doc_ai": status}


def clear_doc_ai_settings(path, keyfile, data):
    path = Path(path).resolve()
    check(isinstance(data, dict), "请求格式无效。")
    with write_lock(path.parent):
        cfg = load(path)
        check(
            data.get("revision") == revision(cfg),
            "配置已被其他窗口修改，请刷新后再试。",
        )
        with closing(connect(path.parent)) as db:
            v = Vault(db, keyfile)
            doc_feed.clear_doc_ai_config(db, v)
            status = doc_feed.get_doc_ai_status(db, v, cfg)
        log.info("已清除总控台加密保存的 AI 文档抓取凭据")
        return {"cleared": True, "doc_ai": status}


def list_doc_ai_models(path, keyfile, data, fetcher=None):
    path = Path(path).resolve()
    check(isinstance(data, dict), "请求格式无效。")
    cfg = load(path)
    raw_url = str(data.get("base_url") or "").strip()
    raw_key = str(data.get("api_key") or "").strip()
    with closing(connect(path.parent)) as db:
        v = Vault(db, keyfile)
        try:
            ai_base, _model, ai_key = doc_feed.resolve_doc_ai_credentials(
                db,
                v,
                cfg,
                override_base_url=raw_url,
                override_api_key=raw_key,
                require_model=False,
            )
        except ValueError as exc:
            raise Notice(str(exc)) from None
    fn = fetcher or doc_feed.fetch_ai_models
    try:
        models = fn(ai_base, ai_key)
    except Exception as exc:  # noqa: BLE001
        raise Notice(str(exc)) from None
    return {"base_url": ai_base, "models": models, "count": len(models)}


def toggle_doc_feed_auto_sync(path, keyfile, data):
    path = Path(path).resolve()
    check(isinstance(data, dict), "请求格式无效。")
    with write_lock(path.parent):
        cfg = load(path)
        check(
            data.get("revision") == revision(cfg),
            "配置已被其他窗口修改，请刷新后再试。",
        )
        code = str(data.get("code") or "").strip()
        u = next((x for x in cfg["upstreams"] if x["code"] == code), None)
        check(u is not None, "上游不存在。")
        enabled = _req_bool(data.get("auto_sync"), "定时 AI 自动跟进开关")
        source_url = data.get("source_url")
        if source_url is not None:
            source_url = str(source_url).strip()
        price_scale = (
            _req_num(data["price_scale"], "价格换算系数", 0.0, 10000.0)
            if "price_scale" in data and data["price_scale"] is not None
            else None
        )
        if enabled:
            with closing(connect(path.parent)) as db:
                v = Vault(db, keyfile)
                try:
                    doc_feed.resolve_doc_ai_credentials(db, v, cfg)
                except ValueError as exc:
                    raise Notice(str(exc)) from None
        try:
            doc_feed.set_feed_auto_sync(
                path.parent,
                code,
                auto_sync=enabled,
                source_url=source_url,
                price_scale=price_scale,
            )
        except ValueError as exc:
            raise Notice(str(exc)) from None
        log.info(
            "[%s] 外部文档定时 AI 自动跟进已%s",
            code,
            "开启" if enabled else "关闭",
        )
        return {
            "saved": True,
            "doc_feed": get_doc_feed_view(path.parent, code),
        }


def preview_doc_feed(
    path,
    data,
    keyfile="/run/secrets/vault.key",
    ai_caller=None,
    pricing_fetcher=None,
    models_fetcher=None,
):
    path = Path(path).resolve()
    check(isinstance(data, dict), "请求格式无效。")
    cfg = load(path)
    code = str(data.get("code") or "").strip()
    u = next((x for x in cfg["upstreams"] if x["code"] == code), None)
    check(u is not None, "上游不存在。")

    source_type = str(data.get("source_type") or "text").strip().lower()
    check(source_type in ("text", "url"), "仅支持 text（粘贴文本/表格）或 url（公开文档网址）。")
    engine = str(data.get("engine") or "table").strip().lower()
    check(engine in ("table", "ai"), "解析引擎仅支持 table 或 ai。")
    price_scale = _req_num(
        data.get("price_scale", 1.0), "价格换算系数", 0.0, 10000.0
    )

    # 先按方案 A 拉取该上游的真实分组可用模型清单，作为文档定向查价的权威白名单
    with closing(connect(path.parent)) as db:
        v = Vault(db, keyfile)
        try:
            scope = doc_feed.collect_upstream_group_models(
                u,
                db,
                v,
                pricing_fetcher=pricing_fetcher,
                models_fetcher=models_fetcher,
            )
        except Exception as exc:  # noqa: BLE001
            raise Notice(str(exc)) from None

        ai_creds = None
        if engine == "ai":
            ai_url_in = str(data.get("ai_base_url") or "").strip()
            ai_model_in = str(data.get("ai_model") or "").strip()
            ai_key_in = str(data.get("ai_api_key") or "").strip()
            save_ai = bool(data.get("save_ai_settings", False))
            try:
                if save_ai and (ai_url_in or ai_model_in or ai_key_in):
                    cur_st = doc_feed.get_doc_ai_status(db, v, cfg)
                    doc_feed.save_doc_ai_config(
                        db,
                        v,
                        base_url=ai_url_in or cur_st["base_url"],
                        model=ai_model_in or cur_st["model"],
                        api_key=ai_key_in,
                    )
                ai_creds = doc_feed.resolve_doc_ai_credentials(
                    db,
                    v,
                    cfg,
                    override_base_url=ai_url_in,
                    override_model=ai_model_in,
                    override_api_key=ai_key_in,
                )
            except ValueError as exc:
                raise Notice(str(exc)) from None

    html_tables = []
    source_url = ""
    if source_type == "url":
        source_url = str(data.get("url") or "").strip()
        check(bool(source_url), "请填写公开文档 HTTPS 网址。")
        try:
            raw_text, html_tables = doc_feed.fetch_doc_url(source_url)
        except Exception as exc:  # noqa: BLE001
            raise Notice(f"抓取文档失败：{exc}") from None
    else:
        raw_text = str(data.get("text") or "")
        check(bool(raw_text.strip()), "请先粘贴文档文本、表格、CSV 或 JSON。")
        if len(raw_text) > doc_feed.MAX_DOC_CHARS:
            raw_text = raw_text[: doc_feed.MAX_DOC_CHARS]
        if re.search(r"<(?:table|tr|td|th)\b", raw_text[:4096], re.I):
            plain, html_tables = doc_feed.extract_html_content(raw_text)
            if plain:
                raw_text = plain

    if engine == "ai":
        ai_base, ai_model, ai_key = ai_creds
        try:
            res = doc_feed.parse_with_ai_and_audit(
                raw_text,
                base_url=ai_base,
                api_key=ai_key,
                model=ai_model,
                html_tables=html_tables,
                price_scale=price_scale,
                allowed_model_groups=scope["model_groups"],
                caller=ai_caller,
            )
        except Exception as exc:  # noqa: BLE001
            raise Notice(f"AI 提取与内部复检失败：{exc}") from None
    else:
        res = doc_feed.parse_deterministic(
            raw_text,
            html_tables=html_tables,
            price_scale=price_scale,
            allowed_model_groups=scope["model_groups"],
        )
    res["code"] = code
    res["source_type"] = source_type
    res["source_url"] = source_url
    res["scope_mode"] = scope["scope_mode"]
    res["scope_groups"] = scope["groups"]
    res["scope_model_count"] = scope["model_count"]
    res["scope_notice"] = scope["scope_notice"]
    res["scope_warnings"] = scope["warnings"]
    return res


def apply_doc_feed(path, data, keyfile="/run/secrets/vault.key"):
    path = Path(path).resolve()
    check(isinstance(data, dict), "请求格式无效。")
    with write_lock(path.parent):
        cfg = load(path)
        check(
            data.get("revision") == revision(cfg),
            "配置已被其他窗口修改，请刷新后再试。",
        )
        code = str(data.get("code") or "").strip()
        u = next((x for x in cfg["upstreams"] if x["code"] == code), None)
        check(u is not None, "上游不存在。")
        models = data.get("models")
        check(isinstance(models, dict) and bool(models), "请至少勾选 1 个有效模型后再确认入库。")
        merge = bool(data.get("merge", True))
        source_mode = str(data.get("source_mode") or "table").strip()[:32]
        source_url = str(data.get("source_url") or "").strip()[:512]
        auto_sync = data.get("auto_sync")
        if auto_sync is not None:
            auto_sync = _req_bool(auto_sync, "定时 AI 自动跟进开关")
            if auto_sync:
                check(bool(source_url), "开启定时 AI 自动跟进必须基于公开文档 HTTPS 网址。")
                with closing(connect(path.parent)) as db:
                    v = Vault(db, keyfile)
                    try:
                        doc_feed.resolve_doc_ai_credentials(db, v, cfg)
                    except ValueError as exc:
                        raise Notice(str(exc)) from None
        doc_hash = str(data.get("doc_hash") or "").strip()[:128] or None
        audit_summary = (
            data.get("audit_summary")
            if isinstance(data.get("audit_summary"), dict)
            else None
        )
        price_scale = _req_num(
            data.get("price_scale", 1.0), "价格换算系数", 0.0, 10000.0
        )
        try:
            saved = doc_feed.save_feed(
                path.parent,
                code,
                models,
                source_mode=source_mode,
                source_url=source_url,
                price_scale=price_scale,
                merge=merge,
                auto_sync=auto_sync,
                doc_hash=doc_hash,
                last_audit_summary=audit_summary,
                last_error="",
            )
        except ValueError as exc:
            raise Notice(str(exc)) from None
        log.info(
            "[%s] 已通过总控台写入外部文档价目源（%s，共 %d 个模型，定时AI自动跟进=%s）",
            code,
            "合并" if merge else "覆盖",
            len(saved["models"]),
            "开启" if saved["auto_sync"] else "关闭",
        )
        return {
            "saved": True,
            "count": len(saved["models"]),
            "doc_feed": get_doc_feed_view(path.parent, code),
        }


def delete_doc_feed(path, data):
    path = Path(path).resolve()
    check(isinstance(data, dict), "请求格式无效。")
    with write_lock(path.parent):
        cfg = load(path)
        check(
            data.get("revision") == revision(cfg),
            "配置已被其他窗口修改，请刷新后再试。",
        )
        code = str(data.get("code") or "").strip()
        u = next((x for x in cfg["upstreams"] if x["code"] == code), None)
        check(u is not None, "上游不存在。")
        model = str(data.get("model") or "").strip() or None
        res = doc_feed.delete_feed(path.parent, code, model=model)
        log.info(
            "[%s] 已移除外部文档价目源（目标=%s，剩余 %d 个模型）",
            code,
            model or "全部清空",
            res["remaining"],
        )
        return {
            "deleted": res["deleted"],
            "remaining": res["remaining"],
            "doc_feed": get_doc_feed_view(path.parent, code),
        }


def build_upstream_panel(db, v, u, folder=None):
    code = u["code"]
    saved = {}
    sources = {}
    for row in db.execute(
        "SELECT upstream_group,source FROM upstream_tokens WHERE upstream_code=?",
        (code,),
    ):
        g = row["upstream_group"]
        sources[g] = row["source"]
        try:
            saved[g] = bool(v.get(u, g))
        except ValueError:
            saved[g] = False
    known = repo.channels(db, code)
    latest = None
    latest_time = None
    latest_trigger = None
    sync_time = None
    for row in entries(db, code):
        r = json.loads(row["summary_json"])
        if "candidates" not in r:
            continue
        if latest is None:
            latest = r
            latest_time = row["finished_at"]
            latest_trigger = row["trigger"]
        if row["trigger"] != "dry" and r["status"] in ("ok", "protected"):
            sync_time = row["finished_at"]
            break
    candidates = (latest or {}).get("candidates", {})
    target_ratios = (latest or {}).get("target_ratios", {})
    type_decisions = (latest or {}).get("channel_type_decisions", {})
    protocol_hints = (latest or {}).get("protocol_hints", [])
    type_overrides = u.get("channel_type_overrides") or {}
    rows = []
    miss_items = []
    auto_removed = {}
    for g in sorted(
        set(saved) | set(known) | set(candidates), key=lambda x: (x not in saved, x)
    ):
        c = known.get(g, {})
        mapping_dict = json.loads(c.get("last_models_json") or "{}")
        miss_dict = json.loads(c.get("model_miss_counts_json") or "{}")
        rem_events = json.loads(c.get("remove_events_24h_json") or "[]")
        streak = int(c.get("missing_group_streak") or 0)
        if streak > 0:
            miss_items.append({"code": code, "group": g, "model": "__group__", "count": streak})
        for m, cnt in sorted(miss_dict.items()):
            if cnt > 0:
                miss_items.append({"code": code, "group": g, "model": m, "count": cnt})
        if rem_events:
            auto_removed[g] = sorted({e[1] for e in rem_events if len(e) >= 2})
        rows.append(
            {
                "group": g,
                "saved": saved.get(g, False),
                "key_source": sources.get(g, ""),
                "count": candidates.get(g, 0),
                "channel": c.get("local_channel_name"),
                "local": c.get("local_group"),
                "state": c.get("status"),
                "id": c.get("local_channel_id"),
                "target_ratio": target_ratios.get(g),
                "channel_type_decision": type_decisions.get(g),
                "channel_type_override": type_overrides.get(g),
                "protocol_hint": next(
                    (h for h in protocol_hints if h.startswith(f"分组 {g}：")),
                    None,
                ),
                "excluded": g in u.get("exclude_groups", []),
                "mapping": mapping_dict,
                "models": list(mapping_dict.values()),
            }
        )
    rec = records(db, code)
    bg = repo.baselines(db, code, "group")
    bm = repo.baselines(db, code, "model")
    model_pricing = build_model_pricing_map(u, rows, bg, bm)
    channel_model_groups = {}
    for r in rows:
        for orig_m in (r.get("mapping") or {}):
            channel_model_groups.setdefault(orig_m, []).append(r["group"])
    return {
        "code": code,
        "rows": rows,
        "model_pricing": model_pricing,
        **rec,
        "last_sync": sync_time,
        "latest_run": latest,
        "latest_time": latest_time,
        "latest_trigger": latest_trigger,
        "blocked": (latest or {}).get("blocked", {}),
        "blocked_details": (latest or {}).get("blocked_details", {}),
        "unsupported": (latest or {}).get("unsupported_names", 0),
        "miss_items": miss_items,
        "auto_removed": auto_removed,
        "snapshots": repo.list_snapshots(db, code, limit=15),
        "doc_feed": (
            get_doc_feed_view(folder, code, channel_model_groups=channel_model_groups)
            if folder is not None
            else None
        ),
    }


def full_dashboard(path, keyfile, service_state, selected_code=None):
    cfg = load(path)
    ov = overview(path, keyfile, not service_state.get("scheduler_paused", True))
    u = next((x for x in cfg["upstreams"] if x["code"] == selected_code), None)
    if not u and cfg["upstreams"]:
        u = cfg["upstreams"][0]

    folder = Path(path).resolve().parent
    with closing(connect(folder)) as db:
        v = Vault(db, keyfile)
        panel = build_upstream_panel(db, v, u, folder=folder) if u else None
        hist = global_history(db, limit=30)
        doc_ai = doc_feed.get_doc_ai_status(db, v, cfg)

    lr = panel["latest_run"] if panel else None
    changes = (lr or {}).get("changes") or []
    gr_changes = (lr or {}).get("group_ratio_changes") or [
        x for x in changes if isinstance(x, list) and x and x[0] == "GroupRatio"
    ]
    mp_changes = (lr or {}).get("model_price_changes") or [
        x
        for x in changes
        if isinstance(x, list) and x and x[0] not in ("GroupRatio", MENU)
    ]
    kpis = {
        "unchanged": (lr or {}).get("unchanged") if lr is not None else None,
        "group_ratio_changes": len(gr_changes) if lr is not None else None,
        "model_price_changes": len(mp_changes) if lr is not None else None,
        "channel_changes": len((lr or {}).get("channel_changes") or []) if lr is not None else None,
        "blocked": len((lr or {}).get("blocked") or {}) if lr is not None else None,
        "pending_removals": len(panel["miss_items"]) if panel is not None else None,
        "skipped_or_isolated": (
            ((lr or {}).get("skipped_excluded", 0) + len(panel["losses"]))
            if panel is not None
            else None
        ),
    }

    return {
        "service": service_state,
        "overview": ov,
        "selected_code": u["code"] if u else "",
        "upstream": panel,
        "kpis": kpis,
        "history": hist,
        "logs": LOG_BUFFER.get_logs(250),
        "token_info": get_token_info(),
        "doc_ai": doc_ai,
    }
