import json
from unittest.mock import Mock

from autosync.clients.local_newapi import MENU, PRICES, Local
from autosync.engine.circuit_breaker import removal
from autosync.engine.orchestrator import execute
from autosync.storage.repo import save_key
from tests.support import API, Case, deepcopy


class Guards(Case):
    def test_bad_names_do_not_block(self):
        self.api.data["data"].append({"model_name": "invalid name", "quota_type": 0})
        self.assertEqual(self.ok(dry=True)["unsupported_names"], 1)
        self.api.data["group_ratio"]["broken"] = "NaN"
        self.assertEqual(self.sync()["status"], "failed")

    def test_idempotent_and_rotation(self):
        self.secret()
        self.ok()
        self.site.calls.clear()
        self.ok()
        self.assertEqual(self.site.calls, [])
        save_key(self.v, self.u, "g", "sk-new-credential")
        self.ok()
        self.assertEqual(self.site.calls, ["patch"])
        self.assertEqual(self.site.rows[1]["key"], "sk-new-credential")

    def test_option_drift(self):
        self.secret()
        self.ok()
        self.site.calls.clear()
        self.site.opts["GroupRatio"]["s1-g"] = 999
        self.assertEqual(self.sync()["status"], "failed")
        self.assertFalse(self.site.calls)

    def test_model_removal(self):
        self.secret()
        data = self.api.data["data"]
        data.append(dict(data[0], model_name="gpt-image-3"))
        self.ok()
        data.pop()
        self.assertEqual(self.sync()["status"], "protected")
        self.assertIn("s1-gpt-image-3", self.site.rows[1]["models"])
        self.ok()
        self.assertNotIn("s1-gpt-image-3", self.site.opts["ModelPrice"])
        self.assertNotIn("s1-gpt-image-3", self.site.rows[1]["models"])

    def test_24_hours(self):
        row = {
            "last_models_json": json.dumps({"x": "x", "y": "y"}),
            "model_miss_counts_json": '{"x":1}',
            "remove_events_24h_json": '[[100,"z"]]',
        }
        limits = dict(self.cfg["defaults"]["channel_sync"], max_24h_remove_ratio=0.5)
        with self.assertRaises(ValueError):
            removal(row, {"y"}, limits, 101)
        self.assertEqual(removal(row, {"y"}, limits, 90000)[2], [[90000, "x"]])

    def test_failure_isolation(self):
        self.secret()
        other = dict(deepcopy(self.u), code="s2")
        self.cfg["upstreams"].append(other)
        save_key(self.v, other, "g", "sk-secret-test")
        bad = API()
        bad.collect = Mock(side_effect=RuntimeError("sk-secret-test"))
        out = execute(
            self.path,
            self.v,
            self.cfg,
            self.site,
            factory=lambda u, t: bad if u == self.u else self.api,
        )
        self.assertEqual(out["s2"]["status"], "ok")
        self.assertEqual(out["s1"]["status"], "failed")
        self.assertNotIn("sk-secret-test", str(out))
        self.assertNotIn("sk-secret-test", "".join(self.db.iterdump()))

    def test_real_api_shapes(self):
        c = Local(self.cfg["local_site"], "mock")
        c.call = Mock(
            return_value=[
                {"key": k, "value": "" if k.startswith("billing_setting") else "{}"}
                for k in (*PRICES, MENU)
            ]
        )
        self.assertEqual(c.options()[PRICES[-1]], {})
        c.status(21, 2)
        c.call.assert_called_with("/api/channel/21/status", {"status": 2})
        c.call.return_value = {"id": 1, "ids": [1, 2]}
        with self.assertRaises(ValueError):
            c.create({})

    def test_quarantine_no_rollback(self):
        self.auto()
        self.ok()
        self.api.data["data"][0]["model_price"] = 0.14
        self.ok()
        self.logs()
        self.u["auto_disable_on_severe_loss"] = True
        i = self.db.execute("SELECT max(snapshot_id) FROM option_snapshots").fetchone()[
            0
        ]
        self.ok(billing=True)
        from autosync.engine.option_writer import Writer

        with self.assertRaises(ValueError):
            Writer(self.db, self.site, "s1", None).rollback(i)
