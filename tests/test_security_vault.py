import io
import json
import urllib.error
from unittest.mock import patch

from autosync.clients.http_base import Client, NoRedirect, RemoteError
from autosync.config import validate
from autosync.security import Vault
from sync import run
from tests.support import Case


class Security(Case):
    def test_bound(self):
        self.secret()
        self.assertEqual(self.v.get(self.u, "g"), "sk-example-only")
        self.assertNotIn("sk-example-only", "".join(self.db.iterdump()))
        a = self.db.execute("SELECT nonce_b64 FROM secrets_vault").fetchone()[0]
        self.secret()
        self.assertNotEqual(
            a, self.db.execute("SELECT nonce_b64 FROM secrets_vault").fetchone()[0]
        )
        self.db.execute("UPDATE secrets_vault SET aad_json='ignored'")
        for u in [
            dict(self.u, user_id="99"),
            dict(self.u, base_url="https://changed.example"),
        ]:
            with self.assertRaises(ValueError):
                self.v.get(u, "g")
        self.db.execute("UPDATE secrets_vault SET secret_key='upstream_sk:s1:h'")
        with self.assertRaises(ValueError):
            self.v.get(self.u, "h")
        self.key.write_bytes(b"x" * 16)
        with self.assertRaises(ValueError):
            Vault(self.db, self.key)

    def test_no_redirect(self):
        self.assertIsNone(
            NoRedirect().redirect_request(None, None, 302, None, None, None)
        )
        c = Client(self.u, "hidden_value")
        with patch("urllib.request.build_opener") as p:
            p.return_value.open.side_effect = urllib.error.HTTPError(
                "url", 302, "hidden_value", {}, io.BytesIO(b"private_body")
            )
            with self.assertRaisesRegex(RemoteError, "^HTTP 302$"):
                c.call("/api/pricing")
            self.assertIsInstance(p.call_args.args[0], NoRedirect)

    def test_cli(self):
        path = self.path / "config.json"
        path.write_text(json.dumps(self.cfg))
        run(path, "secret", "s1", "g", "sk-test-secret", keyfile=self.key)
        self.assertEqual(self.v.get(self.u, "g"), "sk-test-secret")

    def test_schema(self):
        for key, value in [
            ("enabled", "false"),
            ("auto_disable_on_severe_loss", True),
            ("base_url", "http://host.io"),
            ("public_name", "上游线路1"),
        ]:
            with self.assertRaises(ValueError):
                validate(dict(self.cfg, upstreams=[dict(self.u, **{key: value})]))
