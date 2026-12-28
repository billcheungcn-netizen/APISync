import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from autosync.adapters import doc_feed
from autosync.storage.repo import save_key
from autosync.web import admin
from tests.support import Case


class DocFeedUnitTests(unittest.TestCase):
    def test_parse_markdown_table_all_modalities_and_scale(self):
        md = """
| 模型名称 | 分类 | 价格 |
| --- | --- | --- |
| kling-video-v4 | 视频 | 720p: 0.2/秒, 1080p: 0.4/秒 |
| sora-2 | 视频 | 0.3元/秒 |
| suno-v6-mini | 音频 | 0.5元/次 |
| flux-pro | 图像 | $0.04/张 |
| custom-llm | 文本 | 输入 $2 / 输出 $8 /1M |
"""
        res = doc_feed.parse_deterministic(md, price_scale=0.5)
        self.assertEqual(res["engine"], "table")
        self.assertEqual(res["verified_count"], 5)
        self.assertEqual(res["unverified_count"], 0)
        by_m = {x["model"]: x for x in res["items"]}

        self.assertEqual(by_m["kling-video-v4"]["billing"], "per_second_res")
        self.assertEqual(
            by_m["kling-video-v4"]["entry"]["tiers"], {"720p": 0.1, "1080p": 0.2}
        )
        self.assertEqual(by_m["sora-2"]["billing"], "per_second")
        self.assertEqual(by_m["sora-2"]["entry"]["price"], 0.15)
        self.assertEqual(by_m["suno-v6-mini"]["category"], "audio")
        self.assertEqual(by_m["suno-v6-mini"]["entry"]["price"], 0.25)
        self.assertEqual(by_m["flux-pro"]["category"], "image")
        self.assertEqual(by_m["flux-pro"]["entry"]["price"], 0.02)
        self.assertEqual(by_m["custom-llm"]["billing"], "token_ratio")
        # input 2 * 0.5 = 1.0 -> model_ratio = 0.5, completion_ratio = 4.0
        self.assertEqual(by_m["custom-llm"]["entry"]["model_ratio"], 0.5)
        self.assertEqual(by_m["custom-llm"]["entry"]["completion_ratio"], 4.0)

    def test_parse_tsv_csv_html_json_and_lines(self):
        # TSV pasted from spreadsheet
        tsv = "模型\t价格\nsuno-v6-mini\t0.5元/次\nveo-3.1\t720p 0.2/秒 1080p 0.35/秒"
        r_tsv = doc_feed.parse_deterministic(tsv)
        self.assertEqual(len(r_tsv["items"]), 2)

        # HTML table with script tag stripped
        html = """
        <html><body>
        <script>const secret = "bad-model 999/次";</script>
        <table>
          <tr><th>Model</th><th>Price</th></tr>
          <tr><td>lyria-4</td><td>0.2元/次</td></tr>
        </table>
        </body></html>
        """
        plain, tables = doc_feed.extract_html_content(html)
        self.assertNotIn("bad-model", plain)
        r_html = doc_feed.parse_deterministic(plain, html_tables=tables)
        self.assertEqual([x["model"] for x in r_html["items"]], ["lyria-4"])
        self.assertEqual(r_html["items"][0]["entry"]["price"], 0.2)

        # JSON feed
        js = json.dumps(
            {
                "models": {
                    "suno-v6-mini": {
                        "category": "audio",
                        "billing": "per_request",
                        "price": 0.5,
                    }
                }
            }
        )
        r_json = doc_feed.parse_deterministic(js)
        self.assertEqual(r_json["engine"], "json")
        self.assertEqual(r_json["verified_count"], 1)

        # Free structured lines
        lines = "- lyria-3.5: 0.1元/次\n- plain text sentence without model"
        r_lines = doc_feed.parse_deterministic(lines)
        self.assertEqual(r_lines["engine"], "lines")
        self.assertEqual([x["model"] for x in r_lines["items"]], ["lyria-3.5"])

    def test_no_cross_column_false_match_on_specs_tables(self):
        html = """
        <table>
          <tr><th>模型</th><th>分辨率</th><th>比例</th><th>参考图</th></tr>
          <tr><td>gemini-3-pro-image</td><td>1K / 2K / 4K</td><td>10 种：1:1</td><td>最多 14 张</td></tr>
        </table>
        <table>
          <tr><th>模型</th><th>分辨率</th><th>时长</th><th>备注</th><th>价格</th></tr>
          <tr><td>happywan-deal-720p</td><td>固定 720p</td><td>4-45 秒整数</td><td>按模型支持</td><td>¥0.234/秒</td></tr>
          <tr><td>happywan-prime</td><td>480p / 720p / 1080p</td><td>4-45 秒</td><td>按模型支持</td><td>480p ¥0.156/秒; 720p ¥0.195/秒; 1080p ¥0.26/秒</td></tr>
        </table>
        """
        plain, tables = doc_feed.extract_html_content(html)
        res = doc_feed.parse_deterministic(plain, html_tables=tables)
        by_m = {x["model"]: x for x in res["items"]}
        # Pure specs table without price must NOT fabricate "4k 10 /秒"
        self.assertNotIn("gemini-3-pro-image", by_m)
        # Duration range "4-45 秒" must NOT shadow real price "¥0.234/秒"
        self.assertEqual(by_m["happywan-deal-720p"]["billing"], "per_second")
        self.assertEqual(by_m["happywan-deal-720p"]["entry"]["price"], 0.234)
        self.assertEqual(
            by_m["happywan-prime"]["entry"]["tiers"],
            {"480p": 0.156, "720p": 0.195, "1080p": 0.26},
        )

    def test_multi_variant_slash_rows_and_per_request_not_misread_as_per_second(self):
        html = """
        <table>
          <tr><th>模型</th><th>参考定价</th></tr>
          <tr><td>sd2.5-op-480p / 720p / 1080p</td><td>480p ¥3.25/次；720p ¥4.55/次；1080p ¥7.15/次</td></tr>
          <tr><td>seedance-2.5-pro / seedance-2.5-v</td><td>pro ¥5.20/次；v ¥7.15/次</td></tr>
          <tr><td>seedance-2.0-pro / fast-slow</td><td>pro ¥0.234/秒；fast-slow ¥0.156/秒</td></tr>
          <tr><td>seedance-2.5-slow / -480p</td><td>480p ¥0.26/秒；720p ¥0.364/秒</td></tr>
          <tr><td>seedance-2.0-933 / 720p-933</td><td>933 ¥3.64/次；720p-933 ¥3.90/次</td></tr>
        </table>
        """
        plain, tables = doc_feed.extract_html_content(html)
        res = doc_feed.parse_deterministic(plain, html_tables=tables)
        self.assertEqual(res["unverified_count"], 0)
        by_m = {x["model"]: x for x in res["items"]}

        # Per-request resolution variants must stay per_request (NEVER per_second_res!)
        for name, price in (
            ("sd2.5-op-480p", 3.25),
            ("sd2.5-op-720p", 4.55),
            ("sd2.5-op-1080p", 7.15),
            ("seedance-2.5-pro", 5.2),
            ("seedance-2.5-v", 7.15),
            ("seedance-2.0-933", 3.64),
            ("seedance-2.0-720p-933", 3.9),
        ):
            self.assertEqual(by_m[name]["billing"], "per_request", name)
            self.assertEqual(by_m[name]["entry"]["price"], price, name)

        self.assertEqual(by_m["seedance-2.0-pro"]["billing"], "per_second")
        self.assertEqual(by_m["seedance-2.0-pro"]["entry"]["price"], 0.234)
        self.assertEqual(by_m["seedance-2.0-fast-slow"]["billing"], "per_second")
        self.assertEqual(by_m["seedance-2.0-fast-slow"]["entry"]["price"], 0.156)
        self.assertEqual(by_m["seedance-2.5-slow"]["billing"], "per_second")
        self.assertEqual(by_m["seedance-2.5-slow"]["entry"]["price"], 0.364)
        self.assertEqual(by_m["seedance-2.5-slow-480p"]["billing"], "per_second")
        self.assertEqual(by_m["seedance-2.5-slow-480p"]["entry"]["price"], 0.26)

    def test_source_number_verification_and_security_guards(self):
        ok, issues = doc_feed.verify_item_against_source(
            "suno-v6-mini 价格 0.50元/次",
            "suno-v6-mini",
            {"billing": "per_request", "price": 0.5},
        )
        self.assertTrue(ok)
        self.assertEqual(issues, [])

        bad_ok, bad_issues = doc_feed.verify_item_against_source(
            "suno-v6-mini 价格 0.50元/次",
            "suno-v6-mini",
            {"billing": "per_request", "price": 0.99},
        )
        self.assertFalse(bad_ok)
        self.assertTrue(any("0.99" in x for x in bad_issues))

        # SSRF / URL guards
        with self.assertRaises(ValueError):
            doc_feed.fetch_doc_url("http://docs.example.com/pricing")
        with self.assertRaises(ValueError):
            doc_feed.fetch_doc_url("https://127.0.0.1/pricing")
        with self.assertRaises(ValueError):
            doc_feed.fetch_doc_url("https://user:pass@docs.example.com/pricing")

        # Path traversal guard on upstream code
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                doc_feed.save_feed(td, "../evil", {"suno-v6-mini": {"billing": "per_request", "price": 0.5}})


class DocFeedIntegrationTests(Case):
    def test_doc_feed_fallback_and_higher_of_two_anti_inversion(self):
        save_key(self.v, self.u, "media", "sk-mock-key")
        self.cfg["local_site"]["managed_video_plugin"] = True

        # Save approved feed to data/feeds/s1.json
        doc_feed.save_feed(
            self.path,
            "s1",
            {
                # Video model where upstream /api/pricing only has placeholder ratio (no tiered_expr)
                "kling-doc-only": {
                    "category": "video",
                    "billing": "per_second_res",
                    "tiers": {"720p": 0.2, "1080p": 0.35},
                },
                # Video model where both API and doc exist; doc is higher on 1080p -> higher-of-two wins
                "veo-cross-check": {
                    "category": "video",
                    "billing": "per_second_res",
                    "tiers": {"720p": 0.15, "1080p": 0.45},
                },
                # Audio model missing model_price on API -> fallback to doc feed
                "suno-doc-only": {
                    "category": "audio",
                    "billing": "per_request",
                    "price": 0.5,
                },
                # Image model where doc price (0.08) > API price (0.04) -> higher-of-two wins
                "flux-cross-check": {
                    "category": "image",
                    "billing": "per_request",
                    "price": 0.08,
                },
            },
        )

        self.api.data = {
            "group_ratio": {"media": 1.0},
            "data": [
                {
                    "model_name": "kling-doc-only",
                    "quota_type": 0,
                    "model_ratio": 37.5,
                    "completion_ratio": 1,
                    "enable_groups": ["media"],
                },
                {
                    "model_name": "veo-cross-check",
                    "quota_type": 0,
                    "billing_mode": "tiered_expr",
                    "billing_expr": 'u("resolution") == "720p" ? tier("720p", u("seconds") * 0.2) : tier("1080p", u("seconds") * 0.3)',
                    "model_ratio": 37.5,
                    "completion_ratio": 1,
                    "enable_groups": ["media"],
                },
                {
                    "model_name": "suno-doc-only",
                    "quota_type": 0,
                    "model_ratio": 37.5,
                    "completion_ratio": 1,
                    "enable_groups": ["media"],
                },
                {
                    "model_name": "flux-cross-check",
                    "quota_type": 1,
                    "model_price": 0.04,
                    "enable_groups": ["media"],
                },
            ],
        }

        res = self.ok()
        self.assertEqual(res["blocked"], {})
        self.assertEqual(res["frozen"], [])
        self.assertEqual(
            self.site.opts["billing_setting.billing_expr"]["s1-kling-doc-only"],
            'u("resolution") == "720p" ? tier("720p", u("seconds") * 0.2) : tier("1080p", u("seconds") * 0.35)',
        )
        # veo-cross-check: 720p stays API 0.2 (> doc 0.15), 1080p takes doc 0.45 (> API 0.3)
        self.assertEqual(
            self.site.opts["billing_setting.billing_expr"]["s1-veo-cross-check"],
            'u("resolution") == "720p" ? tier("720p", u("seconds") * 0.2) : tier("1080p", u("seconds") * 0.45)',
        )
        self.assertEqual(
            self.site.opts["billing_setting.billing_expr"]["s1-suno-doc-only"],
            'tier("request", fixed(0.5))',
        )
        self.assertEqual(self.site.opts["ModelPrice"]["s1-flux-cross-check"], 0.08)
        self.assertTrue(any("按高价防倒挂" in w for w in res["warnings"]))

    def test_admin_preview_apply_delete_and_cli_import(self):
        cfg_path = self.path / "config.json"
        cfg_path.write_text(json.dumps(self.cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        rev = admin.revision(self.cfg)
        fake_pricing = {
            "group_ratio": {"media": 1.0},
            "models": {
                "suno-v6-mini": {"enable_groups": ["media"]},
                "lyria-4": {"enable_groups": ["media"]},
            },
        }
        # Unreachable upstream without saved keys must block blind doc parsing (Option A)
        with self.assertRaises(admin.Notice):
            admin.preview_doc_feed(
                cfg_path,
                {
                    "code": "s1",
                    "source_type": "text",
                    "text": "模型\t单价\nsuno-v6-mini\t0.5元/次",
                    "price_scale": 1.0,
                },
                keyfile=self.key,
                pricing_fetcher=lambda _u: (_ for _ in ()).throw(OSError("offline")),
            )

        preview = admin.preview_doc_feed(
            cfg_path,
            {
                "code": "s1",
                "source_type": "text",
                "text": "模型\t单价\nsuno-v6-mini\t0.5元/次\nlyria-4\t0.2元/次\nunlisted-model\t0.9元/次",
                "price_scale": 1.0,
            },
            keyfile=self.key,
            pricing_fetcher=lambda _u: fake_pricing,
        )
        self.assertEqual(preview["scope_mode"], "pricing_all_groups")
        self.assertEqual(preview["scope_groups"], ["media"])
        self.assertEqual(preview["verified_count"], 2)
        self.assertEqual(preview["ignored_unlisted_count"], 1)
        self.assertTrue(preview["scope_notice"])
        self.assertEqual(preview["items"][0]["groups"], ["media"])
        # Preview must not write to disk
        self.assertEqual(doc_feed.load_feed_models(self.path, "s1"), {})

        models_to_apply = {it["model"]: it["entry"] for it in preview["items"]}
        applied = admin.apply_doc_feed(
            cfg_path,
            {
                "revision": rev,
                "code": "s1",
                "models": models_to_apply,
                "merge": False,
                "source_mode": "table",
                "price_scale": 1.0,
            },
        )
        self.assertTrue(applied["saved"])
        self.assertEqual(applied["count"], 2)
        self.assertEqual(applied["doc_feed"]["count"], 2)
        self.assertEqual(applied["doc_feed"]["items"][0]["groups"], ["media"])

        # Delete single model
        d1 = admin.delete_doc_feed(
            cfg_path, {"revision": rev, "code": "s1", "model": "lyria-4"}
        )
        self.assertTrue(d1["deleted"])
        self.assertEqual(d1["remaining"], 1)

        # CLI --import-doc preview & apply --merge (offline debug flag)
        doc_file = self.path / "sample_doc.md"
        doc_file.write_text("| 模型 | 价格 |\n|---|---|\n| lyria-3.5 | 0.1元/次 |\n", encoding="utf-8")
        repo_root = Path(__file__).resolve().parents[1]
        proc = subprocess.run(
            [
                sys.executable,
                str(repo_root / "sync.py"),
                "--config",
                str(cfg_path),
                "--upstream",
                "s1",
                "--import-doc",
                "--doc-file",
                str(doc_file),
                "--allow-unscoped",
                "--apply",
                "--merge",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(proc.stdout)
        self.assertTrue(out["applied"])
        self.assertEqual(out["saved_count"], 2)

        # Clear all
        d2 = admin.delete_doc_feed(cfg_path, {"revision": rev, "code": "s1"})
        self.assertEqual(d2["remaining"], 0)
        self.assertFalse(d2["doc_feed"]["exists"])

    def test_web_ui_has_doc_feed_and_strict_csp(self):
        static_dir = Path(__file__).resolve().parents[1] / "autosync" / "web" / "static"
        html = (static_dir / "web_ui.html").read_text(encoding="utf-8")
        js = (static_dir / "app.js").read_text(encoding="utf-8")
        self.assertIn("docFeedTableWrap", html)
        self.assertIn("open-doc-feed", html)
        self.assertIn("open-doc-ai", html)
        self.assertIn("toggle-doc-auto-sync", html)
        self.assertNotIn("onclick=", html)
        self.assertNotIn("style=", html)
        self.assertIn("openDocFeedModal", js)
        self.assertIn("openDocAiModal", js)
        self.assertIn("/api/doc-ai/save", js)
        self.assertIn("/api/doc-ai/models", js)
        self.assertIn("/api/doc-feed/preview", js)
        self.assertIn("/api/doc-feed/apply", js)
        self.assertIn("/api/doc-feed/auto-sync", js)
        self.assertIn("doc-issue-hint", js)
        self.assertIn("doc-group-chips", js)

    def test_doc_ai_vault_aad_binding_and_double_audit_hallucination_guards(self):
        cfg_path = self.path / "config.json"
        cfg_path.write_text(json.dumps(self.cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        rev = admin.revision(self.cfg)

        # 1) Save AI config encrypts key in secrets_vault (never written to config.json)
        saved = admin.save_doc_ai_settings(
            cfg_path,
            self.key,
            {
                "revision": rev,
                "base_url": "https://relay.example.com/v1/chat/completions",
                "model": "gpt-4o-mini",
                "api_key": "sk-ai-demo-secret-key-9999",
            },
        )
        self.assertTrue(saved["saved"])
        self.assertEqual(saved["doc_ai"]["base_url"], "https://relay.example.com")
        self.assertEqual(saved["doc_ai"]["key_source"], "vault")
        self.assertNotIn("sk-ai-demo-secret-key-9999", cfg_path.read_text(encoding="utf-8"))

        # Changing base_url without re-entering API key must fail (AAD bound to host)
        with self.assertRaises(admin.Notice):
            admin.save_doc_ai_settings(
                cfg_path,
                self.key,
                {
                    "revision": rev,
                    "base_url": "https://other-relay.example.com",
                    "model": "gpt-4o-mini",
                    "api_key": "",
                },
            )

        # 1.5) One-click fetch available models reuses saved vault key and normalizes URL
        seen_fetch = []
        listed = admin.list_doc_ai_models(
            cfg_path,
            self.key,
            {"base_url": "https://relay.example.com/v1/models", "api_key": ""},
            fetcher=lambda u, k: (seen_fetch.append((u, k)) or ["deepseek-chat", "gpt-4o-mini"]),
        )
        self.assertEqual(listed["base_url"], "https://relay.example.com")
        self.assertEqual(listed["models"], ["deepseek-chat", "gpt-4o-mini"])
        self.assertEqual(seen_fetch, [("https://relay.example.com", "sk-ai-demo-secret-key-9999")])
        with self.assertRaises(ValueError):
            doc_feed.fetch_ai_models("http://relay.example.com", "sk-test-12345678")

        # 2) Two-round AI extract + internal audit + 3rd-round program hard checks
        doc_text = (
            "suno-v6-mini 按次收费 0.5元/次\n"
            "lyria-4 按次收费 0.2元/次\n"
            "fake-unit-model 按次收费 0.3元/次\n"
        )
        calls = []

        def fake_ai_caller(base_url, api_key, model, sys_prompt, user_msg):
            calls.append((base_url, api_key, model, len(calls) + 1))
            if len(calls) == 1:
                # Round 1: returns valid + hallucinated + unit mismatch
                return {
                    "models": [
                        {"model": "suno-v6-mini", "category": "audio", "billing": "per_request", "price": 0.5, "excerpt": "suno-v6-mini 按次收费 0.5元/次"},
                        {"model": "lyria-4", "category": "audio", "billing": "per_request", "price": 0.99, "excerpt": "lyria-4 按次收费 0.2元/次"},
                        {"model": "fake-unit-model", "category": "audio", "billing": "per_second", "price": 0.3, "excerpt": "fake-unit-model 按次收费 0.3元/次"},
                    ]
                }
            # Round 2 (AI audit): leaves lyria-4 with unverified 0.88 and fake-unit-model with wrong unit
            # to prove Round 3 program hard verify catches BOTH!
            return {
                "models": [
                    {"model": "suno-v6-mini", "category": "audio", "billing": "per_request", "price": 0.5, "excerpt": "suno-v6-mini 按次收费 0.5元/次"},
                    {"model": "lyria-4", "category": "audio", "billing": "per_request", "price": 0.88, "excerpt": "lyria-4 按次收费 0.2元/次"},
                    {"model": "fake-unit-model", "category": "audio", "billing": "per_second", "price": 0.3, "excerpt": "fake-unit-model 按次收费 0.3元/次"},
                ],
                "dropped": [],
                "fixed_count": 1,
            }

        fake_scope_pricing = {
            "group_ratio": {"media": 1.0},
            "models": {
                "suno-v6-mini": {"enable_groups": ["media"]},
                "lyria-4": {"enable_groups": ["media"]},
                "fake-unit-model": {"enable_groups": ["media"]},
            },
        }
        res = admin.preview_doc_feed(
            cfg_path,
            {
                "code": "s1",
                "engine": "ai",
                "source_type": "text",
                "text": doc_text,
                "price_scale": 1.0,
            },
            keyfile=self.key,
            ai_caller=fake_ai_caller,
            pricing_fetcher=lambda _u: fake_scope_pricing,
        )
        self.assertEqual(len(calls), 2)  # Must run 2 rounds: extract + internal audit
        self.assertEqual(calls[0][1], "sk-ai-demo-secret-key-9999")
        self.assertEqual(res["engine"], "ai_audited")
        self.assertEqual(res["verified_count"], 1)
        self.assertEqual(res["unverified_count"], 2)
        by_m = {x["model"]: x for x in res["items"]}
        self.assertTrue(by_m["suno-v6-mini"]["verified"])
        self.assertFalse(by_m["lyria-4"]["verified"])
        self.assertTrue(any("0.88" in i for i in by_m["lyria-4"]["issues"]))
        self.assertFalse(by_m["fake-unit-model"]["verified"])
        self.assertTrue(any("按次" in i for i in by_m["fake-unit-model"]["issues"]))

        # Clear AI config removes stored secret
        cleared = admin.clear_doc_ai_settings(cfg_path, self.key, {"revision": rev})
        self.assertTrue(cleared["cleared"])
        self.assertFalse(cleared["doc_ai"]["key_set"])

    def test_auto_refresh_hash_dedup_drop_guard_and_api_cross_check_conflicts(self):
        # 1) Configure AI key and initial auto_sync feed (4 models)
        doc_feed.save_doc_ai_config(
            self.db,
            self.v,
            base_url="https://relay.example.com",
            model="gpt-4o-mini",
            api_key="sk-ai-auto-sync-key-1234",
        )
        doc_v1 = (
            "suno-v6-mini 0.5元/次\n"
            "lyria-4 0.2元/次\n"
            "lyria-3-pro 0.15元/次\n"
            "lyria-3.5 0.1元/次\n"
        )
        doc_feed.save_feed(
            self.path,
            "s1",
            {
                "suno-v6-mini": {"category": "audio", "billing": "per_request", "price": 0.5},
                "lyria-4": {"category": "audio", "billing": "per_request", "price": 0.2},
                "lyria-3-pro": {"category": "audio", "billing": "per_request", "price": 0.15},
                "lyria-3.5": {"category": "audio", "billing": "per_request", "price": 0.1},
            },
            source_mode="ai_audited",
            source_url="https://docs.example.com/pricing",
            auto_sync=True,
            doc_hash=doc_feed.compute_doc_hash(doc_v1),
        )

        ai_calls = []

        def counting_ai(base_url, api_key, model, sys_prompt, user_msg):
            ai_calls.append(len(ai_calls) + 1)
            return {
                "models": [
                    {"model": "suno-v6-mini", "category": "audio", "billing": "per_request", "price": 0.6, "excerpt": "suno-v6-mini 0.6元/次"},
                    {"model": "lyria-4", "category": "audio", "billing": "per_request", "price": 0.2, "excerpt": "lyria-4 0.2元/次"},
                    {"model": "lyria-3-pro", "category": "audio", "billing": "per_request", "price": 0.15, "excerpt": "lyria-3-pro 0.15元/次"},
                    {"model": "lyria-3.5", "category": "audio", "billing": "per_request", "price": 0.1, "excerpt": "lyria-3.5 0.1元/次"},
                ],
                "dropped": [],
                "fixed_count": 0,
            }

        # Same doc hash -> 0 AI calls!
        r_same = doc_feed.refresh_upstream_doc_feed(
            self.path,
            self.db,
            self.v,
            self.cfg,
            "s1",
            fetcher=lambda _u: (doc_v1, []),
            ai_caller=counting_ai,
        )
        self.assertEqual(r_same["status"], "unchanged")
        self.assertEqual(len(ai_calls), 0)

        # Changed doc -> 2 AI calls (extract + audit) and updates feed atomically!
        doc_v2 = doc_v1.replace("0.5元/次", "0.6元/次")
        r_upd = doc_feed.refresh_upstream_doc_feed(
            self.path,
            self.db,
            self.v,
            self.cfg,
            "s1",
            fetcher=lambda _u: (doc_v2, []),
            ai_caller=counting_ai,
        )
        self.assertEqual(r_upd["status"], "updated")
        self.assertEqual(len(ai_calls), 2)
        self.assertEqual(doc_feed.load_feed_models(self.path, "s1")["suno-v6-mini"]["price"], 0.6)

        # Drop guard: if AI suddenly drops >50% models (only returns 1 of 4), keep old 4 models!
        doc_v3 = doc_v2 + "\nupdated\n"

        def flaky_ai(*_args):
            return {
                "models": [
                    {"model": "suno-v6-mini", "category": "audio", "billing": "per_request", "price": 0.6, "excerpt": "suno-v6-mini 0.6元/次"},
                ]
            }

        r_drop = doc_feed.refresh_upstream_doc_feed(
            self.path,
            self.db,
            self.v,
            self.cfg,
            "s1",
            fetcher=lambda _u: (doc_v3, []),
            ai_caller=flaky_ai,
        )
        self.assertEqual(r_drop["status"], "protected")
        self.assertEqual(len(doc_feed.load_feed_models(self.path, "s1")), 4)

        # 2) Cross-check with live /api/pricing: shape conflict & >=3x diff block ONLY the bad models
        save_key(self.v, self.u, "media", "sk-mock-key")
        self.cfg["local_site"]["managed_video_plugin"] = True
        doc_feed.save_feed(
            self.path,
            "s1",
            {
                # Good: doc 0.25 vs API 0.2 (<3x) -> higher-of-two (0.25) wins
                "suno-ok": {"category": "audio", "billing": "per_request", "price": 0.25},
                # Bad: >=3x divergence (doc 0.9 vs API 0.2) -> blocked as conflict
                "suno-3x-conflict": {"category": "audio", "billing": "per_request", "price": 0.9},
                # Bad: shape conflict (doc per_request vs API per_second) -> blocked as conflict
                "kling-shape-conflict": {"category": "video", "billing": "per_request", "price": 0.5},
            },
            auto_sync=False,
        )
        self.api.data = {
            "group_ratio": {"media": 1.0},
            "data": [
                {
                    "model_name": "suno-ok",
                    "quota_type": 0,
                    "billing_mode": "tiered_expr",
                    "billing_expr": 'tier("request", fixed(0.2))',
                    "model_ratio": 37.5,
                    "completion_ratio": 1,
                    "enable_groups": ["media"],
                },
                {
                    "model_name": "suno-3x-conflict",
                    "quota_type": 0,
                    "billing_mode": "tiered_expr",
                    "billing_expr": 'tier("request", fixed(0.2))',
                    "model_ratio": 37.5,
                    "completion_ratio": 1,
                    "enable_groups": ["media"],
                },
                {
                    "model_name": "kling-shape-conflict",
                    "quota_type": 0,
                    "billing_mode": "tiered_expr",
                    "billing_expr": 'tier("video", u("seconds") * 0.2)',
                    "model_ratio": 37.5,
                    "completion_ratio": 1,
                    "enable_groups": ["media"],
                },
            ],
        }
        res = self.ok()
        # Only the 2 conflicting models are blocked; sibling suno-ok still syncs at 0.25!
        self.assertEqual(res["blocked"].get("suno-3x-conflict"), "conflict")
        self.assertEqual(res["blocked"].get("kling-shape-conflict"), "conflict")
        self.assertNotIn("suno-ok", res["blocked"])
        self.assertEqual(
            self.site.opts["billing_setting.billing_expr"]["s1-suno-ok"],
            'tier("request", fixed(0.25))',
        )

    def test_upstream_group_scoped_models_alignment_and_combined_hash(self):
        cfg_path = self.path / "config.json"
        cfg_path.write_text(json.dumps(self.cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        # Save a configured group key for 'video-grp'
        save_key(self.v, self.u, "video-grp", "sk-video-group-key-0001")
        doc_feed.save_doc_ai_config(
            self.db,
            self.v,
            base_url="https://relay.example.com",
            model="gpt-4o-mini",
            api_key="sk-ai-scoped-test-1234",
        )

        # Document has shorthand 'seedance-2.5-slow / -480p' AND an unlisted model 'ghost-video-99'
        raw_html = """
        <table>
          <tr><th>模型</th><th>分辨率</th><th>参考定价</th></tr>
          <tr><td>seedance-2.5-slow / -480p</td><td>720p / 480p</td><td>480p ¥0.26/秒；720p ¥0.364/秒</td></tr>
          <tr><td>ghost-video-99</td><td>720p</td><td>¥0.99/秒</td></tr>
        </table>
        """

        # Upstream's configured group '/v1/models' actually lists 'seedance-2.5-slow-720p' and 'seedance-2.5-slow-480p'
        seen_prompts = []

        def fake_ai(base_url, api_key, model, sys_prompt, user_msg):
            seen_prompts.append(user_msg)
            return {
                "models": [
                    {
                        "model": "seedance-2.5-slow-720p",
                        "source_label": "seedance-2.5-slow",
                        "category": "video",
                        "billing": "per_second",
                        "price": 0.364,
                        "excerpt": "seedance-2.5-slow / -480p | 480p ¥0.26/秒；720p ¥0.364/秒",
                    },
                    {
                        "model": "seedance-2.5-slow-480p",
                        "source_label": "seedance-2.5-slow",
                        "category": "video",
                        "billing": "per_second",
                        "price": 0.26,
                        "excerpt": "seedance-2.5-slow / -480p | 480p ¥0.26/秒；720p ¥0.364/秒",
                    },
                    # Even if AI ignores instruction and returns unlisted model, program MUST drop it!
                    {
                        "model": "ghost-video-99",
                        "category": "video",
                        "billing": "per_second",
                        "price": 0.99,
                        "excerpt": "ghost-video-99 | ¥0.99/秒",
                    },
                ],
                "dropped": [],
                "fixed_count": 0,
            }

        res = admin.preview_doc_feed(
            cfg_path,
            {
                "code": "s1",
                "engine": "ai",
                "source_type": "text",
                "text": raw_html,
                "price_scale": 1.0,
            },
            keyfile=self.key,
            ai_caller=fake_ai,
            pricing_fetcher=lambda _u: {"group_ratio": {"video-grp": 1.0}, "models": {}},
            models_fetcher=lambda _url, _sk: ["seedance-2.5-slow-720p", "seedance-2.5-slow-480p"],
        )
        self.assertEqual(res["scope_mode"], "configured_groups")
        self.assertEqual(res["scope_groups"], ["video-grp"])
        self.assertEqual(res["ignored_unlisted_count"], 1)
        self.assertEqual(res["verified_count"], 2)
        self.assertEqual(res["unverified_count"], 0)
        by_m = {x["model"]: x for x in res["items"]}
        self.assertEqual(set(by_m.keys()), {"seedance-2.5-slow-720p", "seedance-2.5-slow-480p"})
        self.assertEqual(by_m["seedance-2.5-slow-720p"]["groups"], ["video-grp"])
        self.assertEqual(by_m["seedance-2.5-slow-720p"]["entry"]["price"], 0.364)
        self.assertEqual(by_m["seedance-2.5-slow-480p"]["entry"]["price"], 0.26)
        self.assertIn("seedance-2.5-slow-720p", seen_prompts[0])

        # Combined doc+scope hash changes when upstream adds a model even if doc text is identical
        h1 = doc_feed.compute_doc_hash("same doc", allowed_models=["a", "b"])
        h2 = doc_feed.compute_doc_hash("same doc", allowed_models=["a", "b", "c"])
        self.assertNotEqual(h1, h2)
