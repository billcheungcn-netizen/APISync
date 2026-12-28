from pathlib import Path

from autosync.adapters.standard_newapi import parse
from autosync.storage.repo import channels
from tests.support import Case


class ChannelTypeDetectionTests(Case):
    def test_parse_supported_endpoint_types_validation_and_cleaning(self):
        raw = {
            "success": True,
            "group_ratio": {"g": 1.0},
            "data": [
                {
                    "model_name": "m-valid",
                    "enable_groups": ["g"],
                    "quota_type": 1,
                    "model_price": 0.1,
                    "supported_endpoint_types": [" Gemini ", "openai", "GEMINI", "  "],
                },
                {
                    "model_name": "m-missing",
                    "enable_groups": ["g"],
                    "quota_type": 1,
                    "model_price": 0.1,
                },
                {
                    "model_name": "m-null",
                    "enable_groups": ["g"],
                    "quota_type": 1,
                    "model_price": 0.1,
                    "supported_endpoint_types": None,
                },
                {
                    "model_name": "m-wrong-type",
                    "enable_groups": ["g"],
                    "quota_type": 1,
                    "model_price": 0.1,
                    "supported_endpoint_types": "gemini",
                },
                {
                    "model_name": "m-bad-elem",
                    "enable_groups": ["g"],
                    "quota_type": 1,
                    "model_price": 0.1,
                    "supported_endpoint_types": ["gemini", 123],
                },
                {
                    "model_name": "m-empty",
                    "enable_groups": ["g"],
                    "quota_type": 1,
                    "model_price": 0.1,
                    "supported_endpoint_types": [],
                },
            ],
        }
        parsed = parse(raw)
        self.assertEqual(parsed["malformed_models"], [])
        self.assertEqual(parsed["unnamed_malformed_count"], 0)
        self.assertEqual(
            set(parsed["models"].keys()),
            {"m-valid", "m-missing", "m-null", "m-wrong-type", "m-bad-elem", "m-empty"},
        )
        self.assertEqual(
            parsed["models"]["m-valid"]["supported_endpoint_types"],
            ["gemini", "openai"],
        )
        for k in ("m-missing", "m-null", "m-wrong-type", "m-bad-elem", "m-empty"):
            self.assertIn("supported_endpoint_types", parsed["models"][k])
            self.assertIsNone(parsed["models"][k]["supported_endpoint_types"])

    def test_all_gemini_image_group_creates_type_24_without_hardcoding_group_name(self):
        self.u["model_modality_overrides"] = {"custom-art-v1": "image"}
        self.api.data = {
            "group_ratio": {"custom-art-group": 1.0},
            "data": [
                {
                    "model_name": "gemini-3.1-flash-image",
                    "enable_groups": ["custom-art-group"],
                    "quota_type": 1,
                    "model_price": 0.08,
                    "supported_endpoint_types": ["gemini", "openai"],
                },
                {
                    "model_name": "custom-art-v1",
                    "enable_groups": ["custom-art-group"],
                    "quota_type": 1,
                    "model_price": 0.09,
                    "supported_endpoint_types": ["gemini"],
                },
            ],
        }
        self.secret("custom-art-group")

        dry_report = self.ok(dry=True)
        self.assertEqual(self.site.calls, [])
        self.assertTrue(
            any(
                "24 Gemini" in line and "自动识别" in line
                for line in dry_report["channel_changes"]
            ),
            dry_report["channel_changes"],
        )

        real_report = self.ok()
        self.assertEqual(self.site.rows[1]["type"], 24)
        self.assertTrue(
            any(
                "24 Gemini" in line and "自动识别" in line
                for line in real_report["channel_changes"]
            ),
            real_report["channel_changes"],
        )

    def test_existing_type_1_channel_patches_in_place_to_24_and_is_idempotent(self):
        self.api.data = {
            "group_ratio": {"香蕉生图": 1.0},
            "data": [
                {
                    "model_name": "gemini-3.1-flash-image",
                    "enable_groups": ["香蕉生图"],
                    "quota_type": 1,
                    "model_price": 0.08,
                },
                {
                    "model_name": "nano-banana-pro",
                    "enable_groups": ["香蕉生图"],
                    "quota_type": 1,
                    "model_price": 0.12,
                },
            ],
        }
        self.secret("香蕉生图")
        self.ok()
        self.assertEqual(self.site.rows[1]["type"], 1)

        # Preserve manual name to verify in-place PATCH doesn't touch other fields
        before = dict(self.site.rows[1])
        # Upstream now reports gemini support; nothing else changes
        for item in self.api.data["data"]:
            item["supported_endpoint_types"] = ["gemini", "openai"]

        self.site.calls.clear()
        dry_report = self.ok(dry=True)
        self.assertEqual(self.site.calls, [])
        self.assertTrue(
            any(
                "更新渠道 线路1-香蕉生图" in line
                and "1 OpenAI → 24 Gemini" in line
                and "自动识别" in line
                for line in dry_report["channel_changes"]
            ),
            dry_report["channel_changes"],
        )

        # Real sync updates type 1 -> 24 in-place
        real_report = self.ok()
        self.assertEqual(self.site.calls, ["patch"])
        self.assertTrue(
            any(
                "更新渠道 线路1-香蕉生图" in line
                and "1 OpenAI → 24 Gemini" in line
                and "自动识别" in line
                for line in real_report["channel_changes"]
            ),
            real_report["channel_changes"],
        )
        after = self.site.rows[1]
        self.assertEqual(after["type"], 24)
        self.assertEqual(len(self.site.rows), 1)
        for field_name in (
            "id",
            "name",
            "tag",
            "key",
            "group",
            "models",
            "model_mapping",
            "base_url",
            "status",
        ):
            self.assertEqual(after[field_name], before[field_name], field_name)
        self.assertEqual(channels(self.db, "s1")["香蕉生图"]["local_channel_id"], 1)

        # Subsequent sync must NOT issue any PATCH or report channel changes
        self.site.calls.clear()
        again = self.ok()
        self.assertEqual(self.site.calls, [])
        self.assertEqual(again["channel_changes"], [])

    def test_manual_override_1_prevents_auto_switch_to_24(self):
        self.u["channel_type_overrides"] = {"香蕉生图": 1}
        self.api.data = {
            "group_ratio": {"香蕉生图": 1.0},
            "data": [
                {
                    "model_name": "gemini-3.1-flash-image",
                    "enable_groups": ["香蕉生图"],
                    "quota_type": 1,
                    "model_price": 0.08,
                    "supported_endpoint_types": ["gemini", "openai"],
                }
            ],
        }
        self.secret("香蕉生图")
        report = self.ok()
        self.assertEqual(self.site.rows[1]["type"], 1)
        self.assertTrue(
            any("1 OpenAI" in line and "人工覆盖" in line for line in report["channel_changes"]),
            report["channel_changes"],
        )
        self.assertEqual(
            report["channel_type_decisions"]["香蕉生图"]["reason"], "manual_override"
        )

    def test_unknown_endpoints_preserve_existing_24_and_default_new_to_1(self):
        self.api.data = {
            "group_ratio": {"香蕉生图": 1.0, "新图片组": 1.0},
            "data": [
                {
                    "model_name": "gemini-3.1-flash-image",
                    "enable_groups": ["香蕉生图"],
                    "quota_type": 1,
                    "model_price": 0.08,
                    "supported_endpoint_types": ["gemini", "openai"],
                },
                {
                    "model_name": "gpt-image-2",
                    "enable_groups": ["新图片组"],
                    "quota_type": 1,
                    "model_price": 0.1,
                    "supported_endpoint_types": ["openai"],
                },
            ],
        }
        self.secret("香蕉生图")
        self.ok()
        self.assertEqual(self.site.rows[1]["type"], 24)

        # Now upstream returns missing/null/malformed endpoint types; also enable 新图片组
        self.secret("新图片组")
        for bad_val in ("__MISSING__", None, "gemini", ["gemini", 42], []):
            item0 = {
                "model_name": "gemini-3.1-flash-image",
                "enable_groups": ["香蕉生图"],
                "quota_type": 1,
                "model_price": 0.08,
            }
            item1 = {
                "model_name": "gpt-image-2",
                "enable_groups": ["新图片组"],
                "quota_type": 1,
                "model_price": 0.1,
            }
            if bad_val != "__MISSING__":
                item0["supported_endpoint_types"] = bad_val
                item1["supported_endpoint_types"] = bad_val
            self.api.data["data"] = [item0, item1]
            self.site.calls.clear()
            r = self.ok()
            # Existing 24 channel MUST remain 24 (preserve_existing), no PATCH
            self.assertEqual(self.site.rows[1]["type"], 24)
            self.assertNotIn("patch", self.site.calls)
            self.assertEqual(
                r["channel_type_decisions"]["香蕉生图"]["reason"], "preserve_existing"
            )
            # New channel created with default type 1
            new_ch = next(
                c for c in self.site.rows.values() if c["group"] == "s1-新图片组"
            )
            self.assertEqual(new_ch["type"], 1)

    def test_mixed_image_group_stays_default_and_warns(self):
        self.api.data = {
            "group_ratio": {"混合生图": 1.0},
            "data": [
                {
                    "model_name": "gemini-3.1-flash-image",
                    "enable_groups": ["混合生图"],
                    "quota_type": 1,
                    "model_price": 0.08,
                    "supported_endpoint_types": ["gemini", "openai"],
                },
                {
                    "model_name": "gpt-image-2",
                    "enable_groups": ["混合生图"],
                    "quota_type": 1,
                    "model_price": 0.1,
                    "supported_endpoint_types": ["image-generation", "openai"],
                },
            ],
        }
        self.secret("混合生图")
        report = self.ok()
        self.assertEqual(self.site.rows[1]["type"], 1)
        self.assertTrue(
            any("混合生图" in w and "gemini" in w.lower() for w in report["warnings"]),
            report["warnings"],
        )

    def test_video_gpt_claude_gemini_text_and_default_stay_type_1_with_protocol_hints(
        self,
    ):
        groups = [
            "香蕉生图",
            "Gemini文本",
            "Claude",
            "满血Claude",
            "image2 1k",
            "grok生图",
            "视频音乐",
            "GPT语言",
            "DeepSeek",
            "default",
        ]
        self.api.data = {
            "group_ratio": {g: 1.0 for g in groups},
            "data": [
                {
                    "model_name": "gemini-3.1-flash-image",
                    "enable_groups": ["香蕉生图", "default"],
                    "quota_type": 1,
                    "model_price": 0.08,
                    "supported_endpoint_types": ["gemini", "openai"],
                },
                {
                    "model_name": "gemini-2.5-pro",
                    "enable_groups": ["Gemini文本", "default"],
                    "quota_type": 0,
                    "model_ratio": 1.25,
                    "completion_ratio": 4.0,
                    "supported_endpoint_types": ["gemini", "openai"],
                },
                {
                    "model_name": "claude-sonnet-4",
                    "enable_groups": ["Claude", "满血Claude", "default"],
                    "quota_type": 0,
                    "model_ratio": 1.5,
                    "completion_ratio": 5.0,
                    "supported_endpoint_types": ["anthropic", "openai"],
                },
                {
                    "model_name": "gpt-image-1.5",
                    "enable_groups": ["image2 1k", "default"],
                    "quota_type": 1,
                    "model_price": 0.1,
                    "supported_endpoint_types": ["image-generation", "openai"],
                },
                {
                    "model_name": "grok-imagine-image",
                    "enable_groups": ["grok生图", "default"],
                    "quota_type": 1,
                    "model_price": 0.05,
                    "supported_endpoint_types": ["openai", "openai-response"],
                },
                {
                    "model_name": "sora-2",
                    "enable_groups": ["视频音乐", "default"],
                    "quota_type": 1,
                    "model_price": 0.2,
                    "billing_mode": "tiered_expr",
                    "billing_expr": 'tier("video", u("seconds") * 0.1)',
                    "supported_endpoint_types": ["openai"],
                },
                {
                    "model_name": "gpt-5",
                    "enable_groups": ["GPT语言", "default"],
                    "quota_type": 0,
                    "model_ratio": 1.0,
                    "completion_ratio": 4.0,
                    "supported_endpoint_types": ["openai"],
                },
                {
                    "model_name": "deepseek-chat",
                    "enable_groups": ["DeepSeek", "default"],
                    "quota_type": 0,
                    "model_ratio": 0.5,
                    "completion_ratio": 2.0,
                    "supported_endpoint_types": ["openai"],
                },
            ],
        }
        # Enable managed_video_plugin so sora-2 isn't blocked by prefix_usage
        self.cfg["local_site"]["managed_video_plugin"] = True
        for g in groups:
            self.secret(g)

        report = self.ok()
        by_origin = {
            g: self.site.rows[row["local_channel_id"]]["type"]
            for g, row in channels(self.db, "s1").items()
        }
        self.assertEqual(by_origin["香蕉生图"], 24)
        for g in (
            "Gemini文本",
            "Claude",
            "满血Claude",
            "image2 1k",
            "grok生图",
            "视频音乐",
            "GPT语言",
            "DeepSeek",
            "default",
        ):
            self.assertEqual(by_origin[g], 1, g)

        # Gemini文本, Claude, 满血Claude must have protocol hints; warnings must be empty
        hints = report.get("protocol_hints", [])
        self.assertEqual(report["warnings"], [])
        for g in ("Gemini文本", "Claude", "满血Claude"):
            self.assertTrue(
                any(
                    g in h and "上游支持原生协议" in h and "可用类型覆盖启用" in h
                    for h in hints
                ),
                (g, hints),
            )
        # Non-native or auto-switched or mixed groups must NOT have protocol hints
        for g in ("香蕉生图", "视频音乐", "GPT语言", "DeepSeek", "image2 1k", "grok生图", "default"):
            self.assertFalse(any(g in h for h in hints), (g, hints))

    def test_web_ui_channel_type_override_help_text(self):
        static_dir = Path(__file__).parents[1] / "autosync" / "web" / "static"
        html = (static_dir / "web_ui.html").read_text(encoding="utf-8")
        js = (static_dir / "app.js").read_text(encoding="utf-8")
        css = (static_dir / "style.css").read_text(encoding="utf-8")
        self.assertIn("自动识别", html)
        self.assertIn("1=OpenAI", html)
        self.assertIn("14=Anthropic", html)
        self.assertIn("24=Gemini", html)
        self.assertNotIn("kv_channel_type_overrides", html)
        self.assertIn("data-group-type-select", js)
        self.assertIn("applyGroupChannelTypeOverride", js)
        self.assertNotIn('parseKvFromDom("channel_type_overrides"', js)
        self.assertIn(".table-type-select", css)

    def test_dashboard_panel_exposes_channel_type_decision_and_hint_per_group(self):
        from autosync.web.admin import build_upstream_panel

        self.u["channel_type_overrides"] = {"GPT语言": 1}
        self.api.data = {
            "group_ratio": {"香蕉生图": 1.0, "Claude": 1.0, "GPT语言": 1.0},
            "data": [
                {
                    "model_name": "gemini-3.1-flash-image",
                    "enable_groups": ["香蕉生图"],
                    "quota_type": 1,
                    "model_price": 0.08,
                    "supported_endpoint_types": ["gemini", "openai"],
                },
                {
                    "model_name": "claude-sonnet-4",
                    "enable_groups": ["Claude"],
                    "quota_type": 0,
                    "model_ratio": 1.5,
                    "completion_ratio": 5.0,
                    "supported_endpoint_types": ["anthropic", "openai"],
                },
                {
                    "model_name": "gpt-5",
                    "enable_groups": ["GPT语言"],
                    "quota_type": 0,
                    "model_ratio": 1.0,
                    "completion_ratio": 4.0,
                    "supported_endpoint_types": ["openai"],
                },
            ],
        }
        for g in ("香蕉生图", "Claude", "GPT语言"):
            self.secret(g)
        self.ok(dry=True)

        panel = build_upstream_panel(self.db, self.v, self.u)
        rows = {r["group"]: r for r in panel["rows"]}
        self.assertEqual(rows["香蕉生图"]["channel_type_decision"]["target_type"], 24)
        self.assertIsNone(rows["香蕉生图"]["channel_type_override"])
        self.assertEqual(rows["Claude"]["channel_type_decision"]["target_type"], 1)
        self.assertIn("14 Anthropic", rows["Claude"]["protocol_hint"])
        self.assertEqual(rows["GPT语言"]["channel_type_override"], 1)
