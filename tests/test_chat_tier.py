from autosync.engine.pricing_guard import extract_numbers_from_expr
from autosync.storage.repo import save_key
from tests.support import Case


class ChatTiers(Case):
    def test_known(self):
        g = "6.3a"
        save_key(self.v, self.u, g, "sk-mock-key")
        expr = 'len <= 272000 ? tier("standard", p * 8 + c * 40 + cr * 0.4 + cc * 10 + cc12h * 20) : tier("long_context", p * 16 + c * 60 + cr * 0.8 + cc * 20 + cc12h * 40)'
        self.assertEqual(
            extract_numbers_from_expr(expr), [8, 40, 0.4, 10, 20, 16, 60, 0.8, 20, 40]
        )
        self.assertFalse(extract_numbers_from_expr(expr + " + 1"))
        self.api.data = {
            "group_ratio": {g: 0.15},
            "data": [
                {
                    "model_name": "gpt-6.3-astra",
                    "quota_type": 0,
                    "billing_mode": "tiered_expr",
                    "billing_expr": expr,
                    "model_ratio": 37.5,
                    "completion_ratio": 2,
                    "enable_groups": [g],
                }
            ],
        }
        self.ok()
        self.assertEqual(
            self.site.opts["billing_setting.billing_expr"]["s1-gpt-6.3-astra"], expr
        )
        self.assertFalse(self.site.opts["ModelRatio"])
        self.api.data["data"][0]["billing_expr"] = expr.replace("cr * 0.4", "cr * 2")
        self.assertEqual(self.sync()["status"], "protected")

    def test_standard_text_families_claude_deepseek_gemini_grok(self):
        cases = [
            (
                "Claude",
                0.3,
                "claude-opus-4-7",
                'tier("standard", p * 5 + c * 25 + cr * 0.5 + cc * 6.25 + cc1h * 10)',
                [5.0, 25.0, 0.5, 6.25, 10.0],
            ),
            (
                "DeepSeek",
                0.3,
                "deepseek-v4.1-flash",
                'tier("base", p * 2 + c * 8 + cr * 0.04)',
                [2.0, 8.0, 0.04],
            ),
            (
                "Gemini文本",
                0.4,
                "gemini-3.8-flash",
                'tier("base", p * 0.75 + c * 3.75 + cr * 0.075)',
                [0.75, 3.75, 0.075],
            ),
            (
                "Grok文本",
                0.25,
                "grok-4.7",
                '(len < 200000) ? tier("short_context", p * 2 + c * 6 + cr * 0.5) : tier("long_context", p * 4 + c * 12 + cr * 1)',
                [2.0, 6.0, 0.5, 4.0, 12.0, 1.0],
            ),
        ]
        # Reject unknown/non-chat expressions (image tokens, arbitrary conditions, unbalanced parens)
        self.assertEqual(
            extract_numbers_from_expr('tier("standard", p * 5 + img * 8 + c * 30)'), []
        )
        self.assertEqual(
            extract_numbers_from_expr(
                '(len < 200000 ? tier("short_context", p * 2 + c * 6 + cr * 0.5) : tier("long_context", p * 4 + c * 12 + cr * 1)'
            ),
            [],
        )

        group_ratio = {}
        data = []
        for g, ratio, m, expr, expected_nums in cases:
            self.assertEqual(extract_numbers_from_expr(expr), expected_nums)
            save_key(self.v, self.u, g, "sk-mock-key")
            group_ratio[g] = ratio
            data.append(
                {
                    "model_name": m,
                    "quota_type": 0,
                    "billing_mode": "tiered_expr",
                    "billing_expr": expr,
                    "model_ratio": 37.5,
                    "completion_ratio": 4,
                    "enable_groups": [g],
                }
            )
        self.api.data = {"group_ratio": group_ratio, "data": data}
        res = self.ok()
        self.assertEqual(res["blocked"], {})
        for _, _, m, expr, _ in cases:
            self.assertEqual(
                self.site.opts["billing_setting.billing_mode"][f"s1-{m}"], "tiered_expr"
            )
            self.assertEqual(
                self.site.opts["billing_setting.billing_expr"][f"s1-{m}"], expr
            )

    def test_video_task_usage_prefix_guard_and_fixed_request(self):
        from decimal import Decimal
        from unittest.mock import patch

        from autosync.adapters.standard_newapi import parse
        from autosync.engine.pricing_guard import (
            build_video_req_expr,
            expr_uses_task_usage,
        )
        from autosync.models import NormalizedPricing

        req_expr = build_video_req_expr(3.9, Decimal(1))
        self.assertEqual(req_expr, 'tier("request", fixed(3.9))')
        self.assertFalse(expr_uses_task_usage(req_expr))
        self.assertTrue(
            expr_uses_task_usage('tier("video", u("seconds") * 0.234)')
        )

        save_key(self.v, self.u, "视频音乐", "sk-mock-key")
        self.api.data = {
            "group_ratio": {"default": 1.0, "视频音乐": 1.0},
            "data": [
                {
                    "model_name": "kling-video-v4",
                    "quota_type": 0,
                    "billing_mode": "tiered_expr",
                    "billing_expr": 'u("resolution") == "720p" ? tier("720p", u("seconds") * 0.156) : tier("1080p", u("seconds") * 0.221)',
                    "model_ratio": 37.5,
                    "completion_ratio": 4,
                    "enable_groups": ["视频音乐"],
                },
                {
                    "model_name": "seedance-2.5-flash",
                    "quota_type": 0,
                    "billing_mode": "tiered_expr",
                    "billing_expr": 'tier("request", fixed(4.55))',
                    "model_ratio": 37.5,
                    "completion_ratio": 4,
                    "enable_groups": ["视频音乐"],
                },
            ],
        }
        doc = {
            "kling-video-v4": {
                "category": "video",
                "billing": "per_second_res",
                "tiers": {"720p": 0.156, "1080p": 0.221},
            },
            "seedance-2.5-flash": {
                "category": "video",
                "billing": "per_request",
                "price": 4.55,
            },
        }

        with patch.object(
            self.api,
            "collect",
            side_effect=lambda _u: NormalizedPricing(parse(self.api.data), doc=doc),
        ):
            # 1) Prefixed kling-video-v4 is cleanly blocked individually as prefix_usage;
            #    sibling fixed-request video model still syncs without failing the run!
            res = self.ok()
            self.assertEqual(res["blocked"].get("kling-video-v4"), "prefix_usage")
            self.assertNotIn("seedance-2.5-flash", res["blocked"])
            self.assertEqual(
                self.site.opts["billing_setting.billing_expr"]["s1-seedance-2.5-flash"],
                'tier("request", fixed(4.55))',
            )

            # 2) Once unprefixed via model_aliases, kling-video-v4 syncs cleanly under raw name!
            self.u["model_aliases"]["kling-video-v4"] = "kling-video-v4"
            res2 = self.ok()
            self.assertEqual(res2["blocked"], {})
            self.assertIn(
                "kling-video-v4", self.site.opts["billing_setting.billing_expr"]
            )

    def test_preview_skips_unbound(self):
        result = self.ok(dry=True)
        self.assertFalse(result["changes"])
        self.assertEqual(result["candidates"], {"g": 1})
