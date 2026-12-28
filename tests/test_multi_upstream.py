from threading import Barrier

from autosync.engine.orchestrator import execute
from autosync.engine.write_lock import write_lock
from autosync.storage.repo import save_key
from tests.support import API, Case, deepcopy


class Multi(Case):
    def test_eight(self):
        apis = {}
        self.cfg["scheduler"]["max_concurrent_upstreams"] = 8
        self.cfg["upstreams"] = []
        gate = Barrier(8, timeout=10)

        class Sim(API):
            def collect(self, u):
                gate.wait()
                return super().collect(u)

        for i in range(8):
            code = "s" + str(i)
            u = dict(deepcopy(self.u), code=code)
            self.cfg["upstreams"].append(u)
            save_key(self.v, u, "g", "sk-example-only")
            apis[code] = Sim()

        def run():
            return execute(
                self.path,
                self.v,
                self.cfg,
                self.site,
                factory=lambda u, t: apis[u["code"]],
            )

        self.assertEqual([v["status"] for v in run().values()], ["ok"] * 8)
        for code, api in apis.items():
            api.data["data"][0]["model_price"] = 0.4 if code in ("s2", "s7") else 0.15
        r = run()
        self.assertEqual(
            [k for k, v in r.items() if v["status"] == "protected"], ["s2", "s7"]
        )
        self.assertEqual(list(self.site.opts["ModelPrice"].values()).count(0.15), 6)

    def test_lock(self):
        with write_lock(self.path):
            with self.assertRaises(RuntimeError):
                self.sync()
            self.ok(dry=True)
