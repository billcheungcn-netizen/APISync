import json
import os
import re
import tempfile
import time
import unittest
from copy import deepcopy
from pathlib import Path

from autosync.adapters.standard_newapi import parse
from autosync.clients.local_newapi import MENU, PRICES
from autosync.config import load
from autosync.engine.orchestrator import execute
from autosync.models import NormalizedPricing
from autosync.security import Vault
from autosync.storage.db import connect
from autosync.storage.repo import save_key


def _parse_fake_plugin_meta(source):
    key_m = re.search(r'key:\s*"([^"]+)"', source)
    ver_m = re.search(r'const\s+PLUGIN_VERSION\s*=\s*"([^"]+)"', source)
    hosts_m = re.search(r"const\s+ALLOWED_HOSTS\s*=\s*(\[[^\]]*\])\s*;", source)
    specs_m = re.search(
        r"const\s+MODEL_SPECS\s*=\s*(\{.*?\})\s*;\s*\nconst\s+MANAGED_STATE",
        source,
        re.DOTALL,
    )
    key = key_m.group(1) if key_m else "unknown"
    version = ver_m.group(1) if ver_m else "1.0.0"
    hosts = json.loads(hosts_m.group(1)) if hosts_m else []
    specs = json.loads(specs_m.group(1)) if specs_m else {}
    return {
        "key": key,
        "version": version,
        "channelTypes": [1],
        "allowedHosts": hosts,
        "models": list(specs.keys()),
    }


class Site:
    def __init__(self):
        self.opts = {k: {} for k in (*PRICES, MENU, "GroupGroupRatio")}
        self.rows = {}
        self.calls = []
        self.ledger = []
        self.plugins = {}

    def options(self):
        return deepcopy(self.opts)

    def channels(self):
        return deepcopy(list(self.rows.values()))

    def get(self, i):
        return deepcopy(self.rows[i])

    def put(self, k, v):
        if k == "billing_setting.billing_expr":
            for m, mode in self.opts["billing_setting.billing_mode"].items():
                if mode == "tiered_expr" and m not in v:
                    raise RuntimeError("billing expression is required")
        elif k == "billing_setting.billing_mode":
            for m, mode in v.items():
                if mode == "tiered_expr" and m not in self.opts["billing_setting.billing_expr"]:
                    raise RuntimeError("billing expression is required")
        self.calls.append(k)
        self.opts[k] = deepcopy(v)

    def create(self, c):
        i = len(self.rows) + 1
        self.rows[i] = dict(c, id=i, status=1)
        self.calls.append("create")
        return i

    def patch(self, i, **kw):
        assert "name" not in kw and "status" not in kw
        self.calls.append("patch")
        self.rows[i].update(kw)

    def status(self, i, s):
        self.calls.append(s)
        self.rows[i]["status"] = s

    def unit(self):
        return 500000

    def logs(self, *args):
        return self.ledger

    def task_plugins(self):
        out = []
        for entry in self.plugins.values():
            ver = entry["active_version"]
            src = entry["versions"][ver]
            out.append(
                {
                    "meta": _parse_fake_plugin_meta(src),
                    "source": "override",
                    "enabled": entry["enabled"],
                    "active": True,
                    "channel_count": 0,
                }
            )
        return deepcopy(out)

    def task_plugin(self, key):
        entry = self.plugins[key]
        ver = entry["active_version"]
        src = entry["versions"][ver]
        return deepcopy(
            {"meta": _parse_fake_plugin_meta(src), "source": src, "layer": "override"}
        )

    def task_plugin_versions(self, key):
        entry = self.plugins[key]
        return [
            {"key": key, "version": v, "source": s}
            for v, s in entry["versions"].items()
        ]

    def put_task_plugin(self, source):
        meta = _parse_fake_plugin_meta(source)
        key = meta["key"]
        ver = meta["version"]
        self.calls.append(f"plugin:put:{key}:{ver}")
        if key not in self.plugins:
            self.plugins[key] = {
                "active_version": ver,
                "enabled": True,
                "versions": {ver: source},
            }
        else:
            existing = self.plugins[key]["versions"].get(ver)
            if existing is not None and existing != source:
                raise RuntimeError("plugin key and version already exist with different source")
            self.plugins[key]["versions"][ver] = source
        return {"plugin": {"key": key, "version": ver}}

    def activate_task_plugin(self, key, version):
        self.calls.append(f"plugin:activate:{key}:{version}")
        assert version in self.plugins[key]["versions"]
        self.plugins[key]["active_version"] = version
        return {"pricing_issues": []}

    def set_task_plugin_status(self, key, enabled):
        self.calls.append(f"plugin:status:{key}:{enabled}")
        self.plugins[key]["enabled"] = bool(enabled)
        return {"plugin_enabled": bool(enabled)}


class API:
    def __init__(self):
        self.items = []
        self.ledger = []
        self.creates = 0
        self.data = {
            "group_ratio": {"g": 1},
            "data": [
                {
                    "model_name": "gpt-image-2",
                    "enable_groups": ["g"],
                    "quota_type": 1,
                    "model_price": 0.1,
                }
            ],
        }

    def collect(self, u):
        return NormalizedPricing(parse(self.data))

    def tokens(self):
        return deepcopy(self.items)

    def create(self, name, g):
        self.creates += 1
        self.items.append(
            {
                "id": len(self.items) + 1,
                "name": name,
                "group": g,
                "status": 1,
                "expired_time": -1,
                "unlimited_quota": True,
            }
        )

    def reveal(self, i):
        return "sk-fake-key-" + str(i)

    def unit(self):
        return 100000

    def logs(self, *args):
        return self.ledger


class Case(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.path = Path(t.name)
        self.key = self.path / "vault.key"
        self.key.write_bytes(os.urandom(32))
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        self.v = Vault(self.db, self.key)
        self.cfg = load(Path(__file__).parents[1] / "config.example.json")
        self.u = self.cfg["upstreams"][0]
        self.api = API()
        self.site = Site()

    def secret(self, g="g"):
        save_key(self.v, self.u, g, "sk-example-only")

    def auto(self):
        self.u.update(access_mode="auto", user_id="12")
        self.v.put(self.u, "", "example-only")

    def sync(self, **kwargs):
        return execute(
            self.path,
            self.v,
            self.cfg,
            self.site,
            factory=lambda u, t: self.api,
            **kwargs,
        )["s1"]

    def ok(self, **kwargs):
        r = self.sync(**kwargs)
        self.assertEqual(r["status"], "ok", r)
        return r

    def logs(self):
        for i in range(3):
            x = {"created_at": int(time.time()) - 700, "type": 2, "id": i}
            self.api.ledger.append(
                dict(
                    x,
                    token_name=self.api.items[0]["name"],
                    quota=10000,
                    model_name="gpt-image-2",
                )
            )
            self.site.ledger.append(
                dict(x, channel=1, quota=25000, model_name="s1-gpt-image-2")
            )
