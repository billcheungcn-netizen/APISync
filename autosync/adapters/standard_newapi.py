import math
from typing import Any

from ..engine.pricing_guard import is_valid_model_name


def _parse_supported_endpoint_types(raw: Any) -> list[str] | None:
    if not isinstance(raw, list) or any(not isinstance(x, str) for x in raw):
        return None
    cleaned = list(dict.fromkeys(x.strip().lower() for x in raw if x.strip()))
    return cleaned or None


def parse(data):
    if not isinstance(data, dict) or (
        "success" in data and data.get("success") is not True
    ):
        raise RuntimeError("上游 API 返回失败或异常数据结构")
    raw_items = data.get("data")
    raw_ratios = data.get("group_ratio")
    if not isinstance(raw_items, list) or not isinstance(raw_ratios, dict):
        raise TypeError("上游 API 缺少合法的 data 列表或 group_ratio 对象")

    group_ratios: dict[str, float] = {}
    for g, r in raw_ratios.items():
        if not isinstance(g, str) or isinstance(r, bool):
            continue
        gs = g.strip()
        if not gs:
            continue
        try:
            fv = float(r)
            if math.isfinite(fv) and fv >= 0:
                group_ratios[gs] = fv
        except (TypeError, ValueError):
            continue

    if len(group_ratios) != len(raw_ratios) or any(
        key != key.strip() for key in raw_ratios
    ):
        raise ValueError("上游分组倍率异常")
    models: dict[str, dict[str, Any]] = {}
    duplicate_models: set[str] = set()
    malformed_models: set[str] = set()
    unnamed_malformed_count = 0
    seen_any_names: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            unnamed_malformed_count += 1
            continue
        raw_name = item.get("model_name")
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        if not name:
            unnamed_malformed_count += 1
            continue
        if not is_valid_model_name(name):
            malformed_models.add(name)
            continue
        if name in seen_any_names:
            duplicate_models.add(name)
            models.pop(name, None)
            continue
        seen_any_names.add(name)
        qt_raw = item.get("quota_type")
        mp_raw = item.get("model_price")
        mr_raw = item.get("model_ratio")
        cr_raw = item.get("completion_ratio")
        if (
            not isinstance(qt_raw, int)
            or isinstance(qt_raw, bool)
            or qt_raw not in (0, 1)
            or any(isinstance(x, bool) for x in (mp_raw, mr_raw, cr_raw))
        ):
            malformed_models.add(name)
            continue
        eg_raw = item.get("enable_groups")
        if not isinstance(eg_raw, list) or any(not isinstance(g, str) for g in eg_raw):
            malformed_models.add(name)
            continue
        try:
            mp = float(0.0 if mp_raw is None else mp_raw)
            mr = float(0.0 if mr_raw is None else mr_raw)
            cr = float(1.0 if cr_raw is None else cr_raw)
        except (TypeError, ValueError):
            malformed_models.add(name)
            continue
        models[name] = {
            "model_name": name,
            "quota_type": qt_raw,
            "model_price": mp if (math.isfinite(mp) and mp >= 0) else -1.0,
            "model_ratio": mr if (math.isfinite(mr) and mr >= 0) else -1.0,
            "completion_ratio": cr if (math.isfinite(cr) and cr >= 0) else -1.0,
            "billing_mode": str(item.get("billing_mode") or "").strip(),
            "billing_expr": str(item.get("billing_expr") or "").strip(),
            "enable_groups": [g.strip() for g in eg_raw if g.strip()],
            "supported_endpoint_types": _parse_supported_endpoint_types(
                item.get("supported_endpoint_types")
            ),
        }
    if duplicate_models:
        for dm_name in duplicate_models:
            models.pop(dm_name, None)
    return {
        "group_ratio": group_ratios,
        "models": models,
        "duplicate_models": sorted(duplicate_models),
        "malformed_models": sorted(malformed_models),
        "unnamed_malformed_count": unnamed_malformed_count,
    }
