from unittest.mock import patch

from autosync.storage.repo import channels
from tests.support import MENU, Case


class Channels(Case):
    def test_manual(self):
        self.assertEqual(self.ok()["waiting_for_key"], ["g"])
        self.assertFalse(self.site.calls)
        self.secret()
        self.ok(dry=True)
        self.assertFalse(self.site.calls)
        self.ok()
        self.assertEqual(self.site.calls, ["GroupRatio", "ModelPrice", "create", MENU])
        c = self.site.rows[1]
        self.assertEqual(c["name"], "线路1-g")
        self.assertEqual(c["key"], "sk-example-only")
        c.update(name="手工", status=2)
        self.ok()
        self.assertEqual((c["name"], c["status"]), ("手工", 2))
        c["tag"] = "other"
        self.site.calls.clear()
        self.assertEqual(self.sync()["status"], "failed")
        self.assertFalse(self.site.calls)

    def test_alias_and_restart(self):
        self.secret()
        self.secret("h")
        self.api.data["group_ratio"]["h"] = 1
        self.api.data["data"][0]["enable_groups"].append("h")
        self.ok()
        self.site.opts[MENU]["s1-g"] = "中文说明"
        self.u["model_aliases"]["gpt-image-2"] = "gpt-image-2"
        self.u["group_aliases"]["g"] = "new"
        original = self.site.patch

        def fail(i, **kw):
            if i == 2:
                raise OSError()
            original(i, **kw)

        with patch.object(self.site, "patch", side_effect=fail):
            self.assertEqual(self.sync()["status"], "failed")
        self.assertEqual(len(self.site.opts["ModelPrice"]), 2)
        self.ok()
        self.assertEqual(self.site.opts["ModelPrice"], {"gpt-image-2": 0.1})
        self.assertEqual(self.site.opts[MENU]["new"], "中文说明")
        self.assertNotIn("s1-g", self.site.opts[MENU])
        self.assertEqual(self.site.rows[1]["model_mapping"], "{}")
        self.assertEqual(channels(self.db, "s1")["g"]["local_channel_id"], 1)

    def test_collision(self):
        self.secret()
        self.site.rows[7] = {
            "id": 7,
            "group": "third",
            "models": "s1-gpt-image-2",
            "status": 2,
        }
        self.assertEqual(self.sync()["status"], "failed")
        self.assertFalse(self.site.calls)

    def test_delete_restore(self):
        for g in ("g", "h"):
            self.secret(g)
        self.api.data["group_ratio"]["h"] = 1
        self.api.data["data"][0]["enable_groups"].append("h")
        self.ok()
        del self.api.data["group_ratio"]["g"]
        self.sync()
        self.assertEqual(self.site.rows[1]["status"], 1)
        self.ok()
        self.assertEqual(self.site.rows[1]["status"], 2)
        self.assertNotIn("s1-g", self.site.opts[MENU])
        self.api.data["group_ratio"]["g"] = 1
        self.ok()
        self.assertEqual(self.site.rows[1]["status"], 1)

    def test_menu_switch(self):
        self.cfg["local_site"]["sync_usable_group"] = False
        self.secret()
        self.ok()
        self.assertFalse(self.site.opts[MENU])
