import json
import time
from collections import defaultdict

from ..models import ManagedChannelPlan
from ..naming import local
from ..storage.repo import baselines, channels, losses
from . import pricing_guard as guard
from .video_plugin_sync import spec_from_expr


def connected(edges, bad):
    # 模型底价跨分组共享，连通分量中的倍率和底价必须一起回退。
    frozen = set(bad)
    while True:
        before = len(frozen)
        for g, m in edges:
            if ("group", g) in frozen or ("model", m) in frozen:
                frozen.update([("group", g), ("model", m)])
        if before == len(frozen):
            return frozen


def removal(row, desired, cfg, now, force=False):
    previous = json.loads(row["last_models_json"])
    counts = json.loads(row["model_miss_counts_json"])
    events = [
        e for e in json.loads(row["remove_events_24h_json"]) if e[0] > now - 86400
    ]
    missing = set(previous) - desired
    counts = {m: counts.get(m, 0) + 1 for m in missing}
    remove = {m for m, n in counts.items() if n >= cfg["remove_after_misses"]}
    history = {m for _, m in events} | remove
    ratio_exceeded = not force and (
        len(remove) > len(previous) * cfg["max_remove_ratio"]
        or len(history) > len(set(previous) | history) * cfg["max_24h_remove_ratio"]
    )
    if remove and (ratio_exceeded or len(desired) < cfg["min_remaining_models"]):
        raise ValueError("模型下架超过保护阈值")
    return missing - remove, counts, events + [[now, m] for m in remove]


def vector(r, ratio):
    return guard.effective_price_vector_dec(
        r["kind"], r["base_nums"], ratio, r["multiplies_gr"]
    )


def plan(db, cfg, u, source, report, force=False):
    code = u["code"]
    old = channels(db, code)
    bg = baselines(db, code, "group")
    bm = baselines(db, code, "model")
    quarantine = losses(db, code)
    api = source.api
    defaults = cfg["defaults"]
    limits = defaults["channel_sync"]
    breaker = defaults["circuit_breaker"]

    def trip(a, b):
        if force:
            return False
        return guard.exceeds_circuit_breaker(
            a, b, breaker["max_ratio"], breaker["enabled"]
        )

    excluded_groups = set(u["exclude_groups"]) & set(api["group_ratio"])
    groups = set(api["group_ratio"]) - set(u["exclude_groups"])
    active = {g for g, r in old.items() if r["status"] == "enabled"}
    missing = active - groups
    if (
        not groups
        or not api["models"]
        or api["unnamed_malformed_count"]
        or api["duplicate_models"]
        or any(guard.is_valid_model_name(m) for m in api["malformed_models"])
    ):
        raise ValueError("上游返回不完整")
    if not force and len(missing) > len(active) * limits["max_group_disappear_ratio"]:
        raise ValueError("分组消失过多")
    ratios = {}
    by_model = defaultdict(list)
    bad = set()
    for g in sorted(groups):
        ratio = guard.round_num(
            guard.to_decimal(api["group_ratio"][g])
            * guard.to_decimal(u["group_markups"].get(g, u["default_markup"]))
        )
        if (
            ratio < defaults["group_ratio_sync"]["min_group_ratio"]
            or ratio > defaults["group_ratio_sync"]["max_empty_group_ratio"]
        ):
            bad.add(("group", g))
        ratios[g] = ratio
    skipped_excluded = len(excluded_groups)
    for m, item in api["models"].items():
        if m in u["exclude_models"]:
            skipped_excluded += 1
            continue
        for g in sorted(groups.intersection(item["enable_groups"])):
            if (g, m) not in quarantine:
                by_model[m].append(g)
    report["skipped_excluded"] = skipped_excluded
    report["target_ratios"] = dict(ratios)
    edges = {(g, m) for m, gs in by_model.items() for g in gs}
    names = defaultdict(dict)
    model_modalities: dict[str, str] = {}
    prices = {}
    blocked = report["blocked"]
    blocked_details = report.setdefault("blocked_details", {})
    report["unsupported_names"] = len(api["malformed_models"])
    overrides_map = u.get("manual_price_overrides") or {}
    doc_map = dict(source.doc or {})
    managed_video_plugin = bool(cfg["local_site"].get("managed_video_plugin", False))
    for m, item in api["models"].items():
        if m not in by_model:
            continue
        gs = by_model[m]
        mode = guard.classify_model_modality(
            m, item, doc_item=doc_map.get(m), overrides=u["model_modality_overrides"]
        )
        if mode == "unknown" and item["quota_type"] == 0:
            mode = "text"
        model_modalities[m] = mode
        oldprice = bm.get(m, (None, None))[1]
        cur = guard._current_billing_info(m, {}, {}, {}, {}, {}, True)
        if oldprice:
            cur = dict(oldprice, nums=oldprice["base_nums"])
        ov = overrides_map.get(m)
        if ov and m not in set(u["locked_models"]):
            ov_kind = ov["kind"]
            if ov_kind == "model_price":
                p_val = guard.round_num(guard.to_decimal(ov["price"]), 6)
                r = {
                    "ok": True,
                    "status": "manual_override",
                    "kind": "model_price",
                    "payload": p_val,
                    "base_nums": [p_val],
                    "expr": "",
                    "multiplies_gr": True,
                    "reason": "",
                }
            elif ov_kind == "token_ratio":
                mr = guard.round_num(guard.to_decimal(ov["model_ratio"]), 6)
                cr = guard.round_num(guard.to_decimal(ov["completion_ratio"]), 6)
                r = {
                    "ok": True,
                    "status": "manual_override",
                    "kind": "token_ratio",
                    "payload": (mr, cr),
                    "base_nums": [mr, cr],
                    "expr": "",
                    "multiplies_gr": True,
                    "reason": "",
                }
            else:
                expr = ov["expr"].strip()
                nums = guard.extract_numbers_from_expr(expr)
                r = {
                    "ok": True,
                    "status": "manual_override",
                    "kind": "tiered_expr",
                    "payload": expr,
                    "base_nums": nums,
                    "expr": expr,
                    "multiplies_gr": cfg["local_site"][
                        "tiered_expr_multiplies_group_ratio"
                    ],
                    "reason": "",
                }
        else:
            r = guard.resolve_model_mirror_base(
                m,
                mode,
                gs,
                {g: g for g in gs},
                u["default_markup"],
                u["group_markups"],
                u["model_markups"],
                api,
                doc_map,
                cur,
                cfg["local_site"]["tiered_expr_multiplies_group_ratio"],
                set(u["locked_models"]),
                True,
                use_task_usage_for_video_req=managed_video_plugin,
            )
            for w in r.get("warnings") or []:
                if w not in report["warnings"]:
                    report["warnings"].append(w)
        floor_k = (
            "text_ratio"
            if (
                r.get("status") == "verified_chat"
                or (mode == "text" and r.get("kind") == "tiered_expr")
            )
            else guard._floor_key(mode, r["kind"])
        )
        floor = defaults["min_prices"][floor_k]
        local_m = local(u, "model", m)
        video_spec = (
            spec_from_expr(m, r.get("expr", ""))
            if (
                managed_video_plugin
                and r["ok"]
                and r.get("kind") == "tiered_expr"
                and mode == "video"
            )
            else None
        )
        prefix_usage_err = (
            r["ok"]
            and r.get("kind") == "tiered_expr"
            and guard.expr_uses_task_usage(r.get("expr", ""))
            and local_m != m
            and video_spec is None
        )
        if (
            not r["ok"]
            or not r["base_nums"]
            or prefix_usage_err
            or any(guard.below_min_floor(vector(r, ratios[g]), floor) for g in gs)
        ):
            st = (
                r["status"]
                if not r["ok"]
                else ("prefix_usage" if prefix_usage_err else "floor")
            )
            blocked[m] = st
            min_eff = None
            if r["ok"] and r["base_nums"]:
                eff_vals = [float(x) for g in gs for x in vector(r, ratios[g])]
                if eff_vals:
                    min_eff = min(eff_vals)
            blocked_details[m] = {
                "model": m,
                "status": st,
                "reason": r.get("reason")
                or (
                    f"主站 New API 要求含 u(...) 任务参数的阶梯计费模型先在任务插件注册（当前本地名 {local_m} != 原名 {m}）；请在「连接与通知」开启「托管通用视频任务插件」自动同步带前缀模型，或去前缀使用原名"
                    if prefix_usage_err
                    else (
                        f"折算后最低实售价 ({guard.fmt_num(min_eff)}) 低于最低底价护栏 ({guard.fmt_num(floor)})"
                        if st == "floor" and min_eff is not None
                        else ""
                    )
                ),
                "modality": mode,
                "groups": list(gs),
                "api_quota_type": item.get("quota_type"),
                "api_billing_mode": item.get("billing_mode", ""),
                "api_model_ratio": item.get("model_ratio"),
                "api_completion_ratio": item.get("completion_ratio"),
                "api_model_price": item.get("model_price"),
                "api_billing_expr": item.get("billing_expr", ""),
                "target_ratios": {g: ratios[g] for g in gs},
                "floor": floor,
                "min_effective": min_eff,
                "has_override": m in overrides_map,
            }
            if oldprice:
                bad.add(("model", m))
            continue
        if (
            not force
            and oldprice
            and (
                oldprice["kind"] != r["kind"]
                or (
                    guard.expr_shape(oldprice["expr"]) != guard.expr_shape(r["expr"])
                    and not (
                        oldprice["kind"] == "tiered_expr"
                        and r["kind"] == "tiered_expr"
                        and guard.is_equivalent_video_req_migration(
                            oldprice["expr"], r["expr"]
                        )
                    )
                )
            )
        ):
            bad.add(("model", m))
        prices[m] = {
            k: r[k] for k in ("kind", "payload", "base_nums", "expr", "multiplies_gr")
        }
        # 只对最终售价做单轮和累计比较，保留原始分组维度的首轮基线；
        # 人工 --force 放行超阈值涨跌或计费形态迁移时，刷新该组基线以免后续常规巡检被永久冻结。
        anchors = dict(oldprice.get("anchors", {})) if oldprice else {}
        for g in gs:
            target = vector(r, ratios[g])
            if g in anchors and (
                trip(anchors[g], target)
                or (g in bg and trip(vector(oldprice, bg[g][1]), target))
            ):
                bad.add(("model", m))
            if force and (
                g not in anchors
                or guard.exceeds_circuit_breaker(
                    anchors[g], target, breaker["max_ratio"], breaker["enabled"]
                )
            ):
                anchors[g] = [str(x) for x in target]
            else:
                anchors.setdefault(g, [str(x) for x in target])
            names[g][m] = local(u, "model", m)
        prices[m]["anchors"] = anchors
    updates = {}
    pending_removals = []
    now = int(time.time())
    for g, row in old.items():
        prior = json.loads(row["last_models_json"])
        edges.update(
            (g, m)
            for m in prior
            if (g, m) not in quarantine and row["status"] != "disabled_by_loss"
        )
        if g not in groups:
            if (
                row["status"] == "enabled"
                and row["missing_group_streak"] + 1
                < limits["group_disable_after_misses"]
            ):
                bad.add(("group", g))
                pending_removals.append(
                    {
                        "group": g,
                        "model": "__group__",
                        "misses": row["missing_group_streak"] + 1,
                        "threshold": limits["group_disable_after_misses"],
                    }
                )
            continue
        if row["status"] == "disabled_by_loss":
            names.pop(g, None)
            continue
        if row["status"] == "disabled_by_sync":
            continue
        keep, counts, events = removal(
            row,
            set(names[g]) | {m for a, m in quarantine if a == g},
            limits,
            now,
            force=force,
        )
        updates[g] = (counts, events)
        for m in sorted(keep):
            pending_removals.append(
                {
                    "group": g,
                    "model": m,
                    "misses": counts.get(m, 1),
                    "threshold": limits["remove_after_misses"],
                }
            )
        for m in keep:
            if m not in bm:
                raise ValueError("缺少旧价格基线")
            bad.add(("model", m))
        if len(names[g]) < limits["min_upstream_group_models"]:
            bad.add(("group", g))
    report["pending_removals"] = pending_removals
    frozen = connected(edges, bad)
    report["frozen"] = sorted([list(x) for x in frozen])
    plans = []
    for g in sorted(groups):
        if ("group", g) in frozen or len(names[g]) < limits[
            "min_upstream_group_models"
        ]:
            continue
        plans.append(
            ManagedChannelPlan(
                g,
                local(u, "group", g),
                names[g],
                ratios[g],
                modalities={
                    m: model_modalities[m]
                    for m in names[g]
                    if m in model_modalities
                },
            )
        )
    return plans, prices, updates, missing
