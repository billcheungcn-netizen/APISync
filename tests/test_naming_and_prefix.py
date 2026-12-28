from autosync.naming import local, mapping
from tests.support import Case


class Naming(Case):
    def test_names(self):
        self.assertEqual(len(local(self.u, "model", "x" * 128)), 128)
        self.assertEqual(len(local(self.u, "group", "x" * 100)), 64)
        self.assertNotEqual(
            local(self.u, "group", "x" * 100 + "!"),
            local(self.u, "group", "x" * 100 + "?"),
        )
        self.assertEqual(mapping({"x": "x", "y": "s1-y"}), {"s1-y": "y"})
        with self.assertRaises(ValueError):
            local(self.u, "model", "upstream-image")

    def test_duplicate(self):
        self.api.data["group_ratio"] = {"a b": 1, "a-b": 1}
        self.api.data["data"][0]["enable_groups"] = ["a b", "a-b"]
        self.assertEqual(self.sync()["status"], "failed")
        self.assertFalse(self.site.calls)
