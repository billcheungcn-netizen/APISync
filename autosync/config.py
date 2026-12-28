import json
import math
import re
from pathlib import Path

from .engine.pricing_guard import (
    WEBHOOK_ALLOWED_HOSTS,
    extract_numbers_from_expr,
    is_valid_positive_number,
)
from .naming import local, safe
from .security import host


def require(cond):
    if not cond:
        raise ValueError("配置字段或取值不合法")


def positive(n):
    return type(n) in (int, float) and math.isfinite(n) and n > 0


def shape(x, ref):
    if isinstance(ref, dict):
        require(isinstance(x, dict))
        if ref:
            require(x.keys() == ref.keys())
            for k, v in ref.items():
                shape(x[k], v)
    elif isinstance(ref, list):
        require(
            isinstance(x, list) and all(isinstance(v, str) and v.strip() for v in x)
        )
    elif type(ref) is float:
        require(positive(x))
    else:
        require(type(x) is type(ref) and (type(x) != int or x > 0))


def load(path):
    def unique(pairs):
        require(len(dict(pairs)) == len(pairs))
        return dict(pairs)

    cfg = json.loads(
        Path(path).read_text(encoding="utf-8-sig"), object_pairs_hook=unique
    )
    return validate(cfg)


def validate(cfg):
    template = json.loads(
        (Path(__file__).parents[1] / "config.example.json").read_text(encoding="utf8")
    )
    sample = template.pop("upstreams")[0]
    sample["group_markups"] = {}
    require(isinstance(cfg, dict) and isinstance(cfg.get("upstreams"), list))
    if isinstance(cfg.get("local_site"), dict):
        cfg["local_site"].setdefault("managed_video_plugin", False)
    shape({k: v for k, v in cfg.items() if k != "upstreams"}, template)
    site = cfg["local_site"]
    local_host = host(site["base_url"])
    require(
        cfg["schema_version"] == 2
        and "https://" + local_host == site["base_url"]
        and bool(site["allowed_hosts"])
        and local_host in site["allowed_hosts"]
        and site["user_id"].isdigit()
        and site["managed_tag_prefix"] == "autosync"
    )
    d = cfg["defaults"]
    require(
        d["circuit_breaker"]["max_ratio"] >= 1
        and cfg["scheduler"]["max_concurrent_upstreams"] <= 10
    )
    require(all(v <= 1 for k, v in d["channel_sync"].items() if k.endswith("_ratio")))
    require(not d["reconciliation"]["auto_disable_on_severe_loss"])
    hook = cfg["webhook"]
    if hook["url"]:
        require(host(hook["url"]) in WEBHOOK_ALLOWED_HOSTS.get(hook["type"], set()))
    codes = set()
    aliases = {"group": set(), "model": set()}
    for u in cfg["upstreams"]:
        require(isinstance(u, dict))
        for k in ("model_prefix_separator", "default_channel_type", "default_markup"):
            u.setdefault(k, d[k])
        u.setdefault("model_modality_overrides", {})
        u.setdefault("manual_price_overrides", {})
        u.setdefault("access_mode", "auto")
        shape(u, sample)
        code = u["code"]
        require(re.fullmatch("[a-z][a-z0-9]{1,9}", code) and code not in codes)
        codes.add(code)
        require(
            "https://" + host(u["base_url"]) == u["base_url"]
            and u["pricing_path"] == "/api/pricing"
        )
        require(
            u["access_mode"] in ("manual", "auto")
            and (
                u["user_id"].isdigit()
                if u["access_mode"] == "auto"
                else not u["auto_disable_on_severe_loss"]
            )
        )
        require(
            u["channel_name_template"] == sample["channel_name_template"]
            and re.fullmatch("[-_.]", u["model_prefix_separator"])
        )
        for val in (code, u["public_name"]):
            safe(u, val)
        for kind in ("model", "group"):
            names = [local(u, kind, raw) for raw in u[kind + "_aliases"] if raw.strip()]
            require(
                len(set(names)) == len(u[kind + "_aliases"])
                and all(positive(x) for x in u[kind + "_markups"].values())
            )
            require(not aliases[kind].intersection(names))
            aliases[kind].update(names)
        require(
            all(type(n) is int and n > 0 for n in u["channel_type_overrides"].values())
        )
        require(
            set(u["model_modality_overrides"].values())
            <= {"text", "audio", "image", "video"}
        )
        require(isinstance(u["manual_price_overrides"], dict))
        for m_name, ov in u["manual_price_overrides"].items():
            require(isinstance(m_name, str) and bool(m_name.strip()))
            require(isinstance(ov, dict))
            ov_kind = ov.get("kind")
            if ov_kind == "model_price":
                require(positive(ov.get("price")))
            elif ov_kind == "token_ratio":
                require(
                    positive(ov.get("model_ratio"))
                    and positive(ov.get("completion_ratio"))
                )
            elif ov_kind == "tiered_expr":
                expr = ov.get("expr")
                require(
                    isinstance(expr, str)
                    and 0 < len(expr.strip()) <= 2000
                    and not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", expr)
                )
                nums = extract_numbers_from_expr(expr)
                require(bool(nums) and all(is_valid_positive_number(n) for n in nums))
            else:
                require(False)
    return cfg
