"""通用多上游视频任务插件（universal-video-relay）自动同步器。"""

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from ..log_buffer import get_logger
from ..security import host
from . import pricing_guard as guard

log = get_logger("autosync.video_plugin")

PLUGIN_KEY = "universal-video-relay"
TEMPLATE_PATH = Path(__file__).parents[2] / "plugins" / "universal-video-relay.js"

_CONFIG_START = "/* __AUTOSYNC_CONFIG_START__ */"
_CONFIG_END = "/* __AUTOSYNC_CONFIG_END__ */"

_RES_COND_RE = re.compile(r'u\(\s*"resolution"\s*\)\s*==\s*"([^"]+)"')
_TIER_NAME_RE = re.compile(r'tier\(\s*"([^"]+)"\s*,')
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_MANAGED_STATE_RE = re.compile(
    r"^\s*const\s+MANAGED_STATE\s*=\s*(\{.*\})\s*;\s*$", re.MULTILINE
)
_PLUGIN_VERSION_LINE_RE = re.compile(
    r'^\s*const\s+PLUGIN_VERSION\s*=\s*"[^"]*"\s*;\s*$', re.MULTILINE
)


def _default_seconds(origin_model: str) -> int:
    low = origin_model.lower()
    if "15s" in low:
        return 15
    if "grok-imagine-video" in low:
        return 8
    if "muse-video" in low:
        return 6
    if "gemini-omni-" in low:
        return 4
    return 5


def _default_resolution(resolutions: list[str]) -> str:
    if "720p" in resolutions:
        return "720p"
    if "1080p" in resolutions:
        return "1080p"
    return resolutions[0]


def _sort_resolutions(values: list[str]) -> list[str]:
    ordered: list[str] = []
    for r in guard.RES_ORDER:
        if r in values and r not in ordered:
            ordered.append(r)
    for r in values:
        if r and r not in ordered:
            ordered.append(r)
    return ordered


def spec_from_expr(origin_model: str, expr: str) -> dict[str, Any] | None:
    """从最终生效的阶梯计费表达式推导通用视频任务插件规格；非任务参数公式返回 None。"""
    if not expr or not guard.is_supported_tiered_expr(expr):
        return None
    if not guard.expr_uses_task_usage(expr):
        return None
    has_res = 'u("resolution")' in expr or bool(_RES_COND_RE.search(expr))
    has_sec = 'u("seconds")' in expr
    has_req = 'u("requests")' in expr
    if has_res and has_sec:
        cond_res = [m.lower() for m in _RES_COND_RE.findall(expr)]
        tier_names = [m.lower() for m in _TIER_NAME_RE.findall(expr)]
        raw_res = list(cond_res)
        if tier_names:
            last_tier = tier_names[-1]
            if last_tier not in raw_res:
                raw_res.append(last_tier)
        resolutions = _sort_resolutions(raw_res)
        if not resolutions:
            return None
        return {
            "billing": "per_second_res",
            "defaultSeconds": _default_seconds(origin_model),
            "resolutions": resolutions,
            "defaultResolution": _default_resolution(resolutions),
        }
    if has_sec:
        return {
            "billing": "per_second",
            "defaultSeconds": _default_seconds(origin_model),
        }
    if has_req:
        return {
            "billing": "per_request",
            "defaultSeconds": _default_seconds(origin_model),
        }
    return None


def parse_managed_state(source: str) -> dict[str, Any]:
    if not isinstance(source, str) or not source:
        return {"upstreams": {}}
    m = _MANAGED_STATE_RE.search(source)
    if not m:
        return {"upstreams": {}}
    try:
        parsed = json.loads(m.group(1))
    except ValueError:
        return {"upstreams": {}}
    if not isinstance(parsed, dict) or not isinstance(parsed.get("upstreams"), dict):
        return {"upstreams": {}}
    clean: dict[str, Any] = {}
    for code, entry in parsed["upstreams"].items():
        if not isinstance(code, str) or not isinstance(entry, dict):
            continue
        h = str(entry.get("host") or "").strip().lower()
        models = entry.get("models")
        if not isinstance(models, dict):
            continue
        clean[code] = {
            "host": h,
            "models": {
                str(mk): dict(mv)
                for mk, mv in models.items()
                if isinstance(mk, str) and mk.strip() and isinstance(mv, dict)
            },
        }
    return {"upstreams": clean}


def merge_managed_state(
    existing_state: dict[str, Any],
    active_upstream_codes: set[str],
    upstream_code: str,
    upstream_host: str,
    upstream_models: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], list[str], dict[str, dict[str, Any]]]:
    """按上游代号合并托管状态，保留其他已启用上游，清理已停用/移除上游，校验跨上游同名冲突。"""
    merged_upstreams: dict[str, Any] = {}
    for code, entry in (existing_state.get("upstreams") or {}).items():
        if code == upstream_code:
            continue
        if code not in active_upstream_codes:
            continue
        if entry.get("models"):
            merged_upstreams[code] = {
                "host": str(entry.get("host") or "").strip().lower(),
                "models": dict(sorted(entry["models"].items())),
            }
    if upstream_models:
        merged_upstreams[upstream_code] = {
            "host": upstream_host.strip().lower(),
            "models": dict(sorted(upstream_models.items())),
        }

    merged_upstreams = dict(sorted(merged_upstreams.items()))
    allowed_hosts_set: set[str] = set()
    model_specs: dict[str, dict[str, Any]] = {}
    model_owners: dict[str, str] = {}
    for code, entry in merged_upstreams.items():
        h = entry.get("host") or ""
        if h:
            allowed_hosts_set.add(h)
        for model_name, spec in entry["models"].items():
            if model_name in model_owners and model_owners[model_name] != code:
                raise ValueError(
                    f"通用视频插件模型名冲突: {model_name} 同时被上游 {model_owners[model_name]} 与 {code} 声明"
                )
            model_owners[model_name] = code
            model_specs[model_name] = spec

    return (
        {"upstreams": merged_upstreams},
        sorted(allowed_hosts_set),
        dict(sorted(model_specs.items())),
    )


def next_version(current_version: str, known_versions: list[str]) -> str:
    candidates: list[tuple[int, int, int]] = []
    for raw in [current_version, *known_versions]:
        if not isinstance(raw, str):
            continue
        m = _VERSION_RE.fullmatch(raw.strip())
        if m:
            candidates.append((int(m.group(1)), int(m.group(2)), int(m.group(3))))
    if not candidates:
        return "1.0.0"
    major, minor, patch = max(candidates)
    return f"{major}.{minor}.{patch + 1}"


def render_plugin_source(
    version: str,
    allowed_hosts: list[str],
    model_specs: dict[str, dict[str, Any]],
    managed_state: dict[str, Any],
    template_path: Path = TEMPLATE_PATH,
) -> str:
    if not _VERSION_RE.fullmatch(version):
        raise ValueError(f"非法插件版本号: {version}")
    template = template_path.read_text(encoding="utf-8")
    start_idx = template.find(_CONFIG_START)
    end_idx = template.find(_CONFIG_END)
    if start_idx == -1 or end_idx == -1 or end_idx <= start_idx:
        raise ValueError("通用视频插件模板缺少配置占位标记")
    config_block = "\n".join(
        [
            _CONFIG_START,
            f"const PLUGIN_VERSION = {json.dumps(version, ensure_ascii=False)};",
            f"const ALLOWED_HOSTS = {json.dumps(allowed_hosts, ensure_ascii=False)};",
            f"const MODEL_SPECS = {json.dumps(model_specs, ensure_ascii=False, indent=2, sort_keys=True)};",
            f"const MANAGED_STATE = {json.dumps(managed_state, ensure_ascii=False, separators=(',', ':'), sort_keys=True)};",
            _CONFIG_END,
        ]
    )
    rendered = (
        template[:start_idx]
        + config_block
        + template[end_idx + len(_CONFIG_END) :]
    )
    return rendered


def normalize_source_for_compare(source: str) -> str:
    normalized = _PLUGIN_VERSION_LINE_RE.sub(
        'const PLUGIN_VERSION = "__VERSION__";',
        source.replace("\r\n", "\n"),
    )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _diff_specs(
    old_specs: dict[str, dict[str, Any]], new_specs: dict[str, dict[str, Any]]
) -> tuple[list[str], list[str], list[str]]:
    old_keys = set(old_specs)
    new_keys = set(new_specs)
    added = sorted(new_keys - old_keys)
    removed = sorted(old_keys - new_keys)
    updated = sorted(
        k for k in (old_keys & new_keys) if old_specs[k] != new_specs[k]
    )
    return added, removed, updated


def sync_video_plugin(
    site: Any,
    cfg: dict[str, Any],
    u: dict[str, Any],
    upstream_models: dict[str, dict[str, Any]],
    *,
    dry: bool = False,
    template_path: Path = TEMPLATE_PATH,
) -> dict[str, Any]:
    """同步更新主站受管通用视频任务插件（先写插件再写定价）。"""
    active_codes = {item["code"] for item in cfg["upstreams"] if item.get("enabled")}
    upstream_code = u["code"]
    upstream_host = host(u["base_url"])

    plugins = site.task_plugins() or []
    existing_entry = next(
        (
            p
            for p in plugins
            if isinstance(p, dict)
            and isinstance(p.get("meta"), dict)
            and p["meta"].get("key") == PLUGIN_KEY
        ),
        None,
    )

    if existing_entry is None:
        existing_state: dict[str, Any] = {"upstreams": {}}
        current_source = ""
        current_version = ""
        current_enabled = False
        old_specs: dict[str, dict[str, Any]] = {}
        old_hosts: list[str] = []
    else:
        detail = site.task_plugin(PLUGIN_KEY)
        current_source = str((detail or {}).get("source") or "")
        current_meta = (detail or {}).get("meta") or existing_entry.get("meta") or {}
        current_version = str(current_meta.get("version") or "")
        current_enabled = bool(existing_entry.get("enabled", False))
        existing_state = parse_managed_state(current_source)
        existing_codes = set(existing_state.get("upstreams") or ())
        _, old_hosts, old_specs = merge_managed_state(
            existing_state, existing_codes, "__readonly__", "", {}
        )
        # 若远端存在历史同名但无 MANAGED_STATE 的版本，至少从 meta 读出旧模型/域名做差异展示
        if not old_specs and isinstance(current_meta.get("models"), list):
            old_specs = {str(m): {} for m in current_meta["models"]}
        if not old_hosts and isinstance(current_meta.get("allowedHosts"), list):
            old_hosts = sorted(str(h) for h in current_meta["allowedHosts"])

    next_state, allowed_hosts, model_specs = merge_managed_state(
        existing_state, active_codes, upstream_code, upstream_host, upstream_models
    )
    added, removed, updated = _diff_specs(old_specs, model_specs)

    base_report = {
        "plugin_key": PLUGIN_KEY,
        "models_count": len(model_specs),
        "hosts": allowed_hosts,
        "added_models": added,
        "removed_models": removed,
        "updated_models": updated,
        "added_hosts": sorted(set(allowed_hosts) - set(old_hosts)),
        "removed_hosts": sorted(set(old_hosts) - set(allowed_hosts)),
        "dry_run": bool(dry),
    }

    if not model_specs:
        return dict(
            base_report,
            action="noop",
            would_write=False,
            version=current_version or "",
            enabled=current_enabled,
        )

    if existing_entry is None:
        target_version = "1.0.0"
        source = render_plugin_source(
            target_version, allowed_hosts, model_specs, next_state, template_path
        )
        if dry:
            return dict(
                base_report,
                action="create",
                would_write=True,
                version=target_version,
                enabled=True,
            )
        site.put_task_plugin(source)
        _ensure_enabled_and_verify(site, target_version, allowed_hosts, model_specs)
        log.info(
            "[%s] 已创建并激活通用视频任务插件 %s v%s（托管 %d 个视频模型，%d 个域名）",
            upstream_code,
            PLUGIN_KEY,
            target_version,
            len(model_specs),
            len(allowed_hosts),
        )
        return dict(
            base_report,
            action="create",
            would_write=True,
            version=target_version,
            enabled=True,
        )

    probe_source = render_plugin_source(
        current_version if _VERSION_RE.fullmatch(current_version) else "1.0.0",
        allowed_hosts,
        model_specs,
        next_state,
        template_path,
    )
    same_source = normalize_source_for_compare(
        probe_source
    ) == normalize_source_for_compare(current_source)

    if same_source and current_enabled:
        return dict(
            base_report,
            action="unchanged",
            would_write=False,
            version=current_version,
            enabled=True,
        )

    if same_source and not current_enabled:
        if dry:
            return dict(
                base_report,
                action="enable",
                would_write=True,
                version=current_version,
                enabled=True,
            )
        site.set_task_plugin_status(PLUGIN_KEY, True)
        _verify_plugin_active(site, current_version, allowed_hosts, model_specs)
        log.info("[%s] 已重新启用通用视频任务插件 %s v%s", upstream_code, PLUGIN_KEY, current_version)
        return dict(
            base_report,
            action="enable",
            would_write=True,
            version=current_version,
            enabled=True,
        )

    versions_data = site.task_plugin_versions(PLUGIN_KEY) or []
    known_versions = [
        str(v.get("version") or "")
        for v in versions_data
        if isinstance(v, dict) and v.get("version")
    ]
    target_version = next_version(current_version, known_versions)
    source = render_plugin_source(
        target_version, allowed_hosts, model_specs, next_state, template_path
    )
    if dry:
        return dict(
            base_report,
            action="update",
            would_write=True,
            version=target_version,
            enabled=True,
        )

    site.put_task_plugin(source)
    site.activate_task_plugin(PLUGIN_KEY, target_version)
    if not current_enabled:
        site.set_task_plugin_status(PLUGIN_KEY, True)
    _ensure_enabled_and_verify(site, target_version, allowed_hosts, model_specs)
    log.info(
        "[%s] 已热更新通用视频任务插件 %s %s -> v%s（+%d / -%d / ~%d，共 %d 个视频模型）",
        upstream_code,
        PLUGIN_KEY,
        current_version or "none",
        target_version,
        len(added),
        len(removed),
        len(updated),
        len(model_specs),
    )
    return dict(
        base_report,
        action="update",
        would_write=True,
        version=target_version,
        enabled=True,
    )


def _ensure_enabled_and_verify(
    site: Any,
    expected_version: str,
    expected_hosts: list[str],
    expected_specs: dict[str, dict[str, Any]],
) -> None:
    plugins = site.task_plugins() or []
    entry = next(
        (
            p
            for p in plugins
            if isinstance(p, dict)
            and isinstance(p.get("meta"), dict)
            and p["meta"].get("key") == PLUGIN_KEY
        ),
        None,
    )
    if not entry:
        raise ValueError("通用视频插件写入后回读缺失")
    if not entry.get("enabled", False):
        site.set_task_plugin_status(PLUGIN_KEY, True)
    _verify_plugin_active(site, expected_version, expected_hosts, expected_specs)


def _verify_plugin_active(
    site: Any,
    expected_version: str,
    expected_hosts: list[str],
    expected_specs: dict[str, dict[str, Any]],
) -> None:
    detail = site.task_plugin(PLUGIN_KEY) or {}
    meta = detail.get("meta") or {}
    if meta.get("key") != PLUGIN_KEY:
        raise ValueError("通用视频插件回读标识不符")
    if expected_version and meta.get("version") != expected_version:
        raise ValueError("通用视频插件回读版本号不符")
    if set(meta.get("models") or []) != set(expected_specs):
        raise ValueError("通用视频插件回读模型列表不符")
    if set(meta.get("allowedHosts") or []) != set(expected_hosts):
        raise ValueError("通用视频插件回读域名白名单不符")
    plugins = site.task_plugins() or []
    entry = next(
        (
            p
            for p in plugins
            if isinstance(p, dict)
            and isinstance(p.get("meta"), dict)
            and p["meta"].get("key") == PLUGIN_KEY
        ),
        None,
    )
    if not entry or not entry.get("enabled", False):
        raise ValueError("通用视频插件未处于启用状态")
