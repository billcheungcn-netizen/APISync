import json
import os
import threading
import urllib.error
import urllib.request as http
from pathlib import Path
from unittest.mock import patch

from autosync.config import load
from autosync.log_buffer import LOG_BUFFER, get_logger
from autosync.storage.repo import channels
from autosync.web.admin import (
    Notice,
    discover,
    get_full_config,
    reset_miss,
    resolve_blocked_model,
    rollback_snapshot,
    save_full_config,
    test_webhook,
)
from autosync.web.auth import AuthManager, BoundedThreadingHTTPServer
from autosync.web.handlers import make_handler
from autosync.web.service import ControlService
from tests.support import Case


class ConsoleRebuildTests(Case):
    def setUp(self):
        super().setUp()
        self.file = self.path / "config.json"
        self.file.write_text(json.dumps(self.cfg), encoding="utf-8")

    def start(self, handler):
        server = BoundedThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return "http://127.0.0.1:" + str(server.server_port)

    def test_force_bypasses_price_breaker_but_not_floor_or_quarantine(self):
        self.secret()
        self.ok()
        # 5x jump trips normal circuit breaker (max_ratio=2.0)
        self.api.data["data"][0]["model_price"] = 0.5
        r_normal = self.sync()
        self.assertEqual(r_normal["status"], "protected")
        self.assertTrue(r_normal["frozen"])

        # force=True ignores price jump breaker and applies 0.5
        r_force = self.sync(force=True)
        self.assertEqual(r_force["status"], "ok")
        self.assertEqual(self.site.opts["ModelPrice"]["s1-gpt-image-2"], 0.5)

        # floor price check is NEVER bypassed even with force=True
        self.api.data["data"][0]["model_price"] = 0.0001
        r_floor = self.sync(force=True)
        self.assertEqual(r_floor["status"], "protected")
        self.assertEqual(r_floor["blocked"].get("gpt-image-2"), "floor")
        self.assertEqual(self.site.opts["ModelPrice"]["s1-gpt-image-2"], 0.5)

        # loss_quarantine is NEVER bypassed even with force=True
        self.api.data["data"][0]["model_price"] = 0.2
        self.db.execute(
            "INSERT INTO loss_quarantine(upstream_code,upstream_group,upstream_model,local_model,reconcile_id,reason,applied_to_remote) VALUES('s1','g','gpt-image-2','s1-gpt-image-2',1,'loss',1)"
        )
        self.db.execute(
            "UPDATE managed_channels SET status='disabled_by_loss' WHERE upstream_code='s1' AND upstream_group='g'"
        )
        self.site.rows[1]["status"] = 2
        self.sync(force=True)
        self.assertEqual(self.site.rows[1]["status"], 2)

    def test_full_config_save_optimistic_lock_and_webhook_masking(self):
        got = get_full_config(self.file)
        rev1 = got["revision"]
        patch_payload = {
            "revision": rev1,
            "local_site": {
                "user_id": "2",
                "sync_usable_group": False,
                "tiered_expr_multiplies_group_ratio": False,
            },
            "scheduler": {"interval_seconds": 900, "max_concurrent_upstreams": 4},
            "defaults": {
                "default_markup": 1.6,
                "min_balance_alert_usd": 25.0,
                "circuit_breaker": {"enabled": True, "max_ratio": 2.5},
                "min_prices": {
                    "image": 0.01,
                    "audio": 0.01,
                    "video": 0.02,
                    "text_ratio": 0.002,
                },
                "group_ratio_sync": {
                    "min_group_ratio": 0.001,
                    "max_empty_group_ratio": 80.0,
                },
                "channel_sync": {
                    "remove_after_misses": 3,
                    "group_disable_after_misses": 4,
                    "max_group_disappear_ratio": 0.4,
                    "max_remove_ratio": 0.5,
                    "max_24h_remove_ratio": 0.6,
                    "min_remaining_models": 1,
                    "min_upstream_group_models": 2,
                },
                "reconciliation": {
                    "enabled": True,
                    "interval_seconds": 1800,
                    "lookback_minutes": 45,
                    "settle_delay_minutes": 6,
                    "min_sample_requests": 5,
                    "min_cost_usd_to_alert": 0.5,
                    "low_margin_ratio_of_target": 0.8,
                    "high_margin_ratio_of_target": 2.0,
                    "ghost_cost_missing_ratio": 0.2,
                },
            },
            "upstreams": [
                {
                    "code": "s1",
                    "default_markup": 1.8,
                    "group_markups": {"g": 2.0},
                    "model_markups": {"gpt-image-2": 2.2},
                    "locked_models": ["locked-a"],
                    "exclude_groups": ["bad-group"],
                    "exclude_models": ["bad-model"],
                    "channel_type_overrides": {"g": 2},
                    "model_modality_overrides": {"gpt-image-2": "image"},
                }
            ],
            "webhook": {
                "type": "telegram",
                "url": "https://api.telegram.org/bot123456:ABCDEF/sendMessage",
                "clear_url": False,
                "chat_id": "-10012345",
            },
        }
        updated = save_full_config(self.file, patch_payload)
        self.assertTrue((self.path / "config.json.bak").exists())
        self.assertEqual(updated["config"]["webhook"]["url"], "")
        self.assertTrue(updated["webhook_info"]["set"])
        self.assertNotEqual(updated["revision"], rev1)

        # Stale revision must be rejected with Notice
        with self.assertRaises(Notice):
            save_full_config(self.file, patch_payload)

        # Empty webhook url keeps saved url
        saved_disk = load(self.file)
        self.assertIn("api.telegram.org", saved_disk["webhook"]["url"])
        self.assertEqual(saved_disk["upstreams"][0]["group_markups"], {"g": 2.0})
        self.assertEqual(saved_disk["upstreams"][0]["exclude_models"], ["bad-model"])
        self.assertEqual(saved_disk["upstreams"][0]["channel_type_overrides"], {"g": 2})

        updated2 = save_full_config(
            self.file,
            {
                "revision": updated["revision"],
                "webhook": {"type": "telegram", "url": "", "clear_url": False, "chat_id": "-10012345"},
            },
        )
        self.assertTrue(updated2["webhook_info"]["set"])

        # clear_url=True clears saved url
        updated3 = save_full_config(
            self.file,
            {
                "revision": updated2["revision"],
                "webhook": {"type": "telegram", "url": "", "clear_url": True, "chat_id": ""},
            },
        )
        self.assertFalse(updated3["webhook_info"]["set"])

        # Non-whitelist webhook host rejected
        with self.assertRaises(Notice):
            save_full_config(
                self.file,
                {
                    "revision": updated3["revision"],
                    "webhook": {
                        "type": "telegram",
                        "url": "https://evil.example.com/hook",
                        "clear_url": False,
                        "chat_id": "123",
                    },
                },
            )

    def test_persistent_scheduler_pause_and_reset_miss_and_rollback(self):
        svc1 = ControlService(self.file, keyfile=str(self.key), default_scheduled=False)
        self.assertTrue(svc1.scheduler_paused)
        svc1.set_scheduler_paused(False)
        self.assertFalse(svc1.scheduler_paused)

        # New instance restores persisted state
        svc2 = ControlService(self.file, keyfile=str(self.key), default_scheduled=False)
        self.assertFalse(svc2.scheduler_paused)
        svc2.set_scheduler_paused(True)
        svc3 = ControlService(self.file, keyfile=str(self.key), default_scheduled=True)
        self.assertTrue(svc3.scheduler_paused)

        # Sync, simulate miss counts, reset single & all
        self.secret()
        self.ok()
        self.db.execute(
            "UPDATE managed_channels SET missing_group_streak=1, model_miss_counts_json=? WHERE upstream_code='s1' AND upstream_group='g'",
            (json.dumps({"gpt-image-2": 1, "m2": 1}),),
        )
        reset_miss(self.file, code="s1", group="g", model="gpt-image-2", clear_all=False)
        row = channels(self.db, "s1")["g"]
        self.assertEqual(json.loads(row["model_miss_counts_json"]), {"m2": 1})
        self.assertEqual(row["missing_group_streak"], 1)

        reset_miss(self.file, code="s1", clear_all=True)
        row2 = channels(self.db, "s1")["g"]
        self.assertEqual(json.loads(row2["model_miss_counts_json"]), {})
        self.assertEqual(row2["missing_group_streak"], 0)

        # Price update creates rollbackable snapshot -> rollback restores previous value
        self.api.data["data"][0]["model_price"] = 0.15
        self.ok()
        self.assertEqual(self.site.opts["ModelPrice"]["s1-gpt-image-2"], 0.15)
        snap = self.db.execute(
            "SELECT snapshot_id FROM option_snapshots WHERE upstream_code='s1' AND write_state='done' ORDER BY snapshot_id DESC LIMIT 1"
        ).fetchone()
        with (
            patch.dict(os.environ, {"LOCAL_ACCESS_TOKEN": "fixture"}),
            patch("autosync.web.admin.Local", return_value=self.site),
        ):
            rev = get_full_config(self.file)["revision"]
            res = rollback_snapshot(
                self.file,
                self.key,
                {
                    "code": "s1",
                    "revision": rev,
                    "snapshot_id": snap["snapshot_id"],
                    "confirmed": True,
                },
            )
            self.assertEqual(res["rolled_back"], snap["snapshot_id"])
            self.assertEqual(self.site.opts["ModelPrice"]["s1-gpt-image-2"], 0.1)

    def test_discover_and_webhook_test_and_log_redaction(self):
        self.secret()
        self.ok()
        self.site.rows[2] = {
            "id": 2,
            "name": "手工旧渠道",
            "group": "manual-grp",
            "status": 1,
            "tag": "",
            "models": "gpt-4o",
        }
        with (
            patch.dict(os.environ, {"LOCAL_ACCESS_TOKEN": "fixture"}),
            patch("autosync.web.admin.Local", return_value=self.site),
            patch("autosync.web.admin.Client.call", return_value=self.api.data),
        ):
            res = discover(self.file, self.key, code="s1")
            self.assertTrue(res["has_admin_token"])
            self.assertEqual(len(res["local_channels"]), 2)
            self.assertEqual(res["upstream_groups"][0]["upstream_group"], "g")
            self.assertAlmostEqual(res["upstream_groups"][0]["target_ratio"], 1.5)

        # Log redaction never leaks sk- keys
        LOG_BUFFER.clear()
        get_logger("autosync.test").info("test key sk-supersecret123456 should mask")
        logs = LOG_BUFFER.get_logs(10)
        self.assertTrue(logs)
        self.assertNotIn("sk-supersecret123456", logs[-1]["line"])
        self.assertIn("sk-****", logs[-1]["line"])

        # Webhook test sends payload
        rev = get_full_config(self.file)["revision"]
        save_full_config(
            self.file,
            {
                "revision": rev,
                "webhook": {
                    "type": "feishu",
                    "url": "https://open.feishu.cn/open-apis/bot/v2/hook/test-id",
                    "clear_url": False,
                    "chat_id": "",
                },
            },
        )
        with patch("autosync.web.admin.send_webhook_text") as mock_send:
            out = test_webhook(self.file)
            self.assertTrue(out["sent"])
            mock_send.assert_called_once()

    @patch.dict("os.environ", {"COOKIE_SECURE": "0", "LOCAL_ACCESS_TOKEN": "fixture"})
    def test_http_e2e_auth_refresh_dashboard_config_and_csp(self):
        svc = ControlService(self.file, keyfile=str(self.key), default_scheduled=False)
        base = self.start(
            make_handler(
                self.file,
                AuthManager("example-strong-pwd"),
                keyfile=self.key,
                scheduled=False,
                service=svc,
            )
        )
        headers = {}

        def req(path, method="GET", body=None):
            h = dict(headers)
            data = None
            if body is not None:
                h["Content-Type"] = "application/json"
                data = json.dumps(body).encode("utf-8")
            r = http.Request(base + path, data, h, method=method)
            with http.urlopen(r, timeout=5) as resp:
                sc = resp.headers.get("Set-Cookie")
                if sc:
                    headers["Cookie"] = sc.split(";")[0]
                return resp.status, dict(resp.headers), resp.read()

        # Verify strict CSP and zero inline scripts/styles on static assets
        _, hdrs, html_bytes = req("/")
        csp = hdrs["Content-Security-Policy"]
        self.assertIn("script-src 'self'", csp)
        self.assertIn("style-src 'self'", csp)
        self.assertNotIn("unsafe-inline", csp)
        html_text = html_bytes.decode("utf-8")
        self.assertNotRegex(html_text, r"\bon[a-z]+\s*=")
        self.assertNotIn("style=", html_text)
        self.assertNotIn("<style", html_text)

        # Unauthenticated auth status
        _, _, raw = req("/api/auth/status")
        self.assertEqual(json.loads(raw), {"authenticated": False})

        # Login & check auth persistence on reload
        _, _, raw = req("/api/login", "POST", {"password": "example-strong-pwd"})
        login_res = json.loads(raw)
        self.assertTrue(login_res["csrf"])
        _, _, raw = req("/api/auth/status")
        status_res = json.loads(raw)
        self.assertTrue(status_res["authenticated"])
        self.assertEqual(status_res["csrf"], login_res["csrf"])

        # Missing CSRF rejected on PUT /api/config
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            req("/api/config", "PUT", {"revision": "x"})
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

        # With CSRF: GET dashboard, GET/PUT config, toggle scheduler, clear logs
        headers["X-CSRF"] = status_res["csrf"]
        _, _, dash_raw = req("/api/dashboard?code=s1")
        dash = json.loads(dash_raw)
        self.assertEqual(dash["selected_code"], "s1")
        self.assertTrue(dash["service"]["scheduler_paused"])

        _, _, tog_raw = req("/api/scheduler/toggle", "POST", {"paused": False})
        self.assertFalse(json.loads(tog_raw)["scheduler_paused"])

        _, _, cfg_raw = req("/api/config")
        cfg_data = json.loads(cfg_raw)
        _, _, put_raw = req(
            "/api/config",
            "PUT",
            {"revision": cfg_data["revision"], "scheduler": {"interval_seconds": 1200}},
        )
        self.assertEqual(json.loads(put_raw)["config"]["scheduler"]["interval_seconds"], 1200)

        _, _, clr_raw = req("/api/logs/clear", "POST", {})
        self.assertTrue(json.loads(clr_raw)["cleared"])

        # Static JS/CSS served properly
        _, _, css_raw = req("/style.css")
        self.assertIn(b".save-bar", css_raw)
        _, _, js_raw = req("/app.js")
        self.assertIn(b"triggerSync", js_raw)

    def test_resolve_blocked_model_guided_wizard(self):
        self.secret()
        # Add an unresolvable video model + a floor-blocked image model
        self.api.data["data"].extend(
            [
                {
                    "model_name": "seedance-2.6",
                    "enable_groups": ["g"],
                    "quota_type": 0,
                    "model_ratio": 1.0,
                    "completion_ratio": 1.0,
                },
                {
                    "model_name": "cheap-image-test",
                    "enable_groups": ["g"],
                    "quota_type": 1,
                    "model_price": 0.0005,
                },
            ]
        )
        r0 = self.ok()
        self.assertEqual(r0["blocked"].get("seedance-2.6"), "unresolvable")
        self.assertEqual(r0["blocked"].get("cheap-image-test"), "floor")
        self.assertIn("seedance-2.6", r0["blocked_details"])
        self.assertIn("cheap-image-test", r0["blocked_details"])
        self.assertTrue(r0["blocked_details"]["seedance-2.6"]["reason"])

        with (
            patch.dict(os.environ, {"LOCAL_ACCESS_TOKEN": "fixture"}),
            patch("autosync.web.admin.Local", return_value=self.site),
            patch(
                "autosync.clients.upstream_api.Upstream.collect",
                side_effect=self.api.collect,
            ),
        ):
            # 1) Manual price STILL below floor must be rejected by preflight without saving config!
            rev = get_full_config(self.file)["revision"]
            with self.assertRaises(Notice):
                resolve_blocked_model(
                    self.file,
                    self.key,
                    {
                        "code": "s1",
                        "revision": rev,
                        "model": "seedance-2.6",
                        "strategy": "manual_price",
                        "override": {"kind": "model_price", "price": 0.0001},
                        "apply_now": True,
                    },
                )
            self.assertEqual(load(self.file)["upstreams"][0]["manual_price_overrides"], {})

            # 2) Valid verified price passes preflight, saves override, and relists immediately!
            res = resolve_blocked_model(
                self.file,
                self.key,
                {
                    "code": "s1",
                    "revision": rev,
                    "model": "seedance-2.6",
                    "strategy": "manual_price",
                    "override": {"kind": "model_price", "price": 0.08},
                    "apply_now": True,
                },
            )
            self.assertTrue(res["saved"])
            self.assertTrue(res["applied"])
            self.assertNotIn("seedance-2.6", res["report"]["blocked"])
            self.assertIn("s1-seedance-2.6", self.site.rows[1]["models"])
            self.assertEqual(self.site.opts["ModelPrice"]["s1-seedance-2.6"], 0.08)

            # 3) Floor-blocked image model resolved by raising model_markups
            res2 = resolve_blocked_model(
                self.file,
                self.key,
                {
                    "code": "s1",
                    "revision": res["revision"],
                    "model": "cheap-image-test",
                    "strategy": "markup",
                    "markup": 15.0,
                    "apply_now": True,
                },
            )
            self.assertTrue(res2["saved"])
            self.assertNotIn("cheap-image-test", res2["report"]["blocked"])
            self.assertIn("s1-cheap-image-test", self.site.rows[1]["models"])

    def test_match_group_unique_subset_tolerance(self):
        from autosync.web.handlers import _MATCH_STATE, match_group

        u = {
            "code": "s1",
            "base_url": "https://upstream.example.com",
            "pricing_path": "/api/pricing",
            "timeout_seconds": 10,
        }
        vm_models = [f"vm-{i}" for i in range(18)] + ["gemini-omni-1.2-flash"]
        extra_default = [f"def-{i}" for i in range(14)]
        pricing_raw = {
            "group_ratio": {
                "视频音乐": 1.0,
                "default": 1.0,
                "Claude": 0.3,
                "满血Claude": 1.8,
                "OverlapA": 0.5,
                "OverlapB": 0.5,
            },
            "data": (
                [{"model_name": m, "enable_groups": ["视频音乐", "default"]} for m in vm_models]
                + [{"model_name": m, "enable_groups": ["default"]} for m in extra_default]
                + [{"model_name": f"c-{i}", "enable_groups": ["Claude", "满血Claude"]} for i in range(5)]
                + [{"model_name": f"cf-{i}", "enable_groups": ["满血Claude"]} for i in range(2)]
                + [{"model_name": f"ov-{i}", "enable_groups": ["OverlapA", "OverlapB"]} for i in range(4)]
                + [{"model_name": "ov-only-a", "enable_groups": ["OverlapA"]}]
                + [{"model_name": "ov-only-b", "enable_groups": ["OverlapB"]}]
            ),
        }

        def run_check(group, visible_ids):
            class FakeClient:
                def __init__(self, _u):
                    self.headers = {}

                def call(self, path, raw=False):
                    if path == "/api/pricing":
                        return pricing_raw
                    return [{"id": mid} for mid in visible_ids]

            with patch("autosync.web.handlers.Client", FakeClient):
                return match_group(u, group, "sk-test-valid-key-123456")

        # 1) 视频音乐 missing 1 inactive model (18/19) -> passes uniquely for 视频音乐
        vm_visible = [f"vm-{i}" for i in range(18)]
        self.assertTrue(run_check("视频音乐", vm_visible))
        # Same key MUST be rejected if pasted into default (superset)
        self.assertFalse(run_check("default", vm_visible))
        self.assertIn("不完全一致", _MATCH_STATE.reason)

        # 2) default key (32 models) MUST be rejected if pasted into 视频音乐 (has extra models)
        self.assertFalse(run_check("视频音乐", vm_visible + extra_default))
        self.assertIn("多出", _MATCH_STATE.reason)

        # 3) Claude key missing 1 model (4/5) passes for Claude, rejected for 满血Claude
        self.assertTrue(run_check("Claude", [f"c-{i}" for i in range(4)]))
        self.assertFalse(run_check("满血Claude", [f"c-{i}" for i in range(4)]))

        # 4) 满血Claude key MUST be rejected for Claude (extra models)
        self.assertFalse(
            run_check("Claude", [f"c-{i}" for i in range(5)] + ["cf-0", "cf-1"])
        )

        # 5) Ambiguous non-nested overlap (OverlapA vs OverlapB) MUST be rejected for both
        self.assertFalse(run_check("OverlapA", [f"ov-{i}" for i in range(4)]))
        self.assertFalse(run_check("OverlapB", [f"ov-{i}" for i in range(4)]))

    def test_onboarding_guide_markup_logic_and_strict_csp(self):
        static_dir = Path(__file__).resolve().parents[1] / "autosync" / "web" / "static"
        html = (static_dir / "web_ui.html").read_text(encoding="utf-8")
        js = (static_dir / "app.js").read_text(encoding="utf-8")
        css = (static_dir / "style.css").read_text(encoding="utf-8")

        # Strict CSP: zero inline JS handlers or inline style attributes
        self.assertNotIn("onclick=", html)
        self.assertNotIn("style=", html)
        self.assertNotIn("style=\"", js)
        self.assertNotIn("onclick=", js)

        # Onboarding topbar button & overview card hooks
        self.assertIn('id="btnToggleGuide"', html)
        self.assertIn('data-action="toggle-guide"', html)
        self.assertIn('id="onboardingCard"', html)
        self.assertIn(".ob-card", css)
        self.assertIn(".ob-progress", css)

        # All 7 real-time onboarding steps & actions present in app.js
        for token in (
            "buildOnboardingSteps",
            "renderOnboardingGuide",
            'id: "local"',
            'id: "upstream"',
            'id: "creds"',
            'id: "markup"',
            'id: "doc"',
            'id: "dry"',
            'id: "go_live"',
            "ob-check-local",
            "ob-goto-pricing",
            "ob-confirm-markup",
            "ob-skip-doc",
            "ob-run-dry",
            "ob-run-real",
            "ob-dismiss",
        ):
            self.assertIn(token, js)
