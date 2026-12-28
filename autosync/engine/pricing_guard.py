import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

# 允许的上游模型名字符集（禁止逗号、引号、尖括号、空白、控制字符）
MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,127}$")

# 外部 HTTP 安全限制


WEBHOOK_ALLOWED_HOSTS: dict[str, set[str]] = {
    "telegram": {"api.telegram.org"},
    "feishu": {"open.feishu.cn", "open.larksuite.com"},
    "dingtalk": {"oapi.dingtalk.com"},
    "wecom": {"qyapi.weixin.qq.com"},
}

REQUIRED_LOCAL_OPTIONS = (
    "GroupRatio",
    "ModelPrice",
    "ModelRatio",
    "CompletionRatio",
    "billing_setting.billing_mode",
    "billing_setting.billing_expr",
)

# 受管分组名禁止逗号和控制字符（保留内部空格，如 "image2 1k"）
GROUP_NAME_INVALID_RE = re.compile(r"[,\r\n\t\x00-\x1f\x7f]")


def is_valid_model_name(name: str) -> bool:
    return bool(name and MODEL_NAME_RE.fullmatch(name))


def is_valid_group_name(name: str) -> bool:
    if not isinstance(name, str):
        return False
    s = name.strip()
    return bool(s) and len(s) <= 128 and not GROUP_NAME_INVALID_RE.search(s)


def to_decimal(val: Any) -> Decimal:
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError(f"非有限数值: {val}")
        return val
    if isinstance(val, bool):
        raise TypeError(f"布尔值不是有效数字: {val!r}")
    d = Decimal(str(val))
    if not d.is_finite():
        raise ValueError(f"非有限数值: {val}")
    return d


def fmt_num(val: Any, decimals: int = 6) -> str:
    """精确格式化浮点数/Decimal，避免 0.045000000000000005 这种二进制浮点尾巴"""
    d = to_decimal(val).quantize(Decimal("1." + "0" * decimals), rounding=ROUND_HALF_UP)
    s = format(d, "f").rstrip("0").rstrip(".")
    return s or "0"


def round_num(val: Any, decimals: int = 6) -> float:
    return float(fmt_num(val, decimals))


def is_valid_positive_number(val: Any) -> bool:
    if isinstance(val, bool):
        return False
    try:
        d = to_decimal(val)
        return d > 0
    except (ArithmeticError, TypeError, ValueError):
        return False


def is_valid_non_negative_number(val: Any) -> bool:
    if isinstance(val, bool):
        return False
    try:
        d = to_decimal(val)
        return d >= 0
    except (ArithmeticError, TypeError, ValueError):
        return False


RES_ORDER = ["360p", "480p", "540p", "720p", "768p", "1080p", "2k", "4k"]

AUDIO_NAME_PATTERNS = (
    "tts",
    "voice",
    "lyria",
    "suno",
    "music",
    "whisper",
    "speech",
    "audio",
)
VIDEO_NAME_PATTERNS = (
    "video",
    "seedance",
    "sd2.5-op",
    "kling",
    "happywan",
    "wan-",
    "vidu",
    "sora",
    "veo",
    "runway",
    "luma",
    "pika",
    "hailuo",
    "minimax-h",
    "pixverse",
    "jimeng",
    "cogvideo",
    "gemini-omni-",
)
IMAGE_NAME_PATTERNS = (
    "gpt-image",
    "muse-image",
    "imagen",
    "flux",
    "midjourney",
    "mj-",
    "dall-e",
    "banana",
    "kolors",
    "ideogram",
    "recraft",
    "seedream",
    "grok-imagine-image",
    "-image",
    "image-",
)


def classify_model_modality(
    model_name: str,
    api_item: dict[str, Any] | None,
    doc_item: dict[str, Any] | None = None,
    local_groups: list[str] | None = None,
    overrides: dict[str, str] | None = None,
) -> str:
    """
    将模型识别为 'image' | 'audio' | 'video' | 'text' | 'unknown'。
    优先级：显式配置覆盖 > 本地已有模态分组 > 模型名特征。
    """
    if overrides and model_name in overrides:
        return overrides[model_name].lower()

    if local_groups:
        for g in ("audio", "video", "image"):
            if g in local_groups:
                return g

    if doc_item and doc_item.get("category") in ("video", "audio", "image", "text"):
        return doc_item["category"]

    low = model_name.lower()

    if "video" not in low and any(p in low for p in AUDIO_NAME_PATTERNS):
        return "audio"

    if any(p in low for p in VIDEO_NAME_PATTERNS):
        return "video"

    if any(p in low for p in IMAGE_NAME_PATTERNS):
        return "image"

    return "unknown"


def build_video_res_expr(tiers: dict[str, float], factor: Decimal) -> str:
    ordered = [r for r in RES_ORDER if r in tiers]
    for r in tiers:
        if r not in ordered:
            ordered.append(r)
    parts = []
    for idx, res in enumerate(ordered):
        p = fmt_num(to_decimal(tiers[res]) * factor)
        if idx < len(ordered) - 1:
            parts.append(
                f'u("resolution") == "{res}" ? tier("{res}", u("seconds") * {p}) : '
            )
        else:
            parts.append(f'tier("{res}", u("seconds") * {p})')
    return "".join(parts)


def build_video_sec_expr(price: float, factor: Decimal) -> str:
    return f'tier("video", u("seconds") * {fmt_num(to_decimal(price) * factor)})'


def build_video_req_expr(
    price: float, factor: Decimal, *, use_task_usage: bool = False
) -> str:
    val = fmt_num(to_decimal(price) * factor)
    if use_task_usage:
        return f'tier("request", u("requests") * {val})'
    return f'tier("request", fixed({val}))'


def build_audio_req_expr(price: float, factor: Decimal) -> str:
    return f'tier("request", fixed({fmt_num(to_decimal(price) * factor)}))'


def normalize_expr_for_compare(expr: str) -> str:
    if not expr:
        return ""
    return re.sub(
        r"\b([0-9]+(?:\.[0-9]+)?)\b", lambda m: fmt_num(float(m.group(1))), expr.strip()
    )


def expr_shape(expr: str) -> str:
    """提取计费表达式的结构（分辨率档位、计费单位 seconds/requests/fixed），忽略具体数值"""
    if not expr:
        return ""
    compact = re.sub(r"\s+", "", expr)
    return re.sub(r"(\*|fixed\()[0-9]+(?:\.[0-9]+)?", r"\1N", compact)


# 严格支持的阶梯计费表达式完整模板（拒绝局部匹配或未知表达式）
_TIER_NUM_PAT = r"[0-9]+(?:\.[0-9]+)?"
_TIER_BRANCH_PAT = rf'tier\("[^"]+",\s*(?:fixed\({_TIER_NUM_PAT}\)|u\("(?:seconds|requests)"\)\s*\*\s*{_TIER_NUM_PAT})\)'
_SUPPORTED_TIERED_EXPR_RE = re.compile(
    rf'^(?:u\("resolution"\)\s*==\s*"[^"]+"\s*\?\s*{_TIER_BRANCH_PAT}\s*:\s*)*{_TIER_BRANCH_PAT}$'
)


_CHAT_TIER_NUM = r"[0-9]{1,6}(?:\.[0-9]{1,6})?"
_CHAT_TIER_FIELD_SETS = (
    ("p", "c"),
    ("p", "c", "cr"),
    ("p", "c", "cr", "cc"),
    ("p", "c", "cr", "cc", "cc1h"),
    ("p", "c", "cr", "cc", "cc12h"),
    ("p", "c", "cr", "cc", "cc1h", "cc12h"),
)


def chat_tier(expr: str) -> bool:
    # 仅允许实际核验过的单档或两档线性文本 Token 计价公式，绝不执行或放行陌生表达式。
    if not isinstance(expr, str):
        return False
    s = expr.strip()
    if not s:
        return False
    cond = r"(?:len (?:<=|<) [0-9]{4,8}|\(len (?:<=|<) [0-9]{4,8}\))"
    for fields in _CHAT_TIER_FIELD_SETS:
        terms = r" \+ ".join(v + r" \* " + _CHAT_TIER_NUM for v in fields)
        if re.fullmatch(r'tier\("(?:base|standard)", ' + terms + r"\)", s):
            return True
        if re.fullmatch(
            cond
            + r' \? tier\("(?:base|standard|short_context)", '
            + terms
            + r'\) : tier\("long_context", '
            + terms
            + r"\)",
            s,
        ):
            return True
    return False


_TASK_USAGE_EXPR_RE = re.compile(r'\bu\(\s*"[^"]+"\s*\)')


def expr_uses_task_usage(expr: str) -> bool:
    """判断阶梯计费表达式是否引用了 New API 任务插件参数 u(...)。"""
    return bool(expr and _TASK_USAGE_EXPR_RE.search(expr))


def is_equivalent_video_req_migration(old_expr: str, new_expr: str) -> bool:
    """判断表达式变化是否为按次视频在 fixed(...) 与 u("requests")*... 之间的等价形态迁移。"""
    pair = {expr_shape(old_expr), expr_shape(new_expr)}
    return pair == {'tier("request",fixed(N))', 'tier("request",u("requests")*N)'}


_UPSTREAM_VIDEO_RES_COND_RE = re.compile(
    r'u\(\s*"resolution"\s*\)\s*==\s*"([^"]+)"\s*\?\s*tier\(\s*"([^"]+)"\s*,\s*u\(\s*"seconds"\s*\)\s*\*\s*([0-9]+(?:\.[0-9]+)?)\s*\)\s*:\s*'
)
_UPSTREAM_VIDEO_SEC_TIER_RE = re.compile(
    r'^tier\(\s*"([^"]+)"\s*,\s*u\(\s*"seconds"\s*\)\s*\*\s*([0-9]+(?:\.[0-9]+)?)\s*\)$'
)
_UPSTREAM_VIDEO_REQ_TIER_RE = re.compile(
    r'^tier\(\s*"[^"]+"\s*,\s*(?:u\(\s*"(?:count|requests)"\s*\)\s*\*\s*([0-9]+(?:\.[0-9]+)?)|fixed\(\s*([0-9]+(?:\.[0-9]+)?)\s*\))\s*\)$'
)
_UPSTREAM_AUDIO_FIXED_EXPR_RE = re.compile(
    r'^(?:tier\(\s*"[^"]+"\s*,\s*(?:fixed\(\s*([0-9]+(?:\.[0-9]+)?)\s*\)|u\(\s*"(?:count|requests)"\s*\)\s*\*\s*([0-9]+(?:\.[0-9]+)?))\s*\)|fixed\(\s*([0-9]+(?:\.[0-9]+)?)\s*\))$'
)


def parse_upstream_audio_expr(expr: str) -> float | None:
    """严格白名单解析上游 /api/pricing 返回的固定按次音频/音乐 tiered_expr，拒绝按秒/多档/陌生公式。"""
    if not isinstance(expr, str):
        return None
    s = expr.strip()
    if not s:
        return None
    m = _UPSTREAM_AUDIO_FIXED_EXPR_RE.fullmatch(s)
    if not m:
        return None
    val = float(m.group(1) or m.group(2) or m.group(3))
    if not is_valid_positive_number(val):
        return None
    return val


def parse_upstream_video_expr(expr: str) -> dict[str, Any] | None:
    """严格白名单解析上游 /api/pricing 返回的视频 tiered_expr，拒绝陌生公式。"""
    if not isinstance(expr, str):
        return None
    s = expr.strip()
    if not s:
        return None
    m_sec = _UPSTREAM_VIDEO_SEC_TIER_RE.fullmatch(s)
    if m_sec:
        val = float(m_sec.group(2))
        if not is_valid_positive_number(val):
            return None
        return {"billing": "per_second", "price": val}
    m_req = _UPSTREAM_VIDEO_REQ_TIER_RE.fullmatch(s)
    if m_req:
        val = float(m_req.group(1) or m_req.group(2))
        if not is_valid_positive_number(val):
            return None
        return {"billing": "per_request", "price": val}
    pos = 0
    tiers: dict[str, float] = {}
    while True:
        m_cond = _UPSTREAM_VIDEO_RES_COND_RE.match(s, pos)
        if not m_cond:
            break
        res = m_cond.group(1).strip().lower()
        val = float(m_cond.group(3))
        if not res or not is_valid_positive_number(val):
            return None
        tiers[res] = val
        pos = m_cond.end()
    if tiers:
        m_tail = _UPSTREAM_VIDEO_SEC_TIER_RE.fullmatch(s[pos:].strip())
        if not m_tail:
            return None
        tail_res = m_tail.group(1).strip().lower()
        tail_val = float(m_tail.group(2))
        if not tail_res or not is_valid_positive_number(tail_val):
            return None
        tiers[tail_res] = tail_val
        return {"billing": "per_second_res", "tiers": tiers}
    return None


def is_supported_tiered_expr(expr: str) -> bool:
    return bool(
        expr and (_SUPPORTED_TIERED_EXPR_RE.fullmatch(expr.strip()) or chat_tier(expr))
    )


def extract_numbers_from_expr(expr: str) -> list[float]:
    if not is_supported_tiered_expr(expr):
        return []
    return [
        float(x) for x in re.findall(r"(?:\*\s*|fixed\()([0-9]+(?:\.[0-9]+)?)", expr)
    ]


def exceeds_circuit_breaker(
    old_vals: list[Any],
    new_vals: list[Any],
    max_ratio: float,
    enabled: bool = True,
) -> bool:
    """
    Fail-Closed 熔断（精确 Decimal 比较，避免浮点舍入误差）：
      - 新价含任意非正数/NaN/Inf -> 拦截
      - 熔断开启但 max_ratio 非法/<=0 -> 拦截
      - 有旧价且档位数量变化 -> 拦截
      - 任一档位涨跌超过 max_ratio 或旧价 <= 0 -> 拦截
    """
    if not new_vals or any(not is_valid_positive_number(n) for n in new_vals):
        return True
    if not enabled:
        return False
    if not is_valid_positive_number(max_ratio):
        return True
    if not old_vals:
        return False
    if len(old_vals) != len(new_vals):
        return True
    mr = to_decimal(max_ratio)
    for o_raw, n_raw in zip(old_vals, new_vals):
        if not is_valid_positive_number(o_raw):
            return True
        o = to_decimal(o_raw)
        n = to_decimal(n_raw)
        if n > o * mr or o > n * mr:
            return True
    return False


# 文档价与上游实时 /api/pricing 交叉互验的最大允许价差倍数（>= 此倍数直接单模型拦截并告警）
DOC_API_MAX_DIFF_RATIO = Decimal("3")


def _doc_api_ratio_exceeded(
    a: Any, b: Any, max_ratio: Decimal = DOC_API_MAX_DIFF_RATIO
) -> bool:
    da, db = to_decimal(a), to_decimal(b)
    if da <= 0 or db <= 0:
        return True
    return da >= db * max_ratio or db >= da * max_ratio


def below_min_floor(vals: list[Any], floor: float) -> bool:
    if not is_valid_positive_number(floor):
        return False
    fl = to_decimal(floor)
    return any((not is_valid_positive_number(v)) or to_decimal(v) < fl for v in vals)


def _floor_key(modality: str, kind: str | None) -> str:
    if kind == "token_ratio":
        return "text_ratio"
    if modality in ("image", "audio", "video"):
        return modality
    return "image"


def _current_billing_info(
    model_name: str,
    cur_model_price: dict[str, float],
    cur_model_ratio: dict[str, float],
    cur_comp_ratio: dict[str, float],
    cur_billing_mode: dict[str, str],
    cur_billing_expr: dict[str, str],
    tiered_expr_multiplies_group_ratio: bool,
) -> dict[str, Any]:
    """
    按 New API v1.0.0-rc.53 实际计费优先级读取当前有效计费：
      1. billing_mode == 'tiered_expr'
      2. ModelPrice（显式 0 也属于有效键，不可忽略）
      3. ModelRatio + CompletionRatio（显式 0 也属于有效键）
    """
    if cur_billing_mode.get(model_name) == "tiered_expr":
        expr = cur_billing_expr.get(model_name, "")
        return {
            "kind": "tiered_expr",
            "nums": extract_numbers_from_expr(expr),
            "expr": expr,
            "multiplies_gr": bool(tiered_expr_multiplies_group_ratio),
        }
    if model_name in cur_model_price:
        return {
            "kind": "model_price",
            "nums": [float(cur_model_price[model_name])],
            "expr": "",
            "multiplies_gr": True,
        }
    if model_name in cur_model_ratio:
        cr = float(cur_comp_ratio[model_name]) if model_name in cur_comp_ratio else 1.0
        return {
            "kind": "token_ratio",
            "nums": [float(cur_model_ratio[model_name]), cr],
            "expr": "",
            "multiplies_gr": True,
        }
    return {
        "kind": None,
        "nums": [],
        "expr": "",
        "multiplies_gr": True,
    }


def effective_price_vector_dec(
    kind: str | None,
    base_nums: list[Any],
    group_ratio: Any,
    multiplies_gr: bool,
) -> list[Decimal]:
    """
    计算精确 Decimal 最终实售价校验向量（不提前舍入，避免 0.00499968 被误进位成 0.005 绕过底价）：
      - token_ratio([R, C]) -> [输入实价 R*G, 输出实价 R*G*C]
      - model_price([P])    -> [P*G]
      - tiered_expr(vals)   -> [v*G ...]（当 multiplies_gr=True）或 vals（当 False）
    """
    if not base_nums or kind is None:
        return []
    if kind == "token_ratio":
        if len(base_nums) < 2:
            return []
        r_d = to_decimal(base_nums[0])
        c_d = to_decimal(base_nums[1])
        g_d = to_decimal(group_ratio)
        return [r_d * g_d, r_d * g_d * c_d]
    if kind == "model_price":
        return [to_decimal(base_nums[0]) * to_decimal(group_ratio)]
    if kind == "tiered_expr":
        if multiplies_gr:
            g_d = to_decimal(group_ratio)
            return [to_decimal(v) * g_d for v in base_nums]
        return [to_decimal(v) for v in base_nums]
    return []


def effective_price_vector(
    kind: str | None,
    base_nums: list[Any],
    group_ratio: Any,
    multiplies_gr: bool,
) -> list[float]:
    return [
        round_num(d, 6)
        for d in effective_price_vector_dec(kind, base_nums, group_ratio, multiplies_gr)
    ]


def resolve_model_mirror_base(
    model_name: str,
    modality: str,
    managed_groups: list[str],
    group_mapping: dict[str, str],
    default_markup: float,
    group_markups: dict[str, float],
    model_markups: dict[str, float],
    kr_api: dict[str, Any],
    kr_doc: dict[str, dict[str, Any]],
    cur_info: dict[str, Any],
    tiered_expr_multiplies_group_ratio: bool,
    locked_models: set[str],
    has_candidate_add: bool = False,
    use_task_usage_for_video_req: bool = False,
) -> dict[str, Any]:
    """
    纯镜像模式单模型底价计算（每模型每轮只计算一次）：
      - 普通模型：直接镜像上游底价（alpha = 1）
      - 单模型专属加价 model_markups[m]：按 alpha = M_model / M_group 折算进底价；
        若该模型跨多个 group_markups 不同的受管分组，Fail-Closed 拦截冲突
      - 上游若返回 billing_mode == 'tiered_expr'，拒绝用普通 ModelPrice/ModelRatio 镜像
      - 视频/音频 tiered_expr：
        * tiered_expr_multiplies_group_ratio=True（New API rc.53 行为）：写入底价（× alpha），由 GroupRatio 乘算加价
        * tiered_expr_multiplies_group_ratio=False：将组加价/专属加价写入表达式（跨不同加价组则拦截）
    """
    warns: list[str] = []

    if model_name in locked_models:
        return {
            "ok": not has_candidate_add,
            "status": "locked",
            "kind": cur_info["kind"],
            "payload": None,
            "base_nums": list(cur_info["nums"]),
            "expr": cur_info["expr"],
            "multiplies_gr": cur_info["multiplies_gr"],
            "changed": False,
            "reason": "模型在 locked_models 锁定列表内，禁止自动改价或自动上架",
            "warnings": warns,
        }

    g_markups_map = {
        dg: to_decimal(group_markups.get(dg, default_markup)) for dg in managed_groups
    }
    distinct_markups = (
        set(g_markups_map.values()) if g_markups_map else {to_decimal(default_markup)}
    )

    if model_name in model_markups:
        if len(distinct_markups) > 1:
            detail = ", ".join(
                f"{dg}({fmt_num(mv)}x)" for dg, mv in sorted(g_markups_map.items())
            )
            return {
                "ok": False,
                "status": "conflict",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": True,
                "changed": False,
                "reason": (
                    f"模型同时归属多个加价倍数不同的受管分组 [{detail}]，"
                    f"无法用单一底价满足 model_markups[{model_name}]={model_markups[model_name]}"
                ),
                "warnings": warns,
            }
        m_group_dec = next(iter(distinct_markups))
        m_model_dec = to_decimal(model_markups[model_name])
        if m_model_dec <= 0 or m_group_dec <= 0:
            return {
                "ok": False,
                "status": "unresolvable",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": True,
                "changed": False,
                "reason": f"加价倍数无效 (model={m_model_dec}, group={m_group_dec})",
                "warnings": warns,
            }
        alpha = m_model_dec / m_group_dec
    else:
        alpha = Decimal(1)

    doc_item = kr_doc.get(model_name)
    api_item = kr_api["models"].get(model_name)
    cur_kind = cur_info["kind"]
    cur_expr = cur_info["expr"]

    mapped_kgs = [group_mapping[dg] for dg in managed_groups if dg in group_mapping]
    doc_default_gr_raw = kr_api["group_ratio"].get("default")
    doc_default_gr_valid = is_valid_positive_number(doc_default_gr_raw)
    doc_default_gr = to_decimal(doc_default_gr_raw) if doc_default_gr_valid else None

    def _check_api_group_membership() -> str | None:
        """核验模型确实在映射的上游分组 enable_groups 内（防止来源组已下架却误用其他组底价）"""
        if not api_item or not mapped_kgs:
            return None
        api_egs = set(api_item.get("enable_groups") or [])
        missing_kgs = sorted({kg for kg in mapped_kgs if kg not in api_egs})
        if missing_kgs:
            return f"上游来源分组 {missing_kgs} 的可用列表不含该模型（实际可用: {sorted(api_egs)}）"
        return None

    if (
        api_item
        and api_item.get("billing_mode") == "tiered_expr"
        and api_item["quota_type"] == 0
        and modality in ("text", "unknown")
        and cur_kind in (None, "tiered_expr")
        and mapped_kgs
        and not _check_api_group_membership()
        and tiered_expr_multiplies_group_ratio
        and alpha == 1
        and chat_tier(api_item.get("billing_expr", ""))
    ):
        expr = api_item["billing_expr"].strip()
        nums = extract_numbers_from_expr(expr)
        if all(is_valid_positive_number(n) for n in nums):
            return {
                "kind": "tiered_expr",
                "payload": expr,
                "expr": expr,
                "ok": True,
                "base_nums": nums,
                "status": "verified_chat",
                "changed": expr != cur_expr,
                "multiplies_gr": True,
                "warnings": [],
            }

    # ---- 1. 视频模型（tiered_expr：采信上游实时 /api/pricing） ----
    if modality == "video":
        if not api_item:
            return {
                "ok": False,
                "status": "unresolvable",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": tiered_expr_multiplies_group_ratio,
                "changed": False,
                "reason": "视频模型在上游实时接口中不存在，暂停自动改价",
                "warnings": warns,
            }
        mem_err = _check_api_group_membership()
        if mem_err:
            return {
                "ok": False,
                "status": "unresolvable",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": tiered_expr_multiplies_group_ratio,
                "changed": False,
                "reason": mem_err,
                "warnings": warns,
            }

        api_video = (
            parse_upstream_video_expr(api_item.get("billing_expr", ""))
            if api_item.get("billing_mode") == "tiered_expr"
            else None
        )
        doc_video = (
            doc_item
            if (
                doc_item
                and doc_item.get("category") == "video"
                and doc_item.get("billing")
                in ("per_second_res", "per_second", "per_request")
            )
            else None
        )

        if api_video is None and doc_video is None:
            return {
                "ok": False,
                "status": "unresolvable",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": tiered_expr_multiplies_group_ratio,
                "changed": False,
                "reason": "上游实时接口未返回受支持的视频阶梯计费表达式，且未导入文档价，需人工核实计费方式",
                "warnings": warns,
            }

        if tiered_expr_multiplies_group_ratio:
            factor = alpha
        else:
            eff_factors: set[Decimal] = set()
            for dg in managed_groups:
                kg = group_mapping.get(dg)
                kr_gr = kr_api["group_ratio"].get(kg) if kg else None
                if not is_valid_positive_number(kr_gr):
                    return {
                        "ok": False,
                        "status": "conflict",
                        "kind": None,
                        "payload": None,
                        "base_nums": [],
                        "expr": "",
                        "multiplies_gr": False,
                        "changed": False,
                        "reason": f"上游来源分组 [{kg}] 倍率无效 ({kr_gr})，无法计算固定倍率表达式",
                        "warnings": warns,
                    }
                mk = (
                    to_decimal(model_markups[model_name])
                    if model_name in model_markups
                    else g_markups_map[dg]
                )
                eff_factors.add(to_decimal(kr_gr) * mk)
            if len(eff_factors) != 1:
                return {
                    "ok": False,
                    "status": "conflict",
                    "kind": None,
                    "payload": None,
                    "base_nums": [],
                    "expr": "",
                    "multiplies_gr": False,
                    "changed": False,
                    "reason": "tiered_expr 不乘分组倍率模式下，同一模型不能跨有效倍率不同的受管分组",
                    "warnings": warns,
                }
            factor = next(iter(eff_factors))

        if api_video is not None:
            billing = api_video["billing"]
            tiers = dict(api_video.get("tiers") or {})
            price = api_video.get("price")
            if doc_video is not None:
                doc_billing = doc_video["billing"]
                if doc_billing != billing:
                    return {
                        "ok": False,
                        "status": "conflict",
                        "kind": None,
                        "payload": None,
                        "base_nums": [],
                        "expr": "",
                        "multiplies_gr": tiered_expr_multiplies_group_ratio,
                        "changed": False,
                        "reason": (
                            f"{model_name}: 文档计费形态({doc_billing})与上游实时接口({billing})不一致，"
                            "已单模型拦截防错价"
                        ),
                        "warnings": warns,
                    }
                if billing == "per_second_res":
                    for r_k, r_v in (doc_video.get("tiers") or {}).items():
                        if r_k in tiers and is_valid_positive_number(r_v):
                            if _doc_api_ratio_exceeded(tiers[r_k], r_v):
                                return {
                                    "ok": False,
                                    "status": "conflict",
                                    "kind": None,
                                    "payload": None,
                                    "base_nums": [],
                                    "expr": "",
                                    "multiplies_gr": tiered_expr_multiplies_group_ratio,
                                    "changed": False,
                                    "reason": (
                                        f"{model_name}[{r_k}]: 文档底价({fmt_num(r_v)})与上游实时接口({fmt_num(tiers[r_k])})"
                                        f"价差达到 {DOC_API_MAX_DIFF_RATIO} 倍以上，已拦截核查（请确认换算系数或口径）"
                                    ),
                                    "warnings": warns,
                                }
                            if float(r_v) > tiers[r_k] + 1e-12:
                                warns.append(
                                    f"{model_name}[{r_k}]: 文档底价 {fmt_num(r_v)} 高于实时接口 {fmt_num(tiers[r_k])}，按高价防倒挂"
                                )
                                tiers[r_k] = float(r_v)
                elif billing in ("per_second", "per_request") and is_valid_positive_number(
                    doc_video.get("price")
                ):
                    if _doc_api_ratio_exceeded(price, doc_video["price"]):
                        return {
                            "ok": False,
                            "status": "conflict",
                            "kind": None,
                            "payload": None,
                            "base_nums": [],
                            "expr": "",
                            "multiplies_gr": tiered_expr_multiplies_group_ratio,
                            "changed": False,
                            "reason": (
                                f"{model_name}: 文档底价({fmt_num(doc_video['price'])})与上游实时接口({fmt_num(price)})"
                                f"价差达到 {DOC_API_MAX_DIFF_RATIO} 倍以上，已拦截核查（请确认换算系数或口径）"
                            ),
                            "warnings": warns,
                        }
                    if float(doc_video["price"]) > float(price) + 1e-12:
                        warns.append(
                            f"{model_name}: 文档底价 {fmt_num(doc_video['price'])} 高于实时接口 {fmt_num(price)}，按高价防倒挂"
                        )
                        price = float(doc_video["price"])
        else:
            billing = doc_video["billing"]
            tiers = dict(doc_video.get("tiers") or {})
            price = doc_video.get("price")

        if billing == "per_second_res":
            target_expr = build_video_res_expr(tiers, factor)
        elif billing == "per_second":
            target_expr = build_video_sec_expr(price, factor)
        else:
            target_expr = build_video_req_expr(
                price,
                factor,
                use_task_usage=use_task_usage_for_video_req,
            )

        nums = extract_numbers_from_expr(target_expr)
        if not nums or not all(is_valid_positive_number(n) for n in nums):
            return {
                "ok": False,
                "status": "unresolvable",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": tiered_expr_multiplies_group_ratio,
                "changed": False,
                "reason": f"生成的视频表达式无效: {target_expr}",
                "warnings": warns,
            }
        changed = not (
            cur_kind == "tiered_expr"
            and normalize_expr_for_compare(cur_expr)
            == normalize_expr_for_compare(target_expr)
        )
        return {
            "ok": True,
            "status": "changed" if changed else "unchanged",
            "kind": "tiered_expr",
            "payload": target_expr,
            "base_nums": nums,
            "expr": target_expr,
            "multiplies_gr": tiered_expr_multiplies_group_ratio,
            "changed": changed,
            "reason": "",
            "warnings": warns,
            "tag": "视频",
        }

    # ---- 2. 音频 / TTS / 音乐模型（采信上游实时 /api/pricing） ----
    if modality == "audio" or ("audio" in managed_groups):
        if not api_item:
            return {
                "ok": False,
                "status": "unresolvable",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": tiered_expr_multiplies_group_ratio,
                "changed": False,
                "reason": "音频模型在上游实时接口中不存在，暂停自动改价",
                "warnings": warns,
            }
        mem_err = _check_api_group_membership()
        if mem_err:
            return {
                "ok": False,
                "status": "unresolvable",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": tiered_expr_multiplies_group_ratio,
                "changed": False,
                "reason": mem_err,
                "warnings": warns,
            }
        doc_audio_price = (
            float(doc_item["price"])
            if (
                doc_item
                and doc_item.get("category") == "audio"
                and doc_item.get("billing") == "per_request"
                and is_valid_positive_number(doc_item.get("price"))
            )
            else None
        )
        if api_item.get("billing_mode") == "tiered_expr":
            api_base_price = parse_upstream_audio_expr(api_item.get("billing_expr", ""))
            if api_base_price is None:
                return {
                    "ok": False,
                    "status": "conflict",
                    "kind": None,
                    "payload": None,
                    "base_nums": [],
                    "expr": "",
                    "multiplies_gr": tiered_expr_multiplies_group_ratio,
                    "changed": False,
                    "reason": "上游音频模型使用不受支持的 tiered_expr（仅支持固定按次表达式），需人工核实计费方式",
                    "warnings": warns,
                }
        else:
            api_base_price = (
                api_item["model_price"]
                if (
                    api_item["quota_type"] == 1
                    and is_valid_positive_number(api_item.get("model_price"))
                )
                else None
            )
        if (
            doc_item
            and doc_item.get("category") == "audio"
            and doc_item.get("billing")
            and doc_item.get("billing") != "per_request"
        ):
            return {
                "ok": False,
                "status": "conflict",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": tiered_expr_multiplies_group_ratio,
                "changed": False,
                "reason": f"{model_name}: 文档计费形态({doc_item.get('billing')})与按次音频口径不一致，已单模型拦截",
                "warnings": warns,
            }
        if api_base_price is not None and doc_audio_price is not None:
            if _doc_api_ratio_exceeded(api_base_price, doc_audio_price):
                return {
                    "ok": False,
                    "status": "conflict",
                    "kind": None,
                    "payload": None,
                    "base_nums": [],
                    "expr": "",
                    "multiplies_gr": tiered_expr_multiplies_group_ratio,
                    "changed": False,
                    "reason": (
                        f"{model_name}: 文档底价({fmt_num(doc_audio_price)})与上游实时接口({fmt_num(api_base_price)})"
                        f"价差达到 {DOC_API_MAX_DIFF_RATIO} 倍以上，已拦截核查（请确认换算系数或口径）"
                    ),
                    "warnings": warns,
                }
            if doc_audio_price > float(api_base_price) + 1e-12:
                warns.append(
                    f"{model_name}: 文档底价 {fmt_num(doc_audio_price)} 高于实时接口 {fmt_num(api_base_price)}，按高价防倒挂"
                )
                api_base_price = doc_audio_price
        elif api_base_price is None and doc_audio_price is not None:
            api_base_price = doc_audio_price
        if api_base_price is None:
            return {
                "ok": False,
                "status": "unresolvable",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": tiered_expr_multiplies_group_ratio,
                "changed": False,
                "reason": "上游实时接口未返回有效音频按次底价，且未导入文档价",
                "warnings": warns,
            }
        if tiered_expr_multiplies_group_ratio:
            target_expr = build_audio_req_expr(api_base_price, alpha)
        else:
            distinct_kgs = set(mapped_kgs)
            if len(distinct_kgs) != 1 or (
                model_name not in model_markups and len(distinct_markups) > 1
            ):
                return {
                    "ok": False,
                    "status": "conflict",
                    "kind": None,
                    "payload": None,
                    "base_nums": [],
                    "expr": "",
                    "multiplies_gr": False,
                    "changed": False,
                    "reason": "tiered_expr 不乘分组倍率模式下，模型不能跨多个不同上游分组或不同加价组",
                    "warnings": warns,
                }
            kg = next(iter(distinct_kgs))
            kr_gr = kr_api["group_ratio"].get(kg)
            if not is_valid_positive_number(kr_gr):
                return {
                    "ok": False,
                    "status": "unresolvable",
                    "kind": None,
                    "payload": None,
                    "base_nums": [],
                    "expr": "",
                    "multiplies_gr": False,
                    "changed": False,
                    "reason": f"上游分组 [{kg}] 倍率无效 ({kr_gr})",
                    "warnings": warns,
                }
            eff_m = (
                to_decimal(model_markups[model_name])
                if model_name in model_markups
                else next(iter(distinct_markups))
            )
            target_expr = build_audio_req_expr(
                api_base_price, to_decimal(kr_gr) * eff_m
            )

        nums = extract_numbers_from_expr(target_expr)
        if not nums or not all(is_valid_positive_number(n) for n in nums):
            return {
                "ok": False,
                "status": "unresolvable",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": tiered_expr_multiplies_group_ratio,
                "changed": False,
                "reason": f"生成的音频表达式无效: {target_expr}",
                "warnings": warns,
            }
        changed = not (
            cur_kind == "tiered_expr"
            and normalize_expr_for_compare(cur_expr)
            == normalize_expr_for_compare(target_expr)
        )
        return {
            "ok": True,
            "status": "changed" if changed else "unchanged",
            "kind": "tiered_expr",
            "payload": target_expr,
            "base_nums": nums,
            "expr": target_expr,
            "multiplies_gr": tiered_expr_multiplies_group_ratio,
            "changed": changed,
            "reason": "",
            "warnings": warns,
            "tag": "音频",
        }

    # ---- 3. 图像模型（纯镜像 ModelPrice 底价） ----
    if modality == "image" or (
        not has_candidate_add
        and api_item
        and api_item["quota_type"] == 1
        and api_item["model_price"] > 0
    ):
        if cur_kind == "tiered_expr":
            return {
                "ok": False,
                "status": "conflict",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": True,
                "changed": False,
                "reason": f"[图像] {model_name}: 当前在主站仍为 tiered_expr 模式，写入 ModelPrice 不会生效，请先人工核查",
                "warnings": warns,
            }
        if not api_item:
            return {
                "ok": False,
                "status": "unresolvable",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": True,
                "changed": False,
                "reason": "上游实时接口中不存在该生图模型",
                "warnings": warns,
            }
        if api_item.get("billing_mode") == "tiered_expr":
            return {
                "ok": False,
                "status": "conflict",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": True,
                "changed": False,
                "reason": f"[图像] {model_name}: 上游已切换为 tiered_expr，禁止按普通 ModelPrice 镜像",
                "warnings": warns,
            }
        mem_err = _check_api_group_membership()
        if mem_err:
            return {
                "ok": False,
                "status": "unresolvable",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": True,
                "changed": False,
                "reason": mem_err,
                "warnings": warns,
            }
        doc_img_price = (
            float(doc_item["price"])
            if (
                doc_item
                and doc_item.get("category") == "image"
                and doc_item.get("billing") == "per_request"
                and is_valid_positive_number(doc_item.get("price"))
            )
            else None
        )
        raw_img_price = (
            float(api_item["model_price"])
            if (
                api_item["quota_type"] == 1
                and is_valid_positive_number(api_item.get("model_price"))
            )
            else None
        )
        if (
            doc_item
            and doc_item.get("category") == "image"
            and doc_item.get("billing")
            and doc_item.get("billing") != "per_request"
        ):
            return {
                "ok": False,
                "status": "conflict",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": True,
                "changed": False,
                "reason": f"{model_name}: 文档计费形态({doc_item.get('billing')})与按次生图口径不一致，已单模型拦截",
                "warnings": warns,
            }
        if raw_img_price is not None and doc_img_price is not None:
            if _doc_api_ratio_exceeded(raw_img_price, doc_img_price):
                return {
                    "ok": False,
                    "status": "conflict",
                    "kind": None,
                    "payload": None,
                    "base_nums": [],
                    "expr": "",
                    "multiplies_gr": True,
                    "changed": False,
                    "reason": (
                        f"{model_name}: 文档底价({fmt_num(doc_img_price)})与上游实时接口({fmt_num(raw_img_price)})"
                        f"价差达到 {DOC_API_MAX_DIFF_RATIO} 倍以上，已拦截核查（请确认换算系数或口径）"
                    ),
                    "warnings": warns,
                }
            if doc_img_price > raw_img_price + 1e-12:
                warns.append(
                    f"{model_name}: 文档底价 {fmt_num(doc_img_price)} 高于实时接口 {fmt_num(raw_img_price)}，按高价防倒挂"
                )
                raw_img_price = doc_img_price
        elif raw_img_price is None and doc_img_price is not None:
            raw_img_price = doc_img_price
        if raw_img_price is None:
            return {
                "ok": False,
                "status": "unresolvable",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": True,
                "changed": False,
                "reason": f"生图模型未返回有效按次底价 (quota_type={api_item['quota_type']}, model_price={api_item['model_price']})",
                "warnings": warns,
            }
        target_price = round_num(to_decimal(raw_img_price) * alpha, 6)
        if not is_valid_positive_number(target_price):
            return {
                "ok": False,
                "status": "unresolvable",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": True,
                "changed": False,
                "reason": f"舍入后生图底价无效 ({target_price})",
                "warnings": warns,
            }
        changed = not (
            cur_kind == "model_price"
            and cur_info["nums"]
            and abs(cur_info["nums"][0] - target_price) < 1e-9
        )
        return {
            "ok": True,
            "status": "changed" if changed else "unchanged",
            "kind": "model_price",
            "payload": target_price,
            "base_nums": [target_price],
            "expr": "",
            "multiplies_gr": True,
            "changed": changed,
            "reason": "",
            "warnings": warns,
            "tag": "按次底价",
        }

    # ---- 4. 文本模型（纯镜像 ModelRatio + CompletionRatio 或按次 ModelPrice） ----
    if modality == "text" or (
        not has_candidate_add
        and api_item
        and api_item["quota_type"] == 0
        and api_item["model_ratio"] > 0
        and "video" not in managed_groups
    ):
        if cur_kind == "tiered_expr":
            return {
                "ok": False,
                "status": "conflict",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": True,
                "changed": False,
                "reason": f"[文本] {model_name}: 当前在主站为 tiered_expr 模式，写入倍率不会生效，已拦截",
                "warnings": warns,
            }
        if not api_item:
            return {
                "ok": False,
                "status": "unresolvable",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": True,
                "changed": False,
                "reason": "上游实时接口中不存在该文本模型",
                "warnings": warns,
            }
        if api_item.get("billing_mode") == "tiered_expr":
            return {
                "ok": False,
                "status": "conflict",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": True,
                "changed": False,
                "reason": f"[文本] {model_name}: 上游已切换为 tiered_expr，禁止按普通倍率镜像",
                "warnings": warns,
            }
        mem_err = _check_api_group_membership()
        if mem_err:
            return {
                "ok": False,
                "status": "unresolvable",
                "kind": None,
                "payload": None,
                "base_nums": [],
                "expr": "",
                "multiplies_gr": True,
                "changed": False,
                "reason": mem_err,
                "warnings": warns,
            }
        if api_item["quota_type"] == 1 and is_valid_positive_number(
            api_item.get("model_price")
        ):
            target_price = round_num(to_decimal(api_item["model_price"]) * alpha, 6)
            if not is_valid_positive_number(target_price):
                return {
                    "ok": False,
                    "status": "unresolvable",
                    "kind": None,
                    "payload": None,
                    "base_nums": [],
                    "expr": "",
                    "multiplies_gr": True,
                    "changed": False,
                    "reason": f"舍入后按次底价无效 ({target_price})",
                    "warnings": warns,
                }
            changed = not (
                cur_kind == "model_price"
                and cur_info["nums"]
                and abs(cur_info["nums"][0] - target_price) < 1e-9
            )
            return {
                "ok": True,
                "status": "changed" if changed else "unchanged",
                "kind": "model_price",
                "payload": target_price,
                "base_nums": [target_price],
                "expr": "",
                "multiplies_gr": True,
                "changed": changed,
                "reason": "",
                "warnings": warns,
                "tag": "按次底价",
            }
        doc_text_ratio = (
            (float(doc_item["model_ratio"]), float(doc_item["completion_ratio"]))
            if (
                doc_item
                and doc_item.get("category") == "text"
                and doc_item.get("billing") == "token_ratio"
                and is_valid_positive_number(doc_item.get("model_ratio"))
                and is_valid_positive_number(doc_item.get("completion_ratio"))
            )
            else None
        )
        api_text_ok = (
            api_item["quota_type"] == 0
            and is_valid_positive_number(api_item.get("model_ratio"))
            and is_valid_positive_number(api_item.get("completion_ratio"))
        )
        if api_text_ok or doc_text_ratio is not None:
            if api_text_ok:
                base_mr = float(api_item["model_ratio"])
                base_cr = float(api_item["completion_ratio"])
                if doc_text_ratio is not None:
                    doc_mr, doc_cr = doc_text_ratio
                    if _doc_api_ratio_exceeded(base_mr, doc_mr) or _doc_api_ratio_exceeded(
                        to_decimal(base_mr) * to_decimal(base_cr),
                        to_decimal(doc_mr) * to_decimal(doc_cr),
                    ):
                        return {
                            "ok": False,
                            "status": "conflict",
                            "kind": None,
                            "payload": None,
                            "base_nums": [],
                            "expr": "",
                            "multiplies_gr": True,
                            "changed": False,
                            "reason": (
                                f"{model_name}: 文档文本倍率与上游实时接口价差达到 {DOC_API_MAX_DIFF_RATIO} 倍以上，已拦截核查"
                            ),
                            "warnings": warns,
                        }
                    if doc_mr > base_mr + 1e-12:
                        warns.append(
                            f"{model_name}: 文档输入倍率 {fmt_num(doc_mr)} 高于实时接口 {fmt_num(base_mr)}，按高价防倒挂"
                        )
                        base_mr = doc_mr
                    if doc_mr * doc_cr > base_mr * base_cr + 1e-12:
                        eff_cr = round_num(to_decimal(doc_mr) * to_decimal(doc_cr) / to_decimal(base_mr), 6)
                        warns.append(
                            f"{model_name}: 文档输出倍率高于实时接口，已按高价调整补全倍率至 {fmt_num(eff_cr)}"
                        )
                        base_cr = eff_cr
            else:
                base_mr, base_cr = doc_text_ratio
            target_ratio = round_num(to_decimal(base_mr) * alpha, 6)
            target_comp = round_num(to_decimal(base_cr), 6)
            if not (
                is_valid_positive_number(target_ratio)
                and is_valid_positive_number(target_comp)
            ):
                return {
                    "ok": False,
                    "status": "unresolvable",
                    "kind": None,
                    "payload": None,
                    "base_nums": [],
                    "expr": "",
                    "multiplies_gr": True,
                    "changed": False,
                    "reason": f"舍入后 Token 底倍率无效 ({target_ratio}, {target_comp})",
                    "warnings": warns,
                }
            changed = not (
                cur_kind == "token_ratio"
                and len(cur_info["nums"]) == 2
                and abs(cur_info["nums"][0] - target_ratio) < 1e-9
                and abs(cur_info["nums"][1] - target_comp) < 1e-9
            )
            return {
                "ok": True,
                "status": "changed" if changed else "unchanged",
                "kind": "token_ratio",
                "payload": (target_ratio, target_comp),
                "base_nums": [target_ratio, target_comp],
                "expr": "",
                "multiplies_gr": True,
                "changed": changed,
                "reason": "",
                "warnings": warns,
                "tag": "Token底倍率",
            }
        return {
            "ok": False,
            "status": "unresolvable",
            "kind": None,
            "payload": None,
            "base_nums": [],
            "expr": "",
            "multiplies_gr": True,
            "changed": False,
            "reason": f"文本模型未返回有效倍率或价格 (quota_type={api_item['quota_type']}, ratio={api_item['model_ratio']}, comp={api_item['completion_ratio']})",
            "warnings": warns,
        }

    return {
        "ok": False,
        "status": "unresolvable",
        "kind": None,
        "payload": None,
        "base_nums": [],
        "expr": "",
        "multiplies_gr": True,
        "changed": False,
        "reason": f"未识别模型模态({modality})或无法解析出有效底价",
        "warnings": warns,
    }


def apply_resolved_pricing(
    model_name: str,
    res: dict[str, Any],
    new_model_price: dict[str, float],
    new_model_ratio: dict[str, float],
    new_comp_ratio: dict[str, float],
    new_billing_mode: dict[str, str],
    new_billing_expr: dict[str, str],
) -> None:
    kind = res.get("kind")
    payload = res.get("payload")
    if kind == "tiered_expr":
        new_billing_expr[model_name] = payload
        new_billing_mode[model_name] = "tiered_expr"
    elif kind == "model_price":
        new_model_price[model_name] = payload
    elif kind == "token_ratio":
        ratio, comp = payload
        new_model_ratio[model_name] = ratio
        new_comp_ratio[model_name] = comp


def _build_rise_first_mid_dict(
    cur_map: dict[str, float],
    new_map: dict[str, float],
    implicit_default: float | None = None,
) -> dict[str, float]:
    """构造“只涨不降”中间态字典：涨价与新增取新值，降价暂留旧值"""
    mid = dict(cur_map)
    for k, nv in new_map.items():
        if k not in cur_map:
            if implicit_default is not None and nv < implicit_default:
                # 例如 GroupRatio 缺键隐式为 1.0，目标低于 1.0 时在中间态暂保持 1.0（不降）
                mid[k] = implicit_default
            else:
                mid[k] = nv
        else:
            ov = cur_map[k]
            mid[k] = max(ov, nv)
    return mid


def _build_rise_first_mid_expr(
    cur_expr: dict[str, str],
    new_expr: dict[str, str],
) -> dict[str, str]:
    mid = dict(cur_expr)
    for m, ne in new_expr.items():
        if m not in cur_expr:
            mid[m] = ne
            continue
        oe = cur_expr[m]
        if normalize_expr_for_compare(oe) == normalize_expr_for_compare(ne):
            continue
        o_nums = extract_numbers_from_expr(oe)
        n_nums = extract_numbers_from_expr(ne)
        if (
            o_nums
            and len(o_nums) == len(n_nums)
            and all(n >= o for o, n in zip(o_nums, n_nums))
        ):
            mid[m] = ne
    return mid


def _normalize_option_snapshot(
    maps: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    return {k: dict(maps[k]) for k in REQUIRED_LOCAL_OPTIONS}


def _option_snapshots_equal(
    a: dict[str, dict[str, Any]], b: dict[str, dict[str, Any]]
) -> bool:
    for key in REQUIRED_LOCAL_OPTIONS:
        if key not in a or key not in b:
            return False
        da, db = a[key], b[key]
        if not isinstance(da, dict) or not isinstance(db, dict):
            return False
        if set(da.keys()) != set(db.keys()):
            return False
        if key in ("GroupRatio", "ModelPrice", "ModelRatio", "CompletionRatio"):
            for k in da:
                try:
                    if abs(float(da[k]) - float(db[k])) > 1e-9:
                        return False
                except (TypeError, ValueError):
                    return False
        else:
            if da != db:
                return False
    return True


def _build_ordered_option_steps(
    cur_maps: dict[str, dict[str, Any]],
    new_maps: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, dict[str, Any]]]]:
    """
    生成先涨后降的确定性有序写入步骤列表与每步对应的完整 6 项可达快照 [S_0, S_1, ..., S_k]。
    """
    cur_written = _normalize_option_snapshot(cur_maps)
    steps: list[dict[str, Any]] = []
    reachable_snapshots: list[dict[str, dict[str, Any]]] = [
        _normalize_option_snapshot(cur_written)
    ]

    if _option_snapshots_equal(cur_written, new_maps):
        return steps, reachable_snapshots

    # 判定 GroupRatio 与模型底价的涨跌方向（缺键 GroupRatio 与隐式 1.0 比较）
    gr_up = False
    gr_down = False
    for k, nv in new_maps["GroupRatio"].items():
        ov = cur_maps["GroupRatio"].get(k, 1.0)
        if nv > ov + 1e-12:
            gr_up = True
        elif nv < ov - 1e-12:
            gr_down = True

    base_up = False
    base_down = False
    for bk in ("ModelPrice", "ModelRatio", "CompletionRatio"):
        for m, nv in new_maps[bk].items():
            if m in cur_maps[bk]:
                ov = cur_maps[bk][m]
            elif bk == "CompletionRatio" and m in cur_maps["ModelRatio"]:
                # New API 缺省 CompletionRatio 隐式按 1.0 计，纳入升降方向判定
                ov = 1.0
            else:
                continue
            if nv > ov + 1e-12:
                base_up = True
            elif nv < ov - 1e-12:
                base_down = True
    for m, ne in new_maps["billing_setting.billing_expr"].items():
        if m in cur_maps["billing_setting.billing_expr"]:
            o_nums = extract_numbers_from_expr(
                cur_maps["billing_setting.billing_expr"][m]
            )
            n_nums = extract_numbers_from_expr(ne)
            if o_nums and len(o_nums) == len(n_nums):
                if any(n > o + 1e-12 for o, n in zip(o_nums, n_nums)):
                    base_up = True
                if any(n < o - 1e-12 for o, n in zip(o_nums, n_nums)):
                    base_down = True

    def _add_step(key: str, target_dict: dict[str, Any], tag: str = "") -> None:
        if target_dict == cur_written[key]:
            return
        cur_written[key] = dict(target_dict)
        steps.append({"key": key, "value": dict(target_dict), "tag": tag})
        reachable_snapshots.append(_normalize_option_snapshot(cur_written))

    def _apply_base_final() -> None:
        for bk in ("ModelPrice", "ModelRatio", "CompletionRatio"):
            _add_step(bk, new_maps[bk])
        # 新增/修改 tiered_expr 须先写 billing_expr 再写 billing_mode；
        # 删除 tiered_expr 须先删 billing_mode 再删 billing_expr，避免中间态缺表达式被拒。
        expr_upsert = {
            **cur_written["billing_setting.billing_expr"],
            **new_maps["billing_setting.billing_expr"],
        }
        _add_step("billing_setting.billing_expr", expr_upsert)
        _add_step(
            "billing_setting.billing_mode", new_maps["billing_setting.billing_mode"]
        )
        _add_step(
            "billing_setting.billing_expr", new_maps["billing_setting.billing_expr"]
        )

    # 覆盖所有混合方向（含 Token R↓/C↑ 反向调价与 GroupRatio 升降混杂），防止中间态低于底价
    mixed_direction = (gr_up and gr_down) or (base_up and base_down)

    if mixed_direction:
        _add_step(
            "GroupRatio",
            _build_rise_first_mid_dict(
                cur_maps["GroupRatio"], new_maps["GroupRatio"], implicit_default=1.0
            ),
            "(↑)",
        )
        for bk in ("ModelPrice", "ModelRatio"):
            _add_step(bk, _build_rise_first_mid_dict(cur_maps[bk], new_maps[bk]), "(↑)")
        _add_step(
            "CompletionRatio",
            _build_rise_first_mid_dict(
                cur_maps["CompletionRatio"],
                new_maps["CompletionRatio"],
                implicit_default=1.0,
            ),
            "(↑)",
        )
        _add_step(
            "billing_setting.billing_expr",
            _build_rise_first_mid_expr(
                cur_maps["billing_setting.billing_expr"],
                new_maps["billing_setting.billing_expr"],
            ),
            "(↑)",
        )
        mid_bm = dict(cur_maps["billing_setting.billing_mode"])
        for m, mv in new_maps["billing_setting.billing_mode"].items():
            if m not in cur_maps["billing_setting.billing_mode"]:
                mid_bm[m] = mv
        _add_step("billing_setting.billing_mode", mid_bm, "(↑)")
        _apply_base_final()
        _add_step("GroupRatio", new_maps["GroupRatio"])
    elif gr_up and not gr_down:
        _add_step("GroupRatio", new_maps["GroupRatio"])
        _apply_base_final()
    else:
        _apply_base_final()
        _add_step("GroupRatio", new_maps["GroupRatio"])

    return steps, reachable_snapshots
