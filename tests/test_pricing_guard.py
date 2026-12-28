from unittest.mock import patch

from autosync.engine.circuit_breaker import connected
from autosync.engine.option_writer import Writer
from tests.support import Case


class Pricing(Case):
    def test_recovery(self):
        self.secret()
        put = self.site.put

        def fail(k, v):
            put(k, v)
            raise TimeoutError()

        with patch.object(self.site, "put", side_effect=fail):
            self.assertEqual(self.sync()["status"], "failed")
        self.assertFalse(self.site.rows)
        self.ok()
        self.assertTrue(self.site.rows)

    def test_rollback(self):
        self.secret()
        self.ok()
        self.api.data["data"][0]["model_price"] = 0.12
        self.ok()
        row = self.db.execute(
            "SELECT max(snapshot_id) FROM option_snapshots"
        ).fetchone()
        self.site.opts["ModelPrice"]["unmanaged"] = 0.123
        w = Writer(self.db, self.site, "s1", None)
        w.rollback(row[0])
        self.assertEqual(
            self.site.opts["ModelPrice"], {"unmanaged": 0.123, "s1-gpt-image-2": 0.1}
        )
        with self.assertRaises(ValueError):
            w.rollback(row[0])

    def test_chain(self):
        edges = {(i, m) for i in range(25) for m in [i, i + 1]}
        self.assertEqual(len(connected(edges, {("model", 0)})), 51)

    def test_group_override(self):
        self.secret()
        self.site.opts["GroupGroupRatio"] = {"vip": {"s1-g": 0.1}}
        self.assertEqual(self.sync()["status"], "failed")
        self.assertFalse(self.site.calls)

    def test_joint(self):
        self.secret()
        self.ok()
        self.api.data["group_ratio"]["g"] = 1.5
        self.api.data["data"][0]["model_price"] = 0.15
        self.assertEqual(self.sync()["status"], "protected")
        self.assertEqual(self.site.opts["ModelPrice"]["s1-gpt-image-2"], 0.1)

    def test_equivalent_split(self):
        self.secret()
        self.api.data["group_ratio"]["g"] = 0.15
        self.api.data["data"][0]["model_price"] = 1
        self.ok()
        self.site.calls.clear()
        self.api.data["group_ratio"]["g"] = 1
        self.api.data["data"][0]["model_price"] = 0.15
        self.ok()
        self.assertEqual(self.site.calls, ["GroupRatio", "ModelPrice"])

    def test_cumulative(self):
        self.secret()
        self.ok()
        self.api.data["data"][0]["model_price"] = 0.16
        self.ok()
        self.u["group_aliases"]["g"] = "line"
        self.api.data["data"][0]["model_price"] = 0.22
        self.assertEqual(self.sync()["status"], "protected")
        self.assertEqual(self.site.opts["ModelPrice"]["s1-gpt-image-2"], 0.16)
