from unittest.mock import patch

from autosync.storage.repo import losses
from tests.support import MENU, Case


class Billing(Case):
    def test_no_logs(self):
        self.secret()
        self.ok()
        self.assertEqual(self.sync(billing=True)["status"], "unavailable")
        self.assertFalse(losses(self.db, "s1"))

    def test_loss_then_retry(self):
        self.auto()
        self.ok()
        self.logs()
        result = self.ok(billing=True)
        self.assertEqual(result["profit"], "-0.15")
        self.assertFalse(losses(self.db, "s1"))
        self.u["auto_disable_on_severe_loss"] = True

        def fail(i, s):
            self.assertTrue(losses(self.db, "s1"))
            raise TimeoutError()

        with patch.object(self.site, "status", side_effect=fail):
            self.assertEqual(self.sync(billing=True)["status"], "failed")
        self.assertEqual(
            next(iter(losses(self.db, "s1").values()))["applied_to_remote"], 0
        )
        self.sync()
        self.assertEqual(self.site.rows[1]["status"], 2)
        self.assertFalse(self.site.opts[MENU])
        self.site.rows[1]["status"] = 1
        self.sync()
        self.assertEqual(self.site.rows[1]["status"], 2)
        self.assertEqual(
            next(iter(losses(self.db, "s1").values()))["applied_to_remote"], 1
        )

    def test_missing_and_alias(self):
        self.auto()
        self.ok()
        self.logs()
        self.u["auto_disable_on_severe_loss"] = True
        x = self.site.ledger.pop()
        self.assertEqual(self.ok(billing=True)["anomalies"], 1)
        self.site.ledger.append(x)
        self.u["model_aliases"]["gpt-image-2"] = "new"
        self.ok()
        self.assertEqual(self.ok(billing=True)["anomalies"], 1)
        self.assertFalse(losses(self.db, "s1"))

    def test_shared(self):
        self.auto()
        self.secret()
        self.ok()
        self.u["auto_disable_on_severe_loss"] = True
        r = self.sync(billing=True)
        self.assertEqual(r["skipped"], ["g"])
        self.assertIsNone(r["profit"])
