import json
import re

from ..engine.pricing_guard import REQUIRED_LOCAL_OPTIONS as PRICES
from ..security import host
from .http_base import Client

MENU = "UserUsableGroups"
_PLUGIN_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


def _safe_plugin_key(key):
    if not isinstance(key, str) or not _PLUGIN_KEY_RE.fullmatch(key):
        raise ValueError("插件标识非法")
    return key


class Local(Client):
    def __init__(self, site, token):
        base = str(site.get("base_url") or "").strip().rstrip("/")
        allowed = set(site.get("allowed_hosts") or [])
        try:
            h = host(base)
        except ValueError:
            h = ""
        if not base or not token or "https://" + h != base or h not in allowed:
            raise ValueError("主站凭据或地址无效")
        super().__init__(site, token)

    def options(self):
        raw = {x["key"]: x["value"] for x in self.call("/api/option/")}
        out = {
            k: json.loads(
                "{}" if k.startswith("billing_setting.") and raw[k] == "" else raw[k]
            )
            for k in (*PRICES, MENU)
        }
        out["GroupGroupRatio"] = json.loads(raw.get("GroupGroupRatio") or "{}")
        if not all(isinstance(x, dict) for x in out.values()):
            raise ValueError("选项异常")
        return out

    def put(self, k, value):
        self.call(
            "/api/option/",
            {"key": k, "value": json.dumps(value, ensure_ascii=False, allow_nan=False)},
            "PUT",
        )

    def channels(self):
        return self.pages("/api/channel/")

    def get(self, i):
        return self.call(f"/api/channel/{int(i)}")

    def create(self, c):
        r = self.call("/api/channel/", {"mode": "single", "channel": c})
        if type(r["id"]) != int or r["id"] <= 0 or r["ids"] != [r["id"]]:
            raise ValueError("新渠道 ID 未确认")
        return r["id"]

    def patch(self, i, **kwargs):
        self.call("/api/channel/", dict(id=i, **kwargs), "PUT")

    def status(self, i, s):
        self.call(f"/api/channel/{int(i)}/status", {"status": s})

    def logs(self, i, start, end):
        return self.pages(
            "/api/log/", type=2, channel=i, start_timestamp=start, end_timestamp=end
        )

    def task_plugins(self):
        return self.call("/api/plugin/task") or []

    def task_plugin(self, key):
        return self.call(f"/api/plugin/task/{_safe_plugin_key(key)}")

    def task_plugin_versions(self, key):
        return self.call(f"/api/plugin/task/{_safe_plugin_key(key)}/versions") or []

    def put_task_plugin(self, source):
        return self.call("/api/plugin/task", {"source": source}, "PUT")

    def activate_task_plugin(self, key, version):
        return self.call(
            f"/api/plugin/task/{_safe_plugin_key(key)}/activate",
            {"version": str(version)},
            "POST",
        )

    def set_task_plugin_status(self, key, enabled):
        return self.call(
            f"/api/plugin/task/{_safe_plugin_key(key)}/status",
            {"enabled": bool(enabled)},
            "POST",
        )

    def preview_model_pricing(self, model_name, billing_mode, billing_expr):
        return self.call(
            "/api/option/model_pricing/preview",
            {
                "model_name": model_name,
                "pricing": {
                    "billing_setting.billing_mode": billing_mode,
                    "billing_setting.billing_expr": billing_expr,
                },
            },
            "POST",
        )
