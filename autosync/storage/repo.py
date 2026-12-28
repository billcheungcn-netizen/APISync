import json

from .db import transaction


def channels(db, code):
    return {
        r["upstream_group"]: dict(r)
        for r in db.execute(
            "SELECT * FROM managed_channels WHERE upstream_code=?", (code,)
        )
    }


def losses(db, code):
    return {
        (r["upstream_group"], r["upstream_model"]): r
        for r in db.execute(
            "SELECT * FROM loss_quarantine WHERE upstream_code=? AND released_at IS NULL",
            (code,),
        )
    }


def baselines(db, code, kind):
    return {
        r["upstream_origin_key"]: (
            r["current_local_key"],
            json.loads(r["payload_json"]),
        )
        for r in db.execute(
            "SELECT * FROM price_baselines WHERE upstream_code=? AND entity_type=?",
            (code, kind),
        )
    }


def remember(db, code, kind, origin, name, payload):
    db.execute(
        "INSERT OR REPLACE INTO price_baselines VALUES(?,?,?,?,?,unixepoch())",
        (code, kind, origin, name, json.dumps(payload)),
    )
    db.execute(
        "UPDATE alias_history SET completed_at=unixepoch() WHERE upstream_code=? AND entity_type=? AND upstream_origin_key=? AND new_local_key=? AND completed_at IS NULL",
        (code, kind, origin, name),
    )


def stage_alias(db, code, kind, origin, old, new):
    row = db.execute(
        "SELECT new_local_key FROM alias_history WHERE upstream_code=? AND entity_type=? AND upstream_origin_key=? AND completed_at IS NULL",
        (code, kind, origin),
    ).fetchone()
    if row and row[0] != new:
        raise ValueError("请先完成上次改名")
    if old != new and not row:
        db.execute(
            "INSERT INTO alias_history VALUES(NULL,?,?,?,?,?,unixepoch(),NULL)",
            (code, kind, origin, old, new),
        )


def token(db, u, g):
    return db.execute(
        "SELECT * FROM upstream_tokens WHERE upstream_code=? AND upstream_group=?",
        (u["code"], g),
    ).fetchone()


def save_key(vault, u, g, key, tid=None, name=""):
    if not g.strip():
        raise ValueError("缺少分组")
    with transaction(vault.db):
        ref = vault.put(u, g, key)
        vault.db.execute(
            """INSERT OR REPLACE INTO upstream_tokens(upstream_code,upstream_group,source,upstream_token_id,token_name,secret_ref,status,last_verified_at)
  VALUES(?,?,?,?,?,?,'active',unixepoch())""",
            (
                u["code"],
                g,
                "manual_fallback" if tid is None else "auto_created",
                tid,
                name,
                ref,
            ),
        )


def get_setting(db, key, default=None):
    row = db.execute("SELECT value FROM kv_settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(db, key, value):
    with transaction(db):
        db.execute(
            "INSERT OR REPLACE INTO kv_settings(key,value,updated_at) VALUES(?,?,unixepoch())",
            (key, str(value)),
        )


def reset_miss_counts(db, code=None, group=None, model=None, clear_all=False):
    with transaction(db):
        if clear_all:
            if code:
                db.execute(
                    "UPDATE managed_channels SET model_miss_counts_json='{}',missing_group_streak=0 WHERE upstream_code=?",
                    (code,),
                )
            else:
                db.execute(
                    "UPDATE managed_channels SET model_miss_counts_json='{}',missing_group_streak=0"
                )
            return
        if not code or not group:
            raise ValueError("重置单个防抖计数时必须指定上游和分组")
        row = db.execute(
            "SELECT model_miss_counts_json FROM managed_channels WHERE upstream_code=? AND upstream_group=?",
            (code, group),
        ).fetchone()
        if not row:
            return
        if model == "__group__" or not model:
            db.execute(
                "UPDATE managed_channels SET missing_group_streak=0 WHERE upstream_code=? AND upstream_group=?",
                (code, group),
            )
        else:
            counts = json.loads(row["model_miss_counts_json"] or "{}")
            counts.pop(model, None)
            db.execute(
                "UPDATE managed_channels SET model_miss_counts_json=? WHERE upstream_code=? AND upstream_group=?",
                (json.dumps(counts), code, group),
            )


def list_snapshots(db, code=None, limit=20):
    if code:
        rows = db.execute(
            "SELECT snapshot_id,run_id,upstream_code,created_at,managed_keys_snapshot_json,write_state FROM option_snapshots WHERE upstream_code=? AND write_state='done' ORDER BY snapshot_id DESC LIMIT ?",
            (code, limit),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT snapshot_id,run_id,upstream_code,created_at,managed_keys_snapshot_json,write_state FROM option_snapshots WHERE write_state='done' ORDER BY snapshot_id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    out = []
    for r in rows:
        try:
            opt_name, delta = json.loads(r["managed_keys_snapshot_json"])
        except (ValueError, TypeError):
            continue
        out.append(
            {
                "snapshot_id": r["snapshot_id"],
                "run_id": r["run_id"],
                "upstream_code": r["upstream_code"],
                "created_at": r["created_at"],
                "option_name": opt_name,
                "keys": sorted(delta.keys()),
                "count": len(delta),
                "rollbackable": all(
                    v[1] is not None and v[2] is not None for v in delta.values()
                ),
            }
        )
    return out
