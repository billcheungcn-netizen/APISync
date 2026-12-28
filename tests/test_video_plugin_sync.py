import json
import shutil
import subprocess
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from autosync.adapters.standard_newapi import parse
from autosync.config import validate
from autosync.engine.orchestrator import execute
from autosync.engine.video_plugin_sync import (
    PLUGIN_KEY,
    TEMPLATE_PATH,
    merge_managed_state,
    next_version,
    normalize_source_for_compare,
    parse_managed_state,
    render_plugin_source,
    spec_from_expr,
    sync_video_plugin,
)
from autosync.models import NormalizedPricing
from autosync.storage.repo import save_key
from autosync.web import admin
from tests.support import API, Case


def _make_video_api(models_api, doc_items):
    api = API()
    api.data = {
        "group_ratio": {"default": 1.0, "video": 1.0},
        "data": models_api,
    }
    api.collect = lambda u: NormalizedPricing(parse(api.data), doc=deepcopy(doc_items))
    return api


class VideoPluginUnitTest(unittest.TestCase):
    def test_template_is_brand_neutral(self):
        raw = TEMPLATE_PATH.read_text(encoding="utf-8")
        low = raw.lower()
        for forbidden in ("private-brand", "upstream-secret", "example-corp"):
            self.assertNotIn(forbidden, low)
        self.assertIn('key: "universal-video-relay"', raw)
        self.assertIn("channelTypes: [1]", raw)

    def test_spec_from_expr_variants(self):
        s_res = spec_from_expr(
            "kling-video-v4",
            'u("resolution") == "720p" ? tier("720p", u("seconds") * 0.2) : tier("1080p", u("seconds") * 0.4)',
        )
        self.assertEqual(
            s_res,
            {
                "billing": "per_second_res",
                "defaultSeconds": 5,
                "resolutions": ["720p", "1080p"],
                "defaultResolution": "720p",
            },
        )
        s_sec = spec_from_expr("muse-video", 'tier("video", u("seconds") * 0.1)')
        self.assertEqual(s_sec, {"billing": "per_second", "defaultSeconds": 6})
        s_req = spec_from_expr(
            "seedance-2.0-fast-15s", 'tier("request", u("requests") * 0.5)'
        )
        self.assertEqual(s_req, {"billing": "per_request", "defaultSeconds": 15})
        # 非任务参数公式不纳入视频插件
        self.assertIsNone(spec_from_expr("seedance-2.5-pro", 'tier("request", fixed(0.5))'))
        self.assertIsNone(
            spec_from_expr("claude-4", 'tier("base", p * 1.5 + c * 7.5)')
        )

    def test_next_version_and_idempotent_hash(self):
        self.assertEqual(next_version("", []), "1.0.0")
        self.assertEqual(next_version("1.0.0", ["1.0.0", "1.0.3", "1.0.2"]), "1.0.4")
        state = {"upstreams": {"s1": {"host": "api.one.example", "models": {"s1-v": {"billing": "per_second", "defaultSeconds": 5}}}}}
        s1 = render_plugin_source("1.0.0", ["api.one.example"], {"s1-v": {"billing": "per_second", "defaultSeconds": 5}}, state)
        s2 = render_plugin_source("1.0.9", ["api.one.example"], {"s1-v": {"billing": "per_second", "defaultSeconds": 5}}, state)
        self.assertEqual(normalize_source_for_compare(s1), normalize_source_for_compare(s2))
        self.assertEqual(parse_managed_state(s1), state)

    def test_merge_managed_state_conflict_fail_closed(self):
        existing = {
            "upstreams": {
                "s1": {
                    "host": "api.one.example",
                    "models": {"kling-video-v4": {"billing": "per_second", "defaultSeconds": 5}},
                }
            }
        }
        with self.assertRaises(ValueError):
            merge_managed_state(
                existing,
                {"s1", "s2"},
                "s2",
                "api.two.example",
                {"kling-video-v4": {"billing": "per_second", "defaultSeconds": 5}},
            )

    @unittest.skipUnless(shutil.which("node"), "需要本地 Node.js 执行插件模块单测")
    def test_rendered_js_plugin_runtime_behavior_with_node(self):
        specs = {
            "s1-kling-video-v4": {
                "billing": "per_second_res",
                "defaultSeconds": 5,
                "resolutions": ["720p", "1080p"],
                "defaultResolution": "720p",
            },
            "s2-kling-video-v4": {
                "billing": "per_second_res",
                "defaultSeconds": 5,
                "resolutions": ["480p", "720p", "1080p"],
                "defaultResolution": "720p",
            },
            "s1-muse-video": {"billing": "per_second", "defaultSeconds": 6},
            "s1-seedance-2.5-pro": {"billing": "per_request", "defaultSeconds": 5},
        }
        state = {
            "upstreams": {
                "s1": {
                    "host": "api.one.example",
                    "models": {
                        k: v for k, v in specs.items() if k.startswith("s1-")
                    },
                },
                "s2": {
                    "host": "api.two.example",
                    "models": {
                        k: v for k, v in specs.items() if k.startswith("s2-")
                    },
                },
            }
        }
        source = render_plugin_source(
            "1.0.2", ["api.one.example", "api.two.example"], specs, state
        )
        with tempfile.TemporaryDirectory() as td:
            mod_path = Path(td) / "universal-video-relay.mjs"
            mod_path.write_text(source, encoding="utf-8")
            script = r"""
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
const mod = await import(pathToFileURL(process.argv[1]).href);

assert.equal(mod.meta.key, "universal-video-relay");
assert.equal(mod.meta.version, "1.0.2");
assert.deepEqual(mod.meta.channelTypes, [1]);
assert.deepEqual(mod.meta.allowedHosts, ["api.one.example", "api.two.example"]);
assert.equal(mod.meta.models.length, 4);

// buildSubmitRequest must send upstreamModel (unprefixed) to upstream
const req1 = mod.buildSubmitRequest({
  model: "s1-kling-video-v4",
  upstreamModel: "kling-video-v4",
  baseUrl: "https://api.one.example/v1",
  apiKey: "sk-test-1",
  requestBody: { model: "s1-kling-video-v4", prompt: "cat", seconds: "8", resolution: "1080p" },
});
assert.equal(req1.url, "https://api.one.example/v1/videos");
assert.equal(req1.body.model, "kling-video-v4");

// multipart file relay uses neutral __relay_upload_ref__
const dec = mod.protocols.openai_video.decodeRequest({
  operation: "create",
  stream: false,
  model: "s1-kling-video-v4",
  upstreamModel: "kling-video-v4",
  body: {
    kind: "multipart",
    fields: { prompt: ["dog"], seconds: ["5"] },
    files: [{ field: "input_reference", ref: "file_123", filename: "a.png", size: 1024 }],
  },
});
assert.equal(dec.model, "s1-kling-video-v4");
assert.equal(dec.requestBody.model, "kling-video-v4");
const mpReq = mod.buildSubmitRequest({
  model: "s1-kling-video-v4",
  upstreamModel: "kling-video-v4",
  baseUrl: "https://api.one.example",
  apiKey: "sk-test-1",
  requestBody: dec.requestBody,
});
assert.equal(mpReq.bodyType, "multipart");
assert.ok(mpReq.parts.some((p) => p.fileRef === "file_123"));

// s1 vs s2 prefixed models use their own resolution specs
const uS1 = mod.extractUsageOnSubmit({
  model: "s1-kling-video-v4",
  upstreamModel: "kling-video-v4",
  requestBody: { seconds: "6", resolution: "480p" },
});
assert.deepEqual(uS1, { seconds: 6, resolution: "720p" }); // 480p not in s1 -> fallback 720p

const uS2 = mod.extractUsageOnSubmit({
  model: "s2-kling-video-v4",
  upstreamModel: "kling-video-v4",
  requestBody: { seconds: "6", resolution: "480p" },
});
assert.deepEqual(uS2, { seconds: 6, resolution: "480p" }); // 480p IS in s2

// Failure refunds to 0 across all 3 billing modes
const sub = mod.parseSubmitResponse(
  { model: "s1-kling-video-v4", requestBody: { seconds: "8", resolution: "1080p" } },
  { statusCode: 200, body: { id: "vid_1", status: "queued" } }
);
// Fractional seconds from upstream completion (e.g. 3.029s) are preserved to 3 decimals
assert.deepEqual(
  mod.extractUsageOnComplete(
    { model: "s1-kling-video-v4", state: sub.state },
    { status: "SUCCESS" },
    { seconds: 3.029, resolution: "720p" }
  ),
  { seconds: 3.029, resolution: "720p" }
);
assert.deepEqual(
  mod.extractUsageOnComplete({ model: "s1-kling-video-v4", state: sub.state }, { status: "FAILURE" }, {}),
  { seconds: 0, resolution: "1080p" }
);
assert.deepEqual(
  mod.extractUsageOnComplete({ model: "s1-muse-video", state: {} }, { status: "FAILURE" }, {}),
  { seconds: 0 }
);
assert.deepEqual(
  mod.extractUsageOnComplete({ model: "s1-seedance-2.5-pro", state: {} }, { status: "FAILURE" }, {}),
  { requests: 0 }
);
assert.deepEqual(
  mod.extractUsageOnComplete({ model: "s1-seedance-2.5-pro", state: {} }, { status: "SUCCESS" }, {}),
  { requests: 1 }
);

// render always returns local proxy content URL and local model name
const rendered = mod.protocols.openai_video.render(
  { model: "s1-kling-video-v4", serverAddress: "https://gateway.example" },
  { task_id: "task_99", status: "SUCCESS", data: { model: "kling-video-v4", url: "https://secret-upstream.example/v.mp4" } }
);
assert.equal(rendered.model, "s1-kling-video-v4");
assert.equal(rendered.url, "https://gateway.example/v1/videos/task_99/content");
console.log("NODE_PLUGIN_OK");
"""
            res = subprocess.run(
                ["node", "--input-type=module", "-e", script, str(mod_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertIn("NODE_PLUGIN_OK", res.stdout)


class VideoPluginOrchestratorTest(Case):
    def _setup_video_upstream(self, u, models_api, doc_items):
        for g in ("default", "video"):
            save_key(self.v, u, g, f"sk-{u['code']}-{g}-key")
        return _make_video_api(models_api, doc_items)

    def _s1_payload(self):
        models_api = [
            {
                "model_name": "kling-video-v4",
                "enable_groups": ["video"],
                "quota_type": 0,
                "model_ratio": 1.0,
                "completion_ratio": 1.0,
                "billing_mode": "tiered_expr",
                "billing_expr": 'u("resolution") == "720p" ? tier("720p", u("seconds") * 0.2) : tier("1080p", u("seconds") * 0.4)',
            },
            {
                "model_name": "muse-video",
                "enable_groups": ["video"],
                "quota_type": 0,
                "model_ratio": 1.0,
                "completion_ratio": 1.0,
                "billing_mode": "tiered_expr",
                "billing_expr": 'tier("video", u("seconds") * 0.1)',
            },
            {
                "model_name": "seedance-2.5-pro",
                "enable_groups": ["video"],
                "quota_type": 0,
                "model_ratio": 1.0,
                "completion_ratio": 1.0,
                "billing_mode": "tiered_expr",
                "billing_expr": 'tier("request", u("count") * 0.5)',
            },
            {"model_name": "gpt-image-2", "enable_groups": ["default"], "quota_type": 1, "model_price": 0.1},
        ]
        return models_api, {}

    def test_disabled_by_default_keeps_prefix_usage_guard_and_zero_plugin_calls(self):
        self.assertFalse(self.cfg["local_site"]["managed_video_plugin"])
        self.api = self._setup_video_upstream(self.u, *self._s1_payload())
        r = self.ok()
        # 未开启托管插件：按秒/分辨率带前缀视频被单条 prefix_usage 拦截，按次视频仍用 fixed(...)
        self.assertEqual(r["blocked"]["kling-video-v4"], "prefix_usage")
        self.assertEqual(r["blocked"]["muse-video"], "prefix_usage")
        self.assertIn("托管通用视频任务插件", r["blocked_details"]["kling-video-v4"]["reason"])
        self.assertEqual(
            self.site.opts["billing_setting.billing_expr"]["s1-seedance-2.5-pro"],
            'tier("request", fixed(0.5))',
        )
        self.assertFalse(any(str(c).startswith("plugin:") for c in self.site.calls))

    def test_enabled_dry_run_previews_without_writing_then_real_sync_writes_plugin_before_pricing(self):
        self.cfg["local_site"]["managed_video_plugin"] = True
        self.api = self._setup_video_upstream(self.u, *self._s1_payload())

        # Dry-run 绝不调用远端写入接口
        dry_r = self.ok(dry=True)
        self.assertEqual(dry_r["blocked"], {})
        self.assertEqual(dry_r["video_plugin"]["action"], "create")
        self.assertTrue(dry_r["video_plugin"]["would_write"])
        self.assertEqual(dry_r["video_plugin"]["models_count"], 3)
        self.assertEqual(self.site.calls, [])
        self.assertEqual(self.site.plugins, {})

        # 正式同步：先写插件，再写 billing_expr 与 billing_mode
        r = self.ok(dry=False)
        self.assertEqual(r["blocked"], {})
        self.assertEqual(r["video_plugin"]["action"], "create")
        self.assertEqual(r["video_plugin"]["version"], "1.0.0")
        self.assertIn("video_plugin", r["writes"])

        put_idx = self.site.calls.index(f"plugin:put:{PLUGIN_KEY}:1.0.0")
        expr_idx = self.site.calls.index("billing_setting.billing_expr")
        mode_idx = self.site.calls.index("billing_setting.billing_mode")
        self.assertLess(put_idx, expr_idx)
        self.assertLess(expr_idx, mode_idx)

        # 按次视频模型在托管模式下使用 u("requests") * ... 支持失败退费
        self.assertEqual(
            self.site.opts["billing_setting.billing_expr"]["s1-seedance-2.5-pro"],
            'tier("request", u("requests") * 0.5)',
        )
        self.assertEqual(
            self.site.opts["billing_setting.billing_expr"]["s1-kling-video-v4"],
            'u("resolution") == "720p" ? tier("720p", u("seconds") * 0.2) : tier("1080p", u("seconds") * 0.4)',
        )
        # 幂等复跑：无任何插件写入
        calls_before = len(self.site.calls)
        r2 = self.ok(dry=False)
        self.assertEqual(r2["video_plugin"]["action"], "unchanged")
        self.assertFalse(r2["video_plugin"]["would_write"])
        self.assertEqual(len(self.site.calls), calls_before)

    def test_smooth_upgrade_from_fixed_to_managed_video_plugin_without_force(self):
        # 第一轮关闭托管插件，先以 fixed(...) 上架按次视频模型
        self.api = self._setup_video_upstream(self.u, *self._s1_payload())
        self.ok(dry=False)
        self.assertEqual(
            self.site.opts["billing_setting.billing_expr"]["s1-seedance-2.5-pro"],
            'tier("request", fixed(0.5))',
        )
        # 第二轮开启托管插件，常规同步即可平滑升级，不误触发 shape 熔断
        self.cfg["local_site"]["managed_video_plugin"] = True
        r2 = self.ok(dry=False)
        self.assertEqual(r2["frozen"], [])
        self.assertEqual(r2["blocked"], {})
        self.assertEqual(
            self.site.opts["billing_setting.billing_expr"]["s1-seedance-2.5-pro"],
            'tier("request", u("requests") * 0.5)',
        )
        self.assertIn("s1-kling-video-v4", self.site.task_plugin(PLUGIN_KEY)["meta"]["models"])
        self.assertIn("s1-seedance-2.5-pro", self.site.task_plugin(PLUGIN_KEY)["meta"]["models"])

    def test_multi_upstream_same_video_model_coexist_and_isolate_failures(self):
        self.cfg["local_site"]["managed_video_plugin"] = True
        u2 = deepcopy(self.u)
        u2.update(
            code="s2",
            internal_name="测试二号",
            public_name="线路2",
            base_url="https://api.second.example",
            manual_price_overrides={
                "kling-video-v4": {
                    "kind": "tiered_expr",
                    "expr": 'u("resolution") == "480p" ? tier("480p", u("seconds") * 0.15) : tier("1080p", u("seconds") * 0.45)',
                }
            },
        )
        self.cfg["upstreams"].append(u2)
        validate(self.cfg)

        api1 = self._setup_video_upstream(self.u, *self._s1_payload())
        api2 = self._setup_video_upstream(
            u2,
            [{"model_name": "kling-video-v4", "enable_groups": ["video"], "quota_type": 1, "model_price": 0.1}],
            {},
        )
        apis = {"s1": api1, "s2": api2}

        # 1. 先仅同步 s1
        res1 = execute(self.path, self.v, self.cfg, self.site, only="s1", factory=lambda u, t: apis[u["code"]])
        self.assertEqual(res1["s1"]["status"], "ok")
        meta1 = self.site.task_plugin(PLUGIN_KEY)["meta"]
        self.assertEqual(meta1["version"], "1.0.0")
        self.assertEqual(meta1["allowedHosts"], ["upstream.example.com"])

        # 2. 再仅同步 s2 -> 热更新至 1.0.1 并激活，两家同名带前缀模型并存
        res2 = execute(self.path, self.v, self.cfg, self.site, only="s2", factory=lambda u, t: apis[u["code"]])
        self.assertEqual(res2["s2"]["status"], "ok")
        self.assertEqual(res2["s2"]["video_plugin"]["action"], "update")
        self.assertEqual(res2["s2"]["video_plugin"]["version"], "1.0.1")
        self.assertIn(f"plugin:activate:{PLUGIN_KEY}:1.0.1", self.site.calls)
        meta2 = self.site.task_plugin(PLUGIN_KEY)["meta"]
        self.assertEqual(meta2["allowedHosts"], ["api.second.example", "upstream.example.com"])
        self.assertIn("s1-kling-video-v4", meta2["models"])
        self.assertIn("s2-kling-video-v4", meta2["models"])

        # 3. 再次仅同步 s1 -> 绝不抹掉 s2，且幂等无写操作
        calls_before = len(self.site.calls)
        res3 = execute(self.path, self.v, self.cfg, self.site, only="s1", factory=lambda u, t: apis[u["code"]])
        self.assertEqual(res3["s1"]["video_plugin"]["action"], "unchanged")
        self.assertEqual(len(self.site.calls), calls_before)
        self.assertIn("s2-kling-video-v4", self.site.task_plugin(PLUGIN_KEY)["meta"]["models"])

        # 4. 故障隔离：s1 采集抛异常，s2 新增按秒模型依然成功更新到 1.0.2 且保留 s1 存量模型
        def broken_factory(u, t):
            if u["code"] == "s1":
                bad = API()
                bad.collect = lambda _: (_ for _ in ()).throw(RuntimeError("upstream down"))
                return bad
            return api2

        u2["manual_price_overrides"]["wan-3.0"] = {
            "kind": "tiered_expr",
            "expr": 'tier("video", u("seconds") * 0.2)',
        }
        api2.data["data"].append(
            {"model_name": "wan-3.0", "enable_groups": ["video"], "quota_type": 1, "model_price": 0.1}
        )
        res4 = execute(self.path, self.v, self.cfg, self.site, factory=broken_factory)
        self.assertEqual(res4["s1"]["status"], "failed")
        self.assertEqual(res4["s2"]["status"], "ok")
        meta4 = self.site.task_plugin(PLUGIN_KEY)["meta"]
        self.assertEqual(meta4["version"], "1.0.2")
        self.assertIn("s1-kling-video-v4", meta4["models"])
        self.assertIn("s2-kling-video-v4", meta4["models"])
        self.assertIn("s2-wan-3.0", meta4["models"])

        # 5. 插件若被禁用，同步时自动重新启用
        self.site.set_task_plugin_status(PLUGIN_KEY, False)
        vp_en = sync_video_plugin(
            self.site,
            self.cfg,
            u2,
            {
                "s2-kling-video-v4": spec_from_expr("kling-video-v4", u2["manual_price_overrides"]["kling-video-v4"]["expr"]),
                "s2-wan-3.0": spec_from_expr("wan-3.0", u2["manual_price_overrides"]["wan-3.0"]["expr"]),
            },
            dry=False,
        )
        self.assertEqual(vp_en["action"], "enable")
        self.assertTrue(self.site.plugins[PLUGIN_KEY]["enabled"])

        # 6. 停用 s2 后再同步 s1，自动清理 s2 的模型与域名，并准确上报 removed 差异
        u2["enabled"] = False
        res5 = execute(self.path, self.v, self.cfg, self.site, only="s1", factory=lambda u, t: apis[u["code"]])
        self.assertEqual(res5["s1"]["status"], "ok")
        self.assertEqual(
            res5["s1"]["video_plugin"]["removed_models"],
            ["s2-kling-video-v4", "s2-wan-3.0"],
        )
        self.assertEqual(
            res5["s1"]["video_plugin"]["removed_hosts"],
            ["api.second.example"],
        )
        meta5 = self.site.task_plugin(PLUGIN_KEY)["meta"]
        self.assertEqual(meta5["allowedHosts"], ["upstream.example.com"])
        self.assertNotIn("s2-kling-video-v4", meta5["models"])
        self.assertIn("s1-kling-video-v4", meta5["models"])

    def test_rename_unprefixed_video_back_to_prefixed_cleans_mode_before_expr(self):
        # 模拟线上先去前缀上架视频模型，再开启托管插件并恢复 s1- 前缀
        self.u["model_aliases"] = {
            "kling-video-v4": "kling-video-v4",
            "muse-video": "muse-video",
        }
        self.api = self._setup_video_upstream(self.u, *self._s1_payload())
        self.ok(dry=False)
        self.assertIn("kling-video-v4", self.site.opts["billing_setting.billing_expr"])
        self.assertIn("kling-video-v4", self.site.opts["billing_setting.billing_mode"])

        # 开启托管插件并清理临时去前缀别名，验证清理旧键时先删 billing_mode 再删 billing_expr
        self.cfg["local_site"]["managed_video_plugin"] = True
        self.u["model_aliases"] = {}
        r2 = self.ok(dry=False)
        self.assertEqual(r2["blocked"], {})
        self.assertNotIn("kling-video-v4", self.site.opts["billing_setting.billing_mode"])
        self.assertNotIn("kling-video-v4", self.site.opts["billing_setting.billing_expr"])
        self.assertIn("s1-kling-video-v4", self.site.opts["billing_setting.billing_mode"])
        self.assertIn("s1-kling-video-v4", self.site.opts["billing_setting.billing_expr"])

    def test_upstream_live_video_expr_prevents_stale_doc_loss(self):
        from autosync.engine.pricing_guard import parse_upstream_video_expr

        self.assertEqual(
            parse_upstream_video_expr('tier("base", u("count") * 3.9)'),
            {"billing": "per_request", "price": 3.9},
        )
        self.assertEqual(
            parse_upstream_video_expr('tier("1080p", u("seconds") * 0.325)'),
            {"billing": "per_second", "price": 0.325},
        )
        self.assertEqual(
            parse_upstream_video_expr(
                'u("resolution") == "720p" ? tier("720p", u("seconds") * 0.2) : u("resolution") == "1080p" ? tier("1080p", u("seconds") * 0.33) : tier("4k", u("seconds") * 0.46)'
            ),
            {"billing": "per_second_res", "tiers": {"720p": 0.2, "1080p": 0.33, "4k": 0.46}},
        )
        self.assertIsNone(parse_upstream_video_expr('tier("base", u("unknown") * 1.0)'))

        self.cfg["local_site"]["managed_video_plugin"] = True
        models_api = [
            {
                "model_name": "muse-video",
                "enable_groups": ["video"],
                "quota_type": 0,
                "model_ratio": 37.5,
                "completion_ratio": 4,
                "billing_mode": "tiered_expr",
                "billing_expr": 'tier("base", u("seconds") * 0.03)',
            },
            {
                "model_name": "kling-video-v4.5-preview",
                "enable_groups": ["video"],
                "quota_type": 0,
                "model_ratio": 37.5,
                "completion_ratio": 4,
                "billing_mode": "tiered_expr",
                "billing_expr": 'tier("1080p", u("seconds") * 0.325)',
            },
            {
                "model_name": "seedance-2.6",
                "enable_groups": ["video"],
                "quota_type": 0,
                "model_ratio": 37.5,
                "completion_ratio": 1,
                "billing_mode": "tiered_expr",
                "billing_expr": 'u("resolution") == "720p" ? tier("720p", u("seconds") * 0.2) : u("resolution") == "1080p" ? tier("1080p", u("seconds") * 0.33) : tier("4k", u("seconds") * 0.46)',
            },
            {
                "model_name": "seedance-2.5-pro",
                "enable_groups": ["video"],
                "quota_type": 0,
                "model_ratio": 37.5,
                "completion_ratio": 4,
                "billing_mode": "tiered_expr",
                "billing_expr": 'tier("base", u("count") * 5.2)',
            },
            {
                "model_name": "happywan-deal-720p",
                "enable_groups": ["video"],
                "quota_type": 0,
                "model_ratio": 37.5,
                "completion_ratio": 4,
                "billing_mode": "tiered_expr",
                "billing_expr": 'tier("base", u("seconds") * 0.2)',
            },
        ]
        self.api = self._setup_video_upstream(self.u, models_api, {})
        r = self.ok(dry=False)
        self.assertEqual(r["blocked"], {})
        exprs = self.site.opts["billing_setting.billing_expr"]
        self.assertEqual(exprs["s1-muse-video"], 'tier("video", u("seconds") * 0.03)')
        self.assertEqual(
            exprs["s1-kling-video-v4.5-preview"], 'tier("video", u("seconds") * 0.325)'
        )
        self.assertEqual(
            exprs["s1-seedance-2.6"],
            'u("resolution") == "720p" ? tier("720p", u("seconds") * 0.2) : u("resolution") == "1080p" ? tier("1080p", u("seconds") * 0.33) : tier("4k", u("seconds") * 0.46)',
        )
        self.assertEqual(
            exprs["s1-seedance-2.5-pro"], 'tier("request", u("requests") * 5.2)'
        )
        self.assertEqual(
            exprs["s1-happywan-deal-720p"], 'tier("video", u("seconds") * 0.2)'
        )
        plugin_models = self.site.task_plugin(PLUGIN_KEY)["meta"]["models"]
        for m in (
            "s1-muse-video",
            "s1-kling-video-v4.5-preview",
            "s1-seedance-2.6",
            "s1-seedance-2.5-pro",
            "s1-happywan-deal-720p",
        ):
            self.assertIn(m, plugin_models)

    def test_force_allows_video_shape_change_and_3x_rise_then_normal_sync_stays_ok(self):
        self.cfg["local_site"]["managed_video_plugin"] = True
        models_v1 = [
            {
                "model_name": "muse-video",
                "enable_groups": ["video"],
                "quota_type": 0,
                "model_ratio": 37.5,
                "completion_ratio": 4,
                "billing_mode": "tiered_expr",
                "billing_expr": 'tier("base", u("seconds") * 0.01)',
            },
            {
                "model_name": "kling-video-v4.5-preview",
                "enable_groups": ["video"],
                "quota_type": 0,
                "model_ratio": 37.5,
                "completion_ratio": 4,
                "billing_mode": "tiered_expr",
                "billing_expr": 'u("resolution") == "480p" ? tier("480p", u("seconds") * 0.104) : tier("1080p", u("seconds") * 0.325)',
            },
        ]
        self.api = self._setup_video_upstream(self.u, models_v1, {})
        self.ok(dry=False)

        # 上游实时接口涨价 3x 且 kling 改单档
        self.api.data["data"][0].update(billing_mode="tiered_expr", billing_expr='tier("base", u("seconds") * 0.03)')
        self.api.data["data"][1].update(billing_mode="tiered_expr", billing_expr='tier("1080p", u("seconds") * 0.325)')

        # 常规同步必须触发保护
        r_prot = self.sync(dry=False, force=False)
        self.assertEqual(r_prot["status"], "protected")

        # 强制同步放行并刷新基线与插件
        r_force = self.ok(dry=False, force=True)
        self.assertEqual(r_force["frozen"], [])
        self.assertEqual(self.site.opts["billing_setting.billing_expr"]["s1-muse-video"], 'tier("video", u("seconds") * 0.03)')
        self.assertEqual(self.site.opts["billing_setting.billing_expr"]["s1-kling-video-v4.5-preview"], 'tier("video", u("seconds") * 0.325)')

        # 下一轮常规同步不再被旧 anchor 永久卡死
        r_next = self.ok(dry=False, force=False)
        self.assertEqual(r_next["frozen"], [])
        self.assertEqual(r_next["changes"], [])

    def test_admin_model_pricing_comparison_all_billing_types(self):
        u = deepcopy(self.u)
        u["default_markup"] = 1.5
        u["group_markups"] = {"Claude": 1.5, "满血Claude": 1.5, "香蕉生图": 1.5}
        u["model_markups"] = {"gpt-image-2": 2.0}
        rows = [
            {"group": "Claude", "mapping": {"claude-opus-4-7": "s1-claude-opus-4-7"}},
            {"group": "满血Claude", "mapping": {"claude-opus-4-7": "s1-claude-opus-4-7"}},
            {"group": "6.3a", "mapping": {"gpt-6.3-astra": "s1-gpt-6.3-astra"}},
            {"group": "香蕉生图", "mapping": {"gpt-image-2": "s1-gpt-image-2"}},
            {"group": "default", "mapping": {"kling-video-v4": "s1-kling-video-v4", "muse-video": "s1-muse-video", "seedance-2.5-pro": "s1-seedance-2.5-pro", "gpt-4o": "s1-gpt-4o"}},
            {"group": "视频音乐", "mapping": {"kling-video-v4": "s1-kling-video-v4"}},
        ]
        bg = {
            "Claude": ("s1-Claude", 0.45),
            "满血Claude": ("s1-满血Claude", 2.7),
            "6.3a": ("s1-6.3a", 0.225),
            "香蕉生图": ("s1-香蕉生图", 0.06),
            "default": ("s1-default", 1.5),
            "视频音乐": ("s1-视频音乐", 1.5),
        }
        bm = {
            "claude-opus-4-7": (
                "s1-claude-opus-4-7",
                {
                    "kind": "tiered_expr",
                    "expr": 'tier("standard", p * 5 + c * 25 + cr * 0.5 + cc * 6.25 + cc1h * 10)',
                    "base_nums": [5.0, 25.0, 0.5, 6.25, 10.0],
                    "multiplies_gr": True,
                },
            ),
            "gpt-6.3-astra": (
                "s1-gpt-6.3-astra",
                {
                    "kind": "tiered_expr",
                    "expr": 'len <= 272000 ? tier("standard", p * 8 + c * 40 + cr * 0.4) : tier("long_context", p * 16 + c * 60 + cr * 0.8)',
                    "base_nums": [8.0, 40.0, 0.4, 16.0, 60.0, 0.8],
                    "multiplies_gr": True,
                },
            ),
            "gpt-image-2": (
                "s1-gpt-image-2",
                {
                    "kind": "model_price",
                    "base_nums": [0.2],
                    "expr": "",
                    "multiplies_gr": True,
                },
            ),
            "kling-video-v4": (
                "s1-kling-video-v4",
                {
                    "kind": "tiered_expr",
                    "expr": 'u("resolution") == "720p" ? tier("720p", u("seconds") * 0.156) : tier("1080p", u("seconds") * 0.221)',
                    "base_nums": [0.156, 0.221],
                    "multiplies_gr": True,
                },
            ),
            "muse-video": (
                "s1-muse-video",
                {
                    "kind": "tiered_expr",
                    "expr": 'tier("video", u("seconds") * 0.01)',
                    "base_nums": [0.01],
                    "multiplies_gr": True,
                },
            ),
            "seedance-2.5-pro": (
                "s1-seedance-2.5-pro",
                {
                    "kind": "tiered_expr",
                    "expr": 'tier("request", u("requests") * 5.2)',
                    "base_nums": [5.2],
                    "multiplies_gr": True,
                },
            ),
            "gpt-4o": (
                "s1-gpt-4o",
                {
                    "kind": "token_ratio",
                    "base_nums": [1.0, 4.0],
                    "expr": "",
                    "multiplies_gr": True,
                },
            ),
        }
        pmap = admin.build_model_pricing_map(u, rows, bg, bm)
        # 1. 跨异价分组（Claude vs 满血Claude）分 2 行展示
        c_items = pmap["claude-opus-4-7"]["items"]
        self.assertEqual(len(c_items), 2)
        self.assertEqual(c_items[0]["upstream_text"], "入 $1.5 / 出 $7.5 /1M")
        self.assertEqual(c_items[0]["local_text"], "入 $2.25 / 出 $11.25 /1M")
        self.assertEqual(c_items[1]["upstream_text"], "入 $9 / 出 $45 /1M")
        self.assertEqual(c_items[1]["local_text"], "入 $13.5 / 出 $67.5 /1M")
        # 2. 长短上下文文本阶梯
        g_item = pmap["gpt-6.3-astra"]["items"][0]
        self.assertEqual(g_item["upstream_text"], "≤272k 入 $1.2 / 出 $6；长 入 $2.4 / 出 $9 /1M")
        self.assertEqual(g_item["local_text"], "≤272k 入 $1.8 / 出 $9；长 入 $3.6 / 出 $13.5 /1M")
        # 3. 单模型专属加价 2.0x：主站实售 0.2 * 0.06 = 0.012，上游还原 0.012 / 2 = 0.006
        img_item = pmap["gpt-image-2"]["items"][0]
        self.assertEqual(img_item["upstream_text"], "$0.006 /次")
        self.assertEqual(img_item["local_text"], "$0.012 /次")
        self.assertEqual(img_item["markup"], "2")
        # 4. 跨同价分组（default & 视频音乐 均为 1.5）合并成 1 行
        k_items = pmap["kling-video-v4"]["items"]
        self.assertEqual(len(k_items), 1)
        self.assertEqual(k_items[0]["groups"], ["default", "视频音乐"])
        self.assertEqual(k_items[0]["upstream_text"], "720p $0.156 · 1080p $0.221 /秒")
        self.assertEqual(k_items[0]["local_text"], "720p $0.234 · 1080p $0.3315 /秒")
        # 5. 按秒与按次视频
        self.assertEqual(pmap["muse-video"]["items"][0]["upstream_text"], "$0.01 /秒")
        self.assertEqual(pmap["muse-video"]["items"][0]["local_text"], "$0.015 /秒")
        self.assertEqual(pmap["seedance-2.5-pro"]["items"][0]["upstream_text"], "$5.2 /次")
        self.assertEqual(pmap["seedance-2.5-pro"]["items"][0]["local_text"], "$7.8 /次")
        # 6. 普通 Token 倍率（1 倍率 = $2 / 1M）
        t_item = pmap["gpt-4o"]["items"][0]
        self.assertEqual(t_item["upstream_text"], "入 $2 / 出 $8 /1M")
        self.assertEqual(t_item["local_text"], "入 $3 / 出 $12 /1M")

    def test_admin_config_toggle_and_backward_compat_config_load(self):
        cfg_file = self.path / "config.json"
        legacy = deepcopy(self.cfg)
        legacy["local_site"].pop("managed_video_plugin", None)
        cfg_file.write_text(json.dumps(legacy), encoding="utf-8")

        loaded = admin.get_full_config(cfg_file)
        self.assertFalse(loaded["config"]["local_site"]["managed_video_plugin"])

        saved = admin.save_full_config(
            cfg_file,
            {
                "revision": loaded["revision"],
                "local_site": {"managed_video_plugin": True},
            },
        )
        self.assertTrue(saved["config"]["local_site"]["managed_video_plugin"])
        ov = admin.overview(cfg_file, self.key, scheduled=False)
        self.assertTrue(ov["managed_video_plugin"])


if __name__ == "__main__":
    unittest.main()
