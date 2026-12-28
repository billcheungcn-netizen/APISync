import json
import threading
import urllib.error
import urllib.request as http
from http.server import BaseHTTPRequestHandler
from unittest.mock import patch

from autosync.clients.http_base import NoRedirect
from autosync.web.auth import AuthManager, BoundedThreadingHTTPServer
from autosync.web.handlers import make_handler
from tests.support import Case


class Web(Case):
    def start(self, handler):
        server = BoundedThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return "http://127.0.0.1:" + str(server.server_port)

    def test_real_redirect(self):
        calls = []

        class Redirect(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                calls.append(self.path)
                self.send_response(302 if self.path == "/" else 200)
                self.send_header("Location", "/unexpected")
                self.end_headers()

        url = self.start(Redirect)
        with self.assertRaises(urllib.error.HTTPError) as e:
            http.build_opener(NoRedirect()).open(url)
        e.exception.close()
        self.assertEqual(calls, ["/"])

    @patch.dict("os.environ", {"COOKIE_SECURE": "0"})
    def test_entry(self):
        file = self.path / "config.json"
        file.write_text(json.dumps(self.cfg))
        base = self.start(make_handler(file, AuthManager("example-password"), self.key))
        headers = {"Content-Type": "application/json"}

        def post(path, **data):
            with http.urlopen(
                http.Request(base + path, json.dumps(data).encode(), headers), timeout=4
            ) as r:
                if r.headers["Set-Cookie"]:
                    headers["Cookie"] = r.headers["Set-Cookie"].split(";")[0]
                return json.load(r)

        with http.urlopen(base) as r:
            self.assertIn("script-src 'self'", r.headers["Content-Security-Policy"])
        login = post("/login", password="example-password")
        data = {
            "code": "s1",
            "host": self.u["base_url"],
            "group": "g",
            "secret": "sk-mock-key",
        }
        with self.assertRaises(urllib.error.HTTPError) as e:
            post("/secret", **data)
        e.exception.close()
        headers["X-CSRF"] = login["csrf"]
        with patch("autosync.web.handlers.match_group", return_value=False):
            with self.assertRaises(urllib.error.HTTPError) as e:
                post("/secret", **data)
            self.assertEqual(e.exception.code, 422)
            e.exception.close()
        with patch("autosync.web.handlers.match_group", return_value=True):
            self.assertEqual(post("/secret", **data), {"saved": True})
        status = post("/status", code="s1")
        self.assertTrue(status["rows"][0]["saved"])
        self.assertNotIn(data["secret"], str(status))
        self.assertEqual(self.v.get(self.u, "g"), "sk-mock-key")
        post("/logout")
        with self.assertRaises(urllib.error.HTTPError) as e:
            post("/secret", **data)
        e.exception.close()
