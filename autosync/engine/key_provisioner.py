import hashlib
import secrets

from ..storage.repo import save_key, token


def provision(vault, u, g, api, prefix, dry):
    row = token(vault.db, u, g)
    if row and row["source"] == "manual_fallback":
        return vault.get(u, g)
    if u["access_mode"] == "manual":
        return None
    items = api.tokens()
    stem = prefix + u["code"] + "-" + hashlib.sha256(g.encode()).hexdigest()[:8]
    if row:
        name = row["token_name"]
    else:
        if any(x["name"] == stem or x["name"].startswith(stem + "-") for x in items):
            raise ValueError("发现台账外同名 Key")
        if dry:
            return None
        name = stem + "-" + secrets.token_hex(4)
        vault.db.execute(
            """INSERT INTO upstream_tokens(upstream_code,upstream_group,source,token_name,status)
   VALUES(?,?,'auto_created',?,'pending')""",
            (u["code"], g, name),
        )
        try:
            api.create(name, g)
        except (OSError, RuntimeError):
            pass
        items = api.tokens()
    found = [x for x in items if x["name"] == name]
    if len(found) != 1:
        raise ValueError("Key 未确认，请人工核对")
    x = found[0]
    if (
        x["group"] != g
        or x["expired_time"] != -1
        or x["unlimited_quota"] is not True
        or x["status"] != 1
        or x.get("model_limits_enabled")
        or x.get("cross_group_retry")
        or (row and row["upstream_token_id"] not in (None, x["id"]))
    ):
        raise ValueError("Key 状态或归属异常")
    if row and row["status"] == "active":
        return vault.get(u, g)
    if dry:
        return None
    key = api.reveal(x["id"])
    save_key(vault, u, g, key, x["id"], name)
    return key
