from unittest.mock import Mock

from autosync.clients.http_base import Client
from autosync.storage.repo import token
from tests.support import Case


class Keys(Case):
    def test_pages(self):
        c = Client(self.u)
        c.call = Mock(
            side_effect=[{"page": i, "total": 2, "items": [{"id": i}]} for i in (1, 2)]
        )
        self.assertEqual(len(c.pages("/api/token/")), 2)
        self.assertIn("p=2", c.call.call_args.args[0])
        c.call = Mock(
            side_effect=[{"page": i, "total": 2, "items": [{"id": 1}]} for i in (1, 2)]
        )
        with self.assertRaises(RuntimeError):
            c.pages("/api/token/")

    def test_timeout(self):
        self.auto()
        self.ok(dry=True)
        self.assertEqual(self.api.creates, 0)
        create = self.api.create

        def timeout(name, g):
            create(name, g)
            raise TimeoutError()

        self.api.create = timeout
        self.ok()
        self.ok()
        self.assertEqual(self.api.creates, 1)
        self.assertEqual(token(self.db, self.u, "g")["upstream_token_id"], 1)
        self.db.execute("DELETE FROM upstream_tokens")
        self.assertEqual(self.sync()["status"], "failed")
        self.assertEqual(self.api.creates, 1)

    def test_unconfirmed_create(self):
        self.auto()
        self.api.create = Mock(side_effect=TimeoutError())
        for _ in range(2):
            self.assertEqual(self.sync()["status"], "failed")
        self.assertEqual(self.api.create.call_count, 1)
        self.secret()
        self.ok()
