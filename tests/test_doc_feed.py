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
        self.assertEqual(by_m["seedance-2.5-slow"]["billing"], "per_second_res")
        self.assertEqual(by_m["seedance-2.5-slow"]["entry"]["tiers"], {"480p": 0.26, "720p": 0.364})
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
        preview = admin.preview_doc_feed(
            cfg_path,
            {
                "code": "s1",
                "source_type": "text",
                "text": "模型\t单价\nsuno-v6-mini\t0.5元/次\nlyria-4\t0.2元/次",
                "price_scale": 1.0,
            },
        )
        self.assertEqual(preview["verified_count"], 2)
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

        # Delete single model
        d1 = admin.delete_doc_feed(
            cfg_path, {"revision": rev, "code": "s1", "model": "lyria-4"}
        )
        self.assertTrue(d1["deleted"])
        self.assertEqual(d1["remaining"], 1)

        # CLI --import-doc preview & apply --merge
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
        self.assertNotIn("onclick=", html)
        self.assertNotIn("style=", html)
        self.assertIn("openDocFeedModal", js)
        self.assertIn("/api/doc-feed/preview", js)
        self.assertIn("/api/doc-feed/apply", js)
