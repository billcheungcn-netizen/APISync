import json

from ..models import ChannelTypeDecision
from ..naming import channel_name, mapping
from ..storage.repo import channels, losses

CHANNEL_TYPE_OPENAI = 1
CHANNEL_TYPE_ANTHROPIC = 14
CHANNEL_TYPE_GEMINI = 24

CHANNEL_TYPE_NAMES = {
    CHANNEL_TYPE_OPENAI: "OpenAI",
    CHANNEL_TYPE_ANTHROPIC: "Anthropic",
    CHANNEL_TYPE_GEMINI: "Gemini",
}

CHANNEL_TYPE_REASON_LABELS = {
    "manual_override": "人工覆盖",
    "auto_detect": "自动识别",
    "preserve_existing": "保留现状",
    "default": "默认值",
}


def format_channel_type(channel_type: int) -> str:
    name = CHANNEL_TYPE_NAMES.get(channel_type)
    return f"{channel_type} {name}" if name else str(channel_type)


def resolve_channel_type(
    u: dict,
    group: str,
    model_names,
    api_models: dict | None = None,
    modalities: dict[str, str] | None = None,
    existing_type: int | None = None,
) -> ChannelTypeDecision:
    valid_existing = (
        existing_type if type(existing_type) is int and existing_type > 0 else None
    )
    overrides = u.get("channel_type_overrides") or {}
    if group in overrides:
        return ChannelTypeDecision(
            channel_type=overrides[group],
            reason="manual_override",
            reason_label=CHANNEL_TYPE_REASON_LABELS["manual_override"],
        )

    models = list(model_names)
    api_models = api_models or {}
    modalities = modalities or {}

    endpoints: dict[str, set[str] | None] = {}
    for m in models:
        ep = (api_models.get(m) or {}).get("supported_endpoint_types")
        if isinstance(ep, (list, tuple, set)) and ep:
            cleaned = {str(x).strip().lower() for x in ep if str(x).strip()}
            endpoints[m] = cleaned or None
        else:
            endpoints[m] = None

    all_image = bool(models) and all(modalities.get(m) == "image" for m in models)
    unknown_models = [m for m in models if endpoints[m] is None]
    known_models = [m for m in models if endpoints[m] is not None]
    gemini_models = [m for m in known_models if "gemini" in endpoints[m]]
    non_gemini_models = [m for m in known_models if "gemini" not in endpoints[m]]

    if all_image and not unknown_models and len(gemini_models) == len(models):
        return ChannelTypeDecision(
            channel_type=CHANNEL_TYPE_GEMINI,
            reason="auto_detect",
            reason_label=CHANNEL_TYPE_REASON_LABELS["auto_detect"],
        )

    warning = None
    if all_image and gemini_models and non_gemini_models:
        warning = (
            f"图片分组 {group} 仅部分模型支持 gemini"
            f"（{len(gemini_models)}/{len(models)}），未自动切换渠道类型"
        )

    if unknown_models and valid_existing is not None:
        return ChannelTypeDecision(
            channel_type=valid_existing,
            reason="preserve_existing",
            reason_label=CHANNEL_TYPE_REASON_LABELS["preserve_existing"],
            warning=warning,
        )

    default_type = u["default_channel_type"]
    protocol_hint = None
    if models and not unknown_models and not all_image:
        if (
            all("gemini" in endpoints[m] for m in models)
            and default_type != CHANNEL_TYPE_GEMINI
        ):
            protocol_hint = (
                f"分组 {group}：上游支持原生协议"
                f"（gemini，对应 {format_channel_type(CHANNEL_TYPE_GEMINI)}），"
                "可用类型覆盖启用"
            )
        elif (
            all("anthropic" in endpoints[m] for m in models)
            and default_type != CHANNEL_TYPE_ANTHROPIC
        ):
            protocol_hint = (
                f"分组 {group}：上游支持原生协议"
                f"（anthropic，对应 {format_channel_type(CHANNEL_TYPE_ANTHROPIC)}），"
                "可用类型覆盖启用"
            )

    return ChannelTypeDecision(
        channel_type=default_type,
        reason="default",
        reason_label=CHANNEL_TYPE_REASON_LABELS["default"],
        warning=warning,
        protocol_hint=protocol_hint,
    )


def csv(s):
    return {v.strip() for v in s.split(",") if v.strip()}


def owned(site, row, code):
    c = site.get(row["local_channel_id"])
    if (
        c["id"] != row["local_channel_id"]
        or c["tag"] != row["local_channel_tag"]
        or c["tag"] != "autosync:" + code
    ):
        raise ValueError("渠道 ID 或标签不匹配")
    return c


def status(site, row, code, s):
    c = owned(site, row, code)
    if c["status"] != s:
        site.status(c["id"], s)
    if owned(site, row, code)["status"] != s:
        raise ValueError("渠道状态回读失败")


def disable(db, site, code, g, reason="disabled_by_sync"):
    row = channels(db, code)[g]
    c = owned(site, row, code)
    if c["status"] == 1:
        status(site, row, code, 2)
        db.execute(
            "UPDATE managed_channels SET status=? WHERE upstream_code=? AND upstream_group=?",
            (reason, code, g),
        )
    elif reason == "disabled_by_loss" and row["status"] == "disabled_by_sync":
        db.execute(
            "UPDATE managed_channels SET status='disabled_by_loss' WHERE upstream_code=? AND upstream_group=?",
            (code, g),
        )


def reconcile(db, site, u, p):
    code = u["code"]
    g = p.origin
    if not p.names or not p.key or any((g, m) in losses(db, code) for m in p.names):
        raise ValueError("不能发布空渠道或隔离模型")
    tag = "autosync:" + code
    revision = db.execute(
        "SELECT nonce_b64 FROM upstream_tokens JOIN secrets_vault ON secret_ref=secret_key WHERE upstream_code=? AND upstream_group=?",
        (code, g),
    ).fetchone()[0]
    row = channels(db, code).get(g)
    existing = owned(site, row, code) if row else None
    if p.channel_type is not None:
        target_type = p.channel_type
    else:
        target_type = resolve_channel_type(
            u,
            g,
            list(p.names.keys()),
            modalities=p.modalities,
            existing_type=existing.get("type") if existing else None,
        ).channel_type
    fields = {
        "group": p.group,
        "models": ",".join(sorted(p.names.values())),
        "model_mapping": json.dumps(mapping(p.names)),
        "base_url": u["base_url"],
        "type": target_type,
    }
    if row:
        c = existing
        if row["status"] == "disabled_by_loss":
            raise ValueError("渠道已隔离")
        patch = {k: v for k, v in fields.items() if c.get(k) != v}
        if json.loads(c.get("model_mapping") or "{}") == mapping(p.names):
            patch.pop("model_mapping", None)
        if row["key_revision"] != revision:
            patch["key"] = p.key
        if patch:
            site.patch(c["id"], **patch)
        if row["status"] == "disabled_by_sync" and c["status"] == 2:
            status(site, row, code, 1)
    else:
        i = site.create(dict(**fields, tag=tag, name=channel_name(u, g), key=p.key))
        row = {"local_channel_id": i, "local_channel_tag": tag}
    c = owned(site, row, code)
    if (
        c["group"] != p.group
        or csv(c["models"]) != set(p.names.values())
        or json.loads(c.get("model_mapping") or "{}") != mapping(p.names)
        or c["base_url"] != u["base_url"]
        or c["type"] != fields["type"]
    ):
        raise ValueError("渠道回读不一致")
    state = "enabled" if c["status"] == 1 else "manual_disabled"
    db.execute(
        """INSERT INTO managed_channels(upstream_code,upstream_group,local_group,local_channel_id,local_channel_name,local_channel_tag,key_revision,status,last_models_json)
 VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(upstream_code,upstream_group) DO UPDATE SET key_revision=excluded.key_revision,local_group=excluded.local_group,local_channel_name=excluded.local_channel_name,status=excluded.status,missing_group_streak=0,last_models_json=excluded.last_models_json,updated_at=unixepoch()""",
        (
            code,
            g,
            p.group,
            c["id"],
            c["name"],
            tag,
            revision,
            state,
            json.dumps(p.names),
        ),
    )
    return c
