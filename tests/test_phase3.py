import json
import os
from unittest.mock import patch

from autosync.clients.http_base import RemoteError, public_socket
from autosync.config import load
from autosync.engine.write_lock import write_lock
from autosync.storage.repo import channels, losses
from autosync.web.admin import Notice, change, overview, revision
from autosync.web.auth import AuthManager
from autosync.web.handlers import dashboard
from tests.support import Case


class Admin(Case):
    def setUp(self):
        super().setUp()
        self.file = self.path / "config.json"
        self.write()
        for m in [
            patch.dict(os.environ, {"LOCAL_ACCESS_TOKEN": "fixture"}),
            patch("autosync.web.admin.Local", return_value=self.site),
            patch(
                "autosync.clients.upstream_api.Upstream.collect",
                side_effect=self.api.collect,
            ),
        ]:
            m.start()
            self.addCleanup(m.stop)

    def write(self):
        self.file.write_text(json.dumps(self.cfg))

    def post(self, op, **kw):
        args = {"revision": revision(load(self.file)), "code": "s1"}
        return change(self.file, self.key, op, {**args, **kw})

    def test_admin_lifecycle(self):
        d = {
            "code": "s2",
            "base_url": "https://api.example.org",
            "internal_name": "上游乙",
            "public_name": "线路2",
            "access_mode": "auto",
            "user_id": "2",
            "enabled": True,
            "default_markup": 1.5,
        }
        self.post("add", **d)
        self.assertEqual(len(overview(self.file, self.key, True)["users"]), 2)
        with self.assertRaises(Notice):
            self.post("add", **d)
        d["enabled"] = False
        self.post("edit", **d)
        self.assertFalse(load(self.file)["upstreams"][1]["enabled"])
        with self.assertRaises(Notice):
            self.post("remove", code="s2", confirm_code="wrong")
        self.post("remove", code="s2", confirm_code="s2")
        self.assertEqual(load(self.file)["upstreams"], self.cfg["upstreams"])
        self.post("menu", value=False)
        with self.assertRaises(Notice):
            self.post("menu", value=True, revision=revision(self.cfg))
        with write_lock(self.path), self.assertRaises(RuntimeError):
            self.post("menu", value=True)

    def test_identity(self):
        self.secret()
        d = dict(self.u, base_url="https://cloud.example.com")
        with self.assertRaises(Notice):
            self.post("edit", **d)
        self.post("edit", confirm_identity=True, **d)
        self.assertFalse(load(self.file)["upstreams"][0]["enabled"])
        self.assertFalse(self.v.get(self.u, "g"))

    def test_remove_managed(self):
        self.secret()
        self.ok()
        self.post("remove", confirm_code="s1")
        self.assertEqual(self.site.rows[1]["status"], 2)
        self.assertFalse(self.v.get(self.u, "g"))
        self.assertEqual(load(self.file)["upstreams"], [])

    def test_rename_real_pipeline(self):
        self.secret()
        self.ok()
        self.site.rows[1]["name"] = "人工渠道"
        self.site.opts["ModelPrice"]["manual"] = 1
        with self.assertRaises(Notice):
            self.post(
                "rename",
                kind="model",
                origin="gpt-image-2",
                value="manual",
                confirmed=True,
            )
        self.assertFalse(load(self.file)["upstreams"][0]["model_aliases"])
        self.post(
            "rename",
            kind="model",
            origin="gpt-image-2",
            value="gpt-image-2",
            confirmed=True,
        )
        self.post("rename", kind="group", origin="g", value="photo", confirmed=True)
        self.assertEqual(self.site.rows[1]["name"], "人工渠道")
        self.assertEqual(self.site.rows[1]["group"], "photo")
        self.assertEqual(self.site.rows[1]["models"], "gpt-image-2")
        self.assertEqual(self.site.rows[1]["model_mapping"], "{}")
        self.assertEqual(
            self.site.opts["ModelPrice"], {"manual": 1, "gpt-image-2": 0.1}
        )
        self.post("rename", kind="group", origin="g", value="", confirmed=True)
        self.assertEqual(self.site.rows[1]["group"], "s1-g")

    def test_billing_controls(self):
        with self.assertRaises(Notice):
            self.post("stop", value=True, confirmed=True)
        self.auto()
        self.write()
        self.ok()
        self.logs()
        with self.assertRaises(Notice):
            self.post("stop", value=True, confirmed=True)
        bill = self.ok(billing=True)["reconcile_id"]
        self.post("stop", value=True, bill=bill, confirmed=True)
        self.cfg = load(self.file)
        self.ok(billing=True)
        dash = dashboard(self.file, self.u, self.key, True)
        self.assertEqual(dash["bills"][0]["items"][0]["anomaly_type"], "loss")
        self.assertNotIn("sk-fake", json.dumps(dash))
        self.assertEqual(channels(self.db, "s1")["g"]["status"], "disabled_by_loss")
        self.post("release", confirmed=True, id=dash["losses"][0]["id"])
        self.ok()
        self.ok(billing=True)
        self.assertFalse(losses(self.db, "s1"))
        self.assertEqual(self.site.rows[1]["status"], 1)

    def test_public_only(self):
        with (
            patch(
                "socket.getaddrinfo", return_value=[(0, 0, 0, "", ("127.0.0.1", 443))]
            ),
            self.assertRaises(RemoteError),
        ):
            public_socket(("domain.example", 443), 1, None)

    def test_throttle(self):
        a = AuthManager("test-password")
        for i in range(10):
            self.assertIsNone(a.verify_and_login("invalid", "local"))
        self.assertIsNone(a.verify_and_login("test-password", "local"))
        self.assertTrue(a.verify_and_login("test-password", "other"))
