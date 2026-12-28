import json
import time
from collections import Counter, defaultdict
from decimal import Decimal

from ..clients.local_newapi import MENU
from ..storage import repo
from ..storage.db import transaction
from . import channel_reconciler as ch
from .option_writer import Writer


def enforce(db, site, u, cfg):
    code = u["code"]
    active = repo.losses(db, code)
    if not active:
        return
    rows = repo.channels(db, code)
    writer = Writer(db, site, code, None)
    writer.recover()
    for g in sorted({g for g, _ in active}):
        row = rows[g]
        c = ch.owned(site, row, code)
        names = json.loads(row["last_models_json"])
        mapped = json.loads(c.get("model_mapping") or "{}")
        denied = {n for n in ch.csv(c["models"]) if (g, mapped.get(n, n)) in active}
        denied.update(names[m] for a, m in active if a == g and m in names)
        remain = ch.csv(c["models"]) - denied
        if not remain:
            ch.disable(db, site, code, g, "disabled_by_loss")
            k = (MENU, row["local_group"])
            if cfg["local_site"]["sync_usable_group"] and k in writer.owned():
                writer.apply({k: (g, None)})
            if ch.owned(site, row, code)["status"] == 1:
                raise ValueError("停用未生效")
        elif denied & ch.csv(c["models"]):
            site.patch(
                c["id"],
                models=",".join(sorted(remain)),
                model_mapping=json.dumps(
                    {k: v for k, v in mapped.items() if k in remain}
                ),
            )
            if ch.csv(ch.owned(site, row, code)["models"]) != remain:
                raise ValueError("下架未生效")
        db.execute(
            "UPDATE loss_quarantine SET applied_to_remote=1 WHERE upstream_code=? AND upstream_group=? AND released_at IS NULL",
            (code, g),
        )


def totals(rows, field, value, unit, start, end):
    out = defaultdict(lambda: [0, Decimal(0)])
    seen = set()
    for x in rows:
        if (
            x[field] != value
            or x["type"] != 2
            or not start <= x["created_at"] <= end
            or x["id"] in seen
            or type(x["quota"]) != int
            or x["quota"] < 0
        ):
            raise ValueError("账单不完整")
        seen.add(x["id"])
        pair = out[x["model_name"]]
        pair[0] += 1
        pair[1] += Decimal(x["quota"]) / Decimal(str(unit))
    return out


def classify(n, l, cost, revenue, target, limits):
    if not n or not l or abs(n - l) / max(n, l) > limits["ghost_cost_missing_ratio"]:
        return "ghost_cost"
    if cost <= 0:
        return "unknown"
    if revenue < cost:
        return "loss"
    ratio = revenue / cost / target
    if ratio < Decimal(str(limits["low_margin_ratio_of_target"])):
        return "low_margin"
    if ratio > Decimal(str(limits["high_margin_ratio_of_target"])):
        return "overcharge"
    return "ok"


def reconcile(db, site, api, u, cfg):
    code = u["code"]
    limits = cfg["defaults"]["reconciliation"]
    if u["access_mode"] == "manual" or not limits["enabled"]:
        return {"status": "unavailable", "profit": None}
    end = int(time.time()) - 60 * limits["settle_delay_minutes"]
    start = end - 60 * limits["lookback_minutes"] + 1
    up_unit, local_unit = api.unit(), site.unit()
    tokens = api.tokens()
    counts = Counter(x["name"] for x in tokens)
    aliases = list(
        db.execute(
            "SELECT * FROM alias_history WHERE upstream_code=? AND (completed_at IS NULL OR completed_at>=?)",
            (code, start),
        )
    )
    items = []
    skipped = []
    stops = []
    for g, row in repo.channels(db, code).items():
        t = repo.token(db, u, g)
        if (
            not t
            or not t["token_name"]
            or counts[t["token_name"]] != 1
            or t["source"] != "auto_created"
            or not any(
                x["id"] == t["upstream_token_id"]
                and x["name"] == t["token_name"]
                and x["group"] == g
                for x in tokens
            )
        ):
            skipped.append(g)
            continue
        c = ch.owned(site, row, code)
        up = totals(
            api.logs(t["token_name"], start, end),
            "token_name",
            t["token_name"],
            up_unit,
            start,
            end,
        )
        down = totals(
            site.logs(c["id"], start, end), "channel", c["id"], local_unit, start, end
        )
        names = json.loads(row["last_models_json"])
        reverse = {n: m for m, n in names.items()}
        ambiguous = set()
        for alias in aliases:
            if alias["entity_type"] == "model":
                for n in (alias["old_local_key"], alias["new_local_key"]):
                    if n in reverse and reverse[n] != alias["upstream_origin_key"]:
                        ambiguous.add(n)
                    reverse[n] = alias["upstream_origin_key"]
        by_origin = defaultdict(lambda: [0, Decimal(0)])
        for n, (count, amount) in down.items():
            m = reverse.get(n, n)
            if n not in reverse:
                ambiguous.add(n)
            by_origin[m][0] += count
            by_origin[m][1] += amount
        for m in set(up) | set(by_origin):
            n, cost = up[m]
            l, revenue = by_origin[m]
            target = Decimal(
                str(
                    u["model_markups"].get(
                        m, u["group_markups"].get(g, u["default_markup"])
                    )
                )
            )
            kind = classify(n, l, cost, revenue, target, limits)
            if ambiguous or m not in names:
                kind = "ambiguous"
            items.append((g, names.get(m, m), n, l, cost, revenue, target, kind))
            if (
                kind == "loss"
                and not db.execute(
                    "SELECT 1 FROM loss_quarantine WHERE upstream_code=? AND upstream_group=? AND upstream_model=? AND released_at>=?",
                    (code, g, m, start),
                ).fetchone()
                and n == l
                and n >= limits["min_sample_requests"]
                and cost >= Decimal(str(limits["min_cost_usd_to_alert"]))
                and u["auto_disable_on_severe_loss"]
                and not aliases
                and c["status"] == 1
                and names[m] in ch.csv(c["models"])
            ):
                stops.append((g, m, names[m]))
    cost = sum(x[4] for x in items)
    revenue = sum(x[5] for x in items)
    anomalies = sum(x[-1] != "ok" for x in items)
    state = "partial" if skipped else "ok"
    with transaction(db):
        rid = db.execute(
            """INSERT INTO reconcile_runs(upstream_code,window_start,window_end,status,total_upstream_usd,total_local_usd,total_profit_usd,anomaly_count) VALUES(?,?,?,?,?,?,?,?)""",
            (
                code,
                start,
                end,
                state,
                str(cost),
                str(revenue),
                str(revenue - cost),
                anomalies,
            ),
        ).lastrowid
        for g, m, n, l, a, b, target, kind in items:
            db.execute(
                "INSERT INTO reconcile_items VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rid,
                    g,
                    m,
                    n,
                    l,
                    str(a),
                    str(b),
                    str(b - a),
                    str(target),
                    str(b / a) if a else None,
                    kind,
                ),
            )
        for g, m, name in stops:
            db.execute(
                "INSERT OR IGNORE INTO loss_quarantine(upstream_code,upstream_group,upstream_model,local_model,reconcile_id,reason) VALUES(?,?,?,?,?,'loss')",
                (code, g, m, name, rid),
            )
    enforce(db, site, u, cfg)
    return {
        "status": state,
        "anomalies": anomalies,
        "skipped": skipped,
        "reconcile_id": rid,
        "profit": str(revenue - cost) if items else None,
    }
