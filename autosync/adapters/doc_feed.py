"""通用文档读价引擎：确定性表格解析 + 可选 AI 实时抓取与双重复检 + 外部价目表存储。"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import re
import tempfile
import time
import urllib.error
import urllib.request as http
from collections.abc import Iterable
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..clients.http_base import Client, NoRedirect, PublicHTTPS, RemoteError
from ..engine.pricing_guard import (
    RES_ORDER,
    classify_model_modality,
    fmt_num,
    is_valid_model_name,
    is_valid_positive_number,
    round_num,
    to_decimal,
)
from ..security import host
from .standard_newapi import parse as parse_upstream_pricing

MAX_DOC_CHARS = 120_000
MAX_AI_INPUT_CHARS = 48_000
MAX_FEED_MODELS = 2000
_CODE_RE = re.compile(r"^[a-z][a-z0-9]{1,9}$")
DOC_AI_SECRET_KEY = "doc_ai:api_key"
DOC_AI_DEFAULT_MODEL = "gpt-4o-mini"

_VALID_CATEGORIES = ("video", "audio", "image", "text")
_VALID_BILLINGS = ("per_request", "per_second", "per_second_res", "token_ratio")


def compute_doc_hash(
    raw_text: str,
    allowed_models: Iterable[str] | None = None,
) -> str:
    """对文档正文（以及可选的上游在架模型清单）计算 SHA-256 指纹，用于定时巡检去重。"""
    normalized = "\n".join(" ".join(ln.split()) for ln in (raw_text or "").splitlines() if ln.strip())
    if allowed_models is not None:
        scope_list = sorted({str(m).strip() for m in allowed_models if str(m).strip()})
        normalized += "\n__SCOPE__\n" + "\n".join(scope_list)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _sanitize_groups(raw_groups: Any) -> list[str]:
    if not isinstance(raw_groups, (list, tuple, set)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for g in raw_groups:
        gs = str(g or "").strip()[:64]
        if gs and gs not in seen:
            seen.add(gs)
            out.append(gs)
            if len(out) >= 32:
                break
    return sorted(out)


# -------------------------
# 1. 安全抓取文档（复用公网校验与禁重定向）
# -------------------------


class _DocHTMLParser(HTMLParser):
    """提取 HTML 表格与纯文本，自动跳过 script/style/svg。"""

    _SKIP_TAGS = {"script", "style", "noscript", "svg", "template"}
    _BLOCK_TAGS = {
        "p",
        "div",
        "section",
        "article",
        "li",
        "br",
        "hr",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "tr",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self.text_chunks: list[str] = []
        self.tables: list[list[list[str]]] = []
        self._cur_table: list[list[str]] | None = None
        self._cur_row: list[str] | None = None
        self._cur_cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "table":
            self._cur_table = []
        elif t == "tr" and self._cur_table is not None:
            self._cur_row = []
        elif t in ("td", "th") and self._cur_row is not None:
            self._cur_cell = []
        if t in self._BLOCK_TAGS:
            self.text_chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return
        if t in ("td", "th") and self._cur_cell is not None and self._cur_row is not None:
            cell_txt = " ".join("".join(self._cur_cell).split())
            self._cur_row.append(cell_txt)
            self._cur_cell = None
            self.text_chunks.append(" | ")
        elif t == "tr" and self._cur_row is not None and self._cur_table is not None:
            if any(c for c in self._cur_row):
                self._cur_table.append(self._cur_row)
            self._cur_row = None
            self.text_chunks.append("\n")
        elif t == "table" and self._cur_table is not None:
            if self._cur_table:
                self.tables.append(self._cur_table)
            self._cur_table = None
            self.text_chunks.append("\n")
        elif t in self._BLOCK_TAGS:
            self.text_chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._cur_cell is not None:
            self._cur_cell.append(data)
        self.text_chunks.append(data)

    def plain_text(self) -> str:
        raw = "".join(self.text_chunks)
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


def extract_html_content(raw_html: str) -> tuple[str, list[list[list[str]]]]:
    parser = _DocHTMLParser()
    parser.feed(raw_html)
    parser.close()
    return parser.plain_text(), parser.tables


def fetch_doc_url(url: str) -> tuple[str, list[list[list[str]]]]:
    """SSRF-safe 抓取公开 HTTPS 文档页面，返回 (纯文本, HTML表格列表)。"""
    raw_url = str(url or "").strip()
    parsed = urlsplit(raw_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("文档地址必须是合法的公网 HTTPS URL")
    h = host(raw_url)
    if parsed.hostname.lower() != h:
        raise ValueError("文档地址域名格式无效")
    req = http.Request(
        raw_url,
        headers={
            "User-Agent": "autosync-doc-reader/1",
            "Accept": "text/html,text/plain,text/markdown,text/csv,application/json;q=0.9,*/*;q=0.5",
        },
        method="GET",
    )
    deadline = time.monotonic() + 30
    try:
        with http.build_opener(
            NoRedirect(), http.ProxyHandler({}), PublicHTTPS()
        ).open(req, timeout=15) as res:
            ctype = (res.headers.get("Content-Type") or "").lower()
            body = bytearray()
            while True:
                part = res.read1(65536)
                if not part:
                    break
                body.extend(part)
                if len(body) > 5_242_880 or time.monotonic() > deadline:
                    raise RemoteError("文档响应超限（超过 5MB 或超时）")
    except urllib.error.HTTPError as exc:
        exc.close()
        raise RemoteError(f"抓取文档失败：HTTP {exc.code}") from None
    except RemoteError:
        raise
    except (OSError, ValueError):
        raise RemoteError("抓取文档失败：连接异常或被拒绝") from None

    text = body.decode("utf-8", errors="replace")
    if "html" in ctype or re.search(r"<(?:html|table|body|div|tr)\b", text[:4096], re.I):
        plain, tables = extract_html_content(text)
        return plain[:MAX_DOC_CHARS], tables
    return text[:MAX_DOC_CHARS], []


# -------------------------
# 2. 原文数字硬核对（防 AI 幻觉核心安全锁）
# -------------------------

_NUM_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])([0-9]+(?:\.[0-9]+)?)(?![A-Za-z0-9_])")


def _canonical_num_str(val: Any) -> str:
    d = to_decimal(val).normalize()
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def extract_source_number_set(raw_text: str) -> set[str]:
    nums: set[str] = set()
    for m in _NUM_TOKEN_RE.finditer(raw_text or ""):
        try:
            nums.add(_canonical_num_str(m.group(1)))
        except (ArithmeticError, ValueError):
            continue
    return nums


def item_raw_numbers(item: dict[str, Any]) -> list[float]:
    billing = item.get("billing")
    if billing == "per_second_res":
        tiers = item.get("tiers") or {}
        return [float(v) for v in tiers.values() if is_valid_positive_number(v)]
    if billing in ("per_second", "per_request"):
        p = item.get("price")
        return [float(p)] if is_valid_positive_number(p) else []
    if billing == "token_ratio":
        out = []
        for k in ("input_price_per_1m", "output_price_per_1m", "model_ratio", "completion_ratio"):
            if k in item and is_valid_positive_number(item[k]):
                out.append(float(item[k]))
        return out
    return []


def verify_unit_consistency(excerpt: str, raw_item: dict[str, Any]) -> list[str]:
    """程序级单位一致性校验：防止 AI 把 /次 误标成按秒，或把 /秒 误标成按次。"""
    ex = (excerpt or "").strip()
    if not ex:
        return []
    billing = str(raw_item.get("billing") or "").strip().lower()
    has_sec = bool(re.search(r"/\s*(?:秒|s|sec|second)s?(?![A-Za-z])", ex, re.I))
    has_req = bool(
        re.search(r"/\s*(?:次|张|首|条|个|req|request|image|img|song|call)", ex, re.I)
    )
    issues: list[str] = []
    if billing in ("per_second", "per_second_res") and has_req and not has_sec:
        issues.append("原文摘录为按次(/次)，但提取结果为按秒计费")
    if billing == "per_request" and has_sec and not has_req:
        issues.append("原文摘录为按秒(/秒)，但提取结果为按次计费")
    return issues


def verify_item_against_source(
    raw_text: str,
    model_name: str,
    raw_item: dict[str, Any],
    source_nums: set[str] | None = None,
    *,
    in_upstream_scope: bool = False,
) -> tuple[bool, list[str]]:
    """校验模型名、所有原始价格数字及计费单位是否与文档原文一致（防 AI 幻觉）。"""
    issues: list[str] = []
    if not raw_text:
        return False, ["缺少原文内容"]
    low_src = raw_text.lower()
    src_alias = str(raw_item.get("source_label") or "").strip().lower()
    m_low = model_name.lower()
    name_found = m_low in low_src or (bool(src_alias) and src_alias in low_src)
    if not name_found and in_upstream_scope and "-" in m_low:
        stem = m_low.rsplit("-", 1)[0]
        if len(stem) >= 4 and stem in low_src:
            name_found = True
    if not name_found:
        issues.append(f"原文未出现模型名 {model_name}")
    nums_in_src = source_nums if source_nums is not None else extract_source_number_set(raw_text)
    billing = raw_item.get("billing")
    check_vals: list[tuple[str, Any]] = []
    if billing == "per_second_res":
        for rk, rv in (raw_item.get("tiers") or {}).items():
            check_vals.append((f"{rk}", rv))
    elif billing in ("per_second", "per_request"):
        check_vals.append(("单价", raw_item.get("price")))
    elif billing == "token_ratio":
        if is_valid_positive_number(raw_item.get("input_price_per_1m")) and is_valid_positive_number(
            raw_item.get("output_price_per_1m")
        ):
            check_vals.append(("输入价", raw_item["input_price_per_1m"]))
            check_vals.append(("输出价", raw_item["output_price_per_1m"]))
        else:
            check_vals.append(("输入倍率", raw_item.get("model_ratio")))
            check_vals.append(("输出补全倍率", raw_item.get("completion_ratio")))
    if not check_vals:
        issues.append("未识别到有效价格数值")
    for label, v in check_vals:
        if not is_valid_positive_number(v):
            issues.append(f"{label}不是有效正数")
            continue
        if _canonical_num_str(v) not in nums_in_src:
            issues.append(f"原文未找到数字 {fmt_num(v)} ({label})")
    issues.extend(verify_unit_consistency(str(raw_item.get("excerpt") or ""), raw_item))
    return (len(issues) == 0), issues


# -------------------------
# 3. 统一条目规范化与换算（含 price_scale）
# -------------------------


def _infer_category(model_name: str, hint: str = "", billing: str = "") -> str:
    h = (hint or "").strip().lower()
    if h in _VALID_CATEGORIES:
        return h
    if any(k in h for k in ("视频", "video")):
        return "video"
    if any(k in h for k in ("音频", "音乐", "语音", "audio", "music", "tts")):
        return "audio"
    if any(k in h for k in ("图", "画", "image", "img", "photo")):
        return "image"
    if any(k in h for k in ("文本", "对话", "聊天", "chat", "text", "llm")):
        return "text"
    mod = classify_model_modality(model_name, None)
    if mod in _VALID_CATEGORIES:
        return mod
    if billing in ("per_second", "per_second_res"):
        return "video"
    if billing == "token_ratio":
        return "text"
    return "image"


def normalize_entry(
    model_name: str,
    raw_item: dict[str, Any],
    *,
    price_scale: float = 1.0,
) -> dict[str, Any] | None:
    """将一条原始解析记录规范化为标准 feed 模型条目，并应用 price_scale。"""
    name = str(model_name or "").strip()
    if not is_valid_model_name(name):
        return None
    if not is_valid_positive_number(price_scale):
        raise ValueError("价格换算系数必须是正数")
    scale = to_decimal(price_scale)
    billing = str(raw_item.get("billing") or "").strip().lower()
    if billing not in _VALID_BILLINGS:
        return None
    category = _infer_category(name, str(raw_item.get("category") or ""), billing)
    excerpt = str(raw_item.get("excerpt") or "").strip()[:240]
    groups = _sanitize_groups(raw_item.get("groups"))

    def _attach_groups(d: dict[str, Any]) -> dict[str, Any]:
        if groups:
            d["groups"] = groups
        return d

    if billing == "per_second_res":
        raw_tiers = raw_item.get("tiers")
        if not isinstance(raw_tiers, dict) or not raw_tiers:
            return None
        clean_tiers: dict[str, float] = {}
        raw_clean_tiers: dict[str, float] = {}
        for rk, rv in raw_tiers.items():
            res = str(rk or "").strip().lower()
            if not res or not is_valid_positive_number(rv):
                return None
            raw_clean_tiers[res] = round_num(rv, 6)
            scaled = round_num(to_decimal(rv) * scale, 6)
            if not is_valid_positive_number(scaled):
                return None
            clean_tiers[res] = scaled
        ordered_tiers = {r: clean_tiers[r] for r in RES_ORDER if r in clean_tiers}
        for r, v in clean_tiers.items():
            if r not in ordered_tiers:
                ordered_tiers[r] = v
        return _attach_groups(
            {
                "category": "video" if category not in ("video", "audio") else category,
                "billing": "per_second_res",
                "tiers": ordered_tiers,
                "raw_tiers": raw_clean_tiers,
                "excerpt": excerpt,
            }
        )

    if billing in ("per_second", "per_request"):
        raw_p = raw_item.get("price")
        if not is_valid_positive_number(raw_p):
            return None
        scaled_p = round_num(to_decimal(raw_p) * scale, 6)
        if not is_valid_positive_number(scaled_p):
            return None
        return _attach_groups(
            {
                "category": category,
                "billing": billing,
                "price": scaled_p,
                "raw_price": round_num(raw_p, 6),
                "excerpt": excerpt,
            }
        )

    # token_ratio：支持直接给 model_ratio + completion_ratio，或给 每1M输入/输出价
    in_1m = raw_item.get("input_price_per_1m")
    out_1m = raw_item.get("output_price_per_1m")
    if is_valid_positive_number(in_1m) and is_valid_positive_number(out_1m):
        in_d = to_decimal(in_1m) * scale
        out_d = to_decimal(out_1m) * scale
        mr = round_num(in_d / Decimal(2), 6)
        cr = round_num(out_d / in_d, 6)
        if not is_valid_positive_number(mr) or not is_valid_positive_number(cr):
            return None
        return _attach_groups(
            {
                "category": "text",
                "billing": "token_ratio",
                "model_ratio": mr,
                "completion_ratio": cr,
                "raw_input_1m": round_num(in_1m, 6),
                "raw_output_1m": round_num(out_1m, 6),
                "excerpt": excerpt,
            }
        )

    mr_raw = raw_item.get("model_ratio")
    cr_raw = raw_item.get("completion_ratio")
    if is_valid_positive_number(mr_raw) and is_valid_positive_number(cr_raw):
        mr = round_num(to_decimal(mr_raw) * scale, 6)
        cr = round_num(cr_raw, 6)
        if not is_valid_positive_number(mr) or not is_valid_positive_number(cr):
            return None
        return _attach_groups(
            {
                "category": "text",
                "billing": "token_ratio",
                "model_ratio": mr,
                "completion_ratio": cr,
                "excerpt": excerpt,
            }
        )
    return None


def format_entry_summary(entry: dict[str, Any], *, raw: bool = False) -> str:
    billing = entry.get("billing")
    if billing == "per_second_res":
        tiers = (entry.get("raw_tiers") if raw else None) or entry.get("tiers") or {}
        return " · ".join(f"{k} {fmt_num(v)}" for k, v in tiers.items()) + " /秒"
    if billing == "per_second":
        p = entry.get("raw_price") if raw and "raw_price" in entry else entry.get("price")
        return f"{fmt_num(p)} /秒"
    if billing == "per_request":
        p = entry.get("raw_price") if raw and "raw_price" in entry else entry.get("price")
        return f"{fmt_num(p)} /次"
    if billing == "token_ratio":
        if raw and "raw_input_1m" in entry and "raw_output_1m" in entry:
            return f"入 {fmt_num(entry['raw_input_1m'])} / 出 {fmt_num(entry['raw_output_1m'])} /1M"
        return f"倍率 {fmt_num(entry['model_ratio'])} (补全 ×{fmt_num(entry['completion_ratio'])})"
    return "—"


# -------------------------
# 4. 引擎 A：确定性表格 / JSON / CSV / Markdown 解析器
# -------------------------

_RES_PRICE_RE = re.compile(
    r"(360p|480p|540p|720p|768p|1080p|2k|4k)\s*[:：=]?\s*[¥$￥]?\s*([0-9]+(?:\.[0-9]+)?)(?![\-~～]\s*\d)\s*(?:元|美元|usd|rmb|cny)?\s*/\s*(?:秒|s|sec|second)s?(?![A-Za-z])",
    re.I,
)
_PER_SEC_RE = re.compile(
    r"[¥$￥]?\s*([0-9]+(?:\.[0-9]+)?)(?![\-~～]\s*\d)\s*(?:元|美元|usd|rmb|cny)?\s*/\s*(?:秒|s|sec|second)s?\b",
    re.I,
)
_PER_REQ_RE = re.compile(
    r"[¥$￥]?\s*([0-9]+(?:\.[0-9]+)?)(?![\-~～]\s*\d)\s*(?:元|美元|usd|rmb|cny)?\s*/\s*(?:次|张|首|条|个|req|request|image|img|song|call)",
    re.I,
)
_LABELED_SEG_RE = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._\-]{0,40})\s*[:：=\s]\s*(.+)$"
)
_IN_OUT_1M_RE = re.compile(
    r"(?:输入|入|input|in)\s*[:：=]?\s*[¥$￥]?\s*([0-9]+(?:\.[0-9]+)?)\D{1,20}(?:输出|出|output|out)\s*[:：=]?\s*[¥$￥]?\s*([0-9]+(?:\.[0-9]+)?)",
    re.I,
)
_PLAIN_NUM_RE = re.compile(r"^[¥$￥]?\s*([0-9]+(?:\.[0-9]+)?)\s*(?:元|美元|usd|rmb|cny)?$", re.I)

_MODEL_HEADER_WORDS = ("model", "模型", "model_name", "模型名", "模型名称")
_PRICE_HEADER_WORDS = ("price", "价格", "定价", "单价", "计费", "费用", "cost", "pricing", "收费")
_INPUT_HEADER_WORDS = ("输入", "input", "prompt", "model_ratio", "输入价", "输入倍率")
_OUTPUT_HEADER_WORDS = ("输出", "output", "completion", "completion_ratio", "输出价", "补全倍率")
_CATEGORY_HEADER_WORDS = ("类型", "分类", "模态", "category", "modality", "type")


def _parse_json_feed(raw_text: str) -> dict[str, dict[str, Any]] | None:
    s = (raw_text or "").strip()
    if not (s.startswith("{") or s.startswith("[")):
        return None
    try:
        obj = json.loads(s)
    except ValueError:
        return None
    raw_models: dict[str, dict[str, Any]] = {}
    if isinstance(obj, dict):
        src = obj.get("models") if isinstance(obj.get("models"), (dict, list)) else obj
        if isinstance(src, dict):
            for k, v in src.items():
                if isinstance(v, dict):
                    raw_models[str(k).strip()] = dict(v)
                elif is_valid_positive_number(v):
                    raw_models[str(k).strip()] = {"billing": "per_request", "price": float(v)}
        elif isinstance(src, list):
            for item in src:
                if isinstance(item, dict):
                    m = str(item.get("model") or item.get("model_name") or item.get("name") or "").strip()
                    if m:
                        raw_models[m] = dict(item)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict):
                m = str(item.get("model") or item.get("model_name") or item.get("name") or "").strip()
                if m:
                    raw_models[m] = dict(item)
    return raw_models or None


def _extract_markdown_and_delimited_tables(raw_text: str) -> list[list[list[str]]]:
    tables: list[list[list[str]]] = []
    lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]

    # 1) Markdown 竖线表格块
    cur_md: list[list[str]] = []
    for ln in lines:
        if "|" in ln and ln.count("|") >= 2:
            cells = [c.strip() for c in ln.strip("|").split("|")]
            if all(re.fullmatch(r":?-{2,}:?", c or "-") for c in cells):
                continue
            cur_md.append(cells)
        else:
            if len(cur_md) >= 2:
                tables.append(cur_md)
            cur_md = []
    if len(cur_md) >= 2:
        tables.append(cur_md)
    if tables:
        return tables

    # 2) TSV（Excel / 飞书 / 网页表格直接 Ctrl+C 粘贴）
    tsv_rows = [
        [c.strip() for c in ln.split("\t")]
        for ln in lines
        if "\t" in ln
    ]
    if len(tsv_rows) >= 1 and any(len(r) >= 2 for r in tsv_rows):
        return [tsv_rows]

    # 3) CSV
    if any("," in ln for ln in lines):
        try:
            reader = list(csv.reader(io.StringIO("\n".join(lines))))
            csv_rows = [[c.strip() for c in r] for r in reader if len(r) >= 2]
            if len(csv_rows) >= 1:
                return [csv_rows]
        except csv.Error:
            pass

    return []


def _parse_price_cell(
    price_text: str,
    model_name: str,
    cat_hint: str = "",
    unit_hint: str = "",
) -> dict[str, Any] | None:
    txt = (price_text or "").strip()
    if not txt:
        return None
    # 1) 多分辨率按秒（每档必须明确带 /秒 单位，绝不把 /次 误判为按秒）
    res_matches = _RES_PRICE_RE.findall(txt)
    if res_matches and classify_model_modality(model_name, None) != "image":
        tiers: dict[str, float] = {}
        for rk, rv in res_matches:
            if is_valid_positive_number(rv):
                tiers[rk.lower()] = float(rv)
        if tiers:
            return {"category": "video", "billing": "per_second_res", "tiers": tiers}
    # 2) 输入/输出 per 1M
    m_io = _IN_OUT_1M_RE.search(txt)
    if m_io and is_valid_positive_number(m_io.group(1)) and is_valid_positive_number(m_io.group(2)):
        return {
            "category": "text",
            "billing": "token_ratio",
            "input_price_per_1m": float(m_io.group(1)),
            "output_price_per_1m": float(m_io.group(2)),
        }
    # 3) 按秒
    m_sec = _PER_SEC_RE.search(txt)
    if m_sec and is_valid_positive_number(m_sec.group(1)):
        return {
            "category": _infer_category(model_name, cat_hint, "per_second"),
            "billing": "per_second",
            "price": float(m_sec.group(1)),
        }
    # 4) 按次 / 按张 / 按首
    m_req = _PER_REQ_RE.search(txt)
    if m_req and is_valid_positive_number(m_req.group(1)):
        return {
            "category": _infer_category(model_name, cat_hint, "per_request"),
            "billing": "per_request",
            "price": float(m_req.group(1)),
        }
    # 5) 纯数字单元格（结合表头或模态推断）
    m_num = _PLAIN_NUM_RE.fullmatch(txt)
    if m_num and is_valid_positive_number(m_num.group(1)):
        uh = (unit_hint or "").lower()
        billing = "per_second" if any(k in uh for k in ("秒", "/s", "sec")) else "per_request"
        return {
            "category": _infer_category(model_name, cat_hint, billing),
            "billing": billing,
            "price": float(m_num.group(1)),
        }
    return None


def _expand_model_variants(raw_cell: str) -> list[tuple[str, str]]:
    """
    展开表格模型列中用 '/' 合并书写的多个变体模型，返回 [(完整模型名, 匹配短标签), ...]。
    例如：
      - "sd2.5-op-480p / 720p / 1080p" -> [("sd2.5-op-480p", "480p"), ("sd2.5-op-720p", "720p"), ("sd2.5-op-1080p", "1080p")]
      - "seedance-2.5-pro / seedance-2.5-v" -> [("seedance-2.5-pro", "pro"), ("seedance-2.5-v", "v")]
      - "seedance-2.5-slow / -480p" -> [("seedance-2.5-slow", "slow"), ("seedance-2.5-slow-480p", "480p")]
      - "seedance-2.0-pro / fast-slow" -> [("seedance-2.0-pro", "pro"), ("seedance-2.0-fast-slow", "fast-slow")]
    """
    # 去掉中文括号补充说明
    cleaned = re.sub(r"[（(][^）)]*[）)]", "", raw_cell or "").strip()
    if "/" not in cleaned:
        tok = cleaned.strip("`* ").split()[0] if cleaned.strip("`* ") else ""
        return [(tok, tok)] if is_valid_model_name(tok) else []
    parts = [p.strip("`* ") for p in cleaned.split("/") if p.strip("`* ")]
    if not parts:
        return []
    first = parts[0].split()[0]
    if not is_valid_model_name(first):
        return []
    # 如果第一段里含 '-'，取出最后一个 '-' 前的公共前缀
    base_prefix = first.rsplit("-", 1)[0] if "-" in first else ""
    first_suffix = first.rsplit("-", 1)[1] if "-" in first else first
    out: list[tuple[str, str]] = [(first, first_suffix.lower())]
    for p in parts[1:]:
        tok = p.split()[0]
        if not tok:
            continue
        if tok.startswith("-"):
            cand = first + tok
            label = tok.lstrip("-").lower()
        elif base_prefix and tok.lower().startswith(base_prefix.lower() + "-"):
            cand = tok
            label = tok[len(base_prefix) + 1 :].lower()
        elif base_prefix:
            cand = base_prefix + "-" + tok
            label = tok.lower()
        else:
            cand = tok
            label = tok.lower()
        if is_valid_model_name(cand) and all(x[0] != cand for x in out):
            out.append((cand, label))
    return out


def _parse_variant_price_map(
    variants: list[tuple[str, str]],
    price_text: str,
    cat_hint: str,
    unit_hint: str,
    raw_model_cell: str,
    *,
    allowed_models: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """当一行含多个变体且定价列含多个分号分段时，按标签（及上游在架清单）精确拆分到各变体模型。"""
    if len(variants) <= 1:
        return {}
    segs = [s.strip() for s in re.split(r"[;；\n]+", price_text or "") if s.strip()]
    if len(segs) < 2:
        return {}
    seg_entries: list[tuple[str, str]] = []
    for seg in segs:
        m = _LABELED_SEG_RE.match(seg)
        if not m:
            continue
        seg_entries.append((m.group(1).strip().lower(), m.group(2).strip()))
    if len(seg_entries) < 2:
        return {}

    # 按标签长度降序匹配，避免短后缀（如 "933"）抢先命中更具体的变体（如 "720p-933"）
    ordered_segs = sorted(enumerate(seg_entries), key=lambda x: len(x[1][0]), reverse=True)
    matched: dict[str, dict[str, Any]] = {}
    used_seg_indices: set[int] = set()
    unmatched_variants: list[tuple[str, str]] = []
    for m_name, short_lbl in variants:
        m_low = m_name.lower()
        chosen_idx = None
        chosen_price = None
        for idx, (seg_lbl, seg_price) in ordered_segs:
            if idx in used_seg_indices:
                continue
            if seg_lbl == short_lbl or m_low == seg_lbl:
                chosen_idx = idx
                chosen_price = seg_price
                break
        if chosen_price is None:
            for idx, (seg_lbl, seg_price) in ordered_segs:
                if idx in used_seg_indices:
                    continue
                if m_low.endswith("-" + seg_lbl):
                    chosen_idx = idx
                    chosen_price = seg_price
                    break
        if chosen_price is not None and chosen_idx is not None:
            p = _parse_price_cell(chosen_price, m_name, cat_hint, unit_hint)
            if p is not None:
                p["source_label"] = variants[0][0]
                matched[m_name] = p
                used_seg_indices.add(chosen_idx)
                continue
        unmatched_variants.append((m_name, short_lbl))

    # 剩一配一：当恰好剩下 1 个未匹配变体和 1 段未匹配价格（如 seedance-2.5-slow / -480p 对 480p/720p），
    # 优先用上游权威在架清单确认真实命名（如 seedance-2.5-slow-720p vs seedance-2.5-slow），
    # 若该基础名不在多分辨率场景中，则按单段价格精确配对，避免与 AI 产生无谓形态分歧。
    remaining_segs = [
        seg_entries[i] for i in range(len(seg_entries)) if i not in used_seg_indices
    ]
    if matched and len(unmatched_variants) == 1 and len(remaining_segs) == 1:
        rem_name, _ = unmatched_variants[0]
        rem_lbl, rem_price = remaining_segs[0]
        target_name = rem_name
        if allowed_models is not None:
            alt_cand = f"{rem_name}-{rem_lbl}".lower()
            if rem_name.lower() in allowed_models:
                target_name = allowed_models[rem_name.lower()]
            elif alt_cand in allowed_models:
                target_name = allowed_models[alt_cand]
        p = _parse_price_cell(rem_price, target_name, cat_hint, unit_hint)
        if p is not None:
            p["source_label"] = variants[0][0]
            matched[target_name] = p
            return matched

    first_name = variants[0][0]
    if matched and first_name not in matched:
        full_p = _parse_price_cell(price_text, first_name, cat_hint, unit_hint)
        if full_p is not None and full_p.get("billing") == "per_second_res":
            full_p["source_label"] = first_name
            matched[first_name] = full_p
    return matched


def _parse_rows_to_models(
    rows: list[list[str]],
    *,
    allowed_models: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    if not rows:
        return {}
    header = [c.strip().lower() for c in rows[0]]
    has_header = any(
        any(w in h for w in (_MODEL_HEADER_WORDS + _PRICE_HEADER_WORDS + _INPUT_HEADER_WORDS))
        for h in header
    )

    model_col = 0
    price_col: int | None = None
    in_col: int | None = None
    out_col: int | None = None
    cat_col: int | None = None
    unit_hint = ""

    if has_header:
        for idx, h in enumerate(header):
            if any(w in h for w in _MODEL_HEADER_WORDS) and model_col == 0:
                model_col = idx
            if any(w in h for w in _CATEGORY_HEADER_WORDS) and cat_col is None:
                cat_col = idx
            if any(w in h for w in _INPUT_HEADER_WORDS) and in_col is None:
                in_col = idx
            if any(w in h for w in _OUTPUT_HEADER_WORDS) and out_col is None:
                out_col = idx
            if any(w in h for w in _PRICE_HEADER_WORDS) and price_col is None:
                price_col = idx
                unit_hint = h
        data_rows = rows[1:]
    else:
        data_rows = rows

    out: dict[str, dict[str, Any]] = {}
    for r in data_rows:
        if len(r) < 2 or model_col >= len(r):
            continue
        raw_m_cell = r[model_col].strip()
        variants = _expand_model_variants(raw_m_cell)
        if not variants:
            continue
        m_name = variants[0][0]
        cat_hint = r[cat_col].strip() if (cat_col is not None and cat_col < len(r)) else ""
        excerpt = " | ".join(c for c in r if c)[:220]

        parsed: dict[str, Any] | None = None
        if (
            in_col is not None
            and out_col is not None
            and in_col < len(r)
            and out_col < len(r)
        ):
            m_in = _NUM_TOKEN_RE.search(r[in_col])
            m_out = _NUM_TOKEN_RE.search(r[out_col])
            if (
                m_in
                and m_out
                and is_valid_positive_number(m_in.group(1))
                and is_valid_positive_number(m_out.group(1))
            ):
                in_h = header[in_col] if has_header else ""
                out_h = header[out_col] if has_header else ""
                if "ratio" in in_h or "倍率" in in_h or "补全" in out_h:
                    parsed = {
                        "category": "text",
                        "billing": "token_ratio",
                        "model_ratio": float(m_in.group(1)),
                        "completion_ratio": float(m_out.group(1)),
                    }
                else:
                    parsed = {
                        "category": "text",
                        "billing": "token_ratio",
                        "input_price_per_1m": float(m_in.group(1)),
                        "output_price_per_1m": float(m_out.group(1)),
                    }
        if parsed is None:
            price_txt = (
                r[price_col]
                if (price_col is not None and price_col < len(r))
                else ""
            )
            if price_txt and len(variants) > 1:
                v_map = _parse_variant_price_map(
                    variants,
                    price_txt,
                    cat_hint,
                    unit_hint,
                    raw_m_cell,
                    allowed_models=allowed_models,
                )
                if v_map:
                    for vm, vp in v_map.items():
                        vp["excerpt"] = excerpt
                        out[vm] = vp
                    continue
            if price_txt:
                parsed = _parse_price_cell(price_txt, m_name, cat_hint, unit_hint)
            elif not has_header or price_col is None:
                # 按单单元格从右往左扫描（常见价格在最末列），绝不跨列拼接以免把规格列拼成假价格
                for i in range(len(r) - 1, -1, -1):
                    if i == model_col or i == cat_col:
                        continue
                    cell_txt = r[i]
                    if has_header and not (
                        _RES_PRICE_RE.search(cell_txt)
                        or _PER_SEC_RE.search(cell_txt)
                        or _PER_REQ_RE.search(cell_txt)
                        or _IN_OUT_1M_RE.search(cell_txt)
                    ):
                        continue
                    parsed = _parse_price_cell(cell_txt, m_name, cat_hint, unit_hint)
                    if parsed is not None:
                        break
        if parsed is not None:
            parsed["excerpt"] = excerpt
            out[m_name] = parsed
    return out


def _parse_free_lines(raw_text: str) -> dict[str, dict[str, Any]]:
    """兜底解析逐行 'model-name: 0.5元/次' / 'model-name 720p 0.15/秒 1080p 0.25/秒' 文本。"""
    out: dict[str, dict[str, Any]] = {}
    for ln in (raw_text or "").splitlines():
        s = ln.strip().lstrip("-*• ").strip()
        if not s:
            continue
        m = re.match(
            r"^`?([A-Za-z0-9][A-Za-z0-9._:/@+\-]{1,127}?)`?(?:\s*[:：—]\s*|\s+)(.+)$",
            s,
        )
        if not m:
            continue
        name, rest = m.group(1).rstrip(":："), m.group(2).strip()
        if not is_valid_model_name(name):
            continue
        # 避免把纯数字或分辨率前缀误当成模型名
        if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", name) or name.lower() in RES_ORDER:
            continue
        # 至少需要包含明确的单位或分辨率或输入/输出标识，避免误解析普通正文
        if not (
            _RES_PRICE_RE.search(rest)
            or _PER_SEC_RE.search(rest)
            or _PER_REQ_RE.search(rest)
            or _IN_OUT_1M_RE.search(rest)
        ):
            continue
        parsed = _parse_price_cell(rest, name)
        if parsed:
            parsed["excerpt"] = s[:220]
            out[name] = parsed
    return out


def parse_deterministic(
    raw_text: str,
    *,
    html_tables: list[list[list[str]]] | None = None,
    price_scale: float = 1.0,
    allowed_model_groups: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """引擎 A：确定性解析 JSON / HTML表格 / Markdown表格 / CSV / TSV / 结构化行文本。"""
    source_nums = extract_source_number_set(raw_text)
    raw_models: dict[str, dict[str, Any]] = {}
    detected_format = "table"
    allowed_canon = (
        {m.lower(): m for m in allowed_model_groups}
        if allowed_model_groups is not None
        else None
    )

    json_models = _parse_json_feed(raw_text)
    if json_models:
        raw_models = json_models
        detected_format = "json"
    else:
        tables = list(html_tables or []) + _extract_markdown_and_delimited_tables(raw_text)
        for tbl in tables:
            raw_models.update(_parse_rows_to_models(tbl, allowed_models=allowed_canon))
        if not raw_models:
            raw_models = _parse_free_lines(raw_text)
            detected_format = "lines"

    res = _build_preview_items(
        raw_text,
        raw_models,
        price_scale=price_scale,
        source_nums=source_nums,
        engine=detected_format,
        allowed_model_groups=allowed_model_groups,
    )
    res["doc_hash"] = compute_doc_hash(
        raw_text,
        allowed_models=allowed_model_groups.keys() if allowed_model_groups is not None else None,
    )
    return res


def _build_preview_items(
    raw_text: str,
    raw_models: dict[str, dict[str, Any]],
    *,
    price_scale: float,
    source_nums: set[str],
    engine: str,
    allowed_model_groups: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    skipped: list[str] = []
    ignored_unlisted: list[str] = []
    canon_map = (
        {m.lower(): m for m in allowed_model_groups}
        if allowed_model_groups is not None
        else None
    )
    seen_canon: set[str] = set()
    for m_name, raw_item in list(raw_models.items())[:MAX_FEED_MODELS]:
        target_name = str(m_name or "").strip()
        groups: list[str] = []
        in_scope = False
        if canon_map is not None:
            matched_canon = canon_map.get(target_name.lower())
            if matched_canon is None:
                ignored_unlisted.append(target_name)
                continue
            target_name = matched_canon
            groups = _sanitize_groups(allowed_model_groups.get(target_name))
            in_scope = True
        if target_name in seen_canon:
            continue
        seen_canon.add(target_name)
        item_with_groups = dict(raw_item)
        if groups:
            item_with_groups["groups"] = groups
        norm = normalize_entry(target_name, item_with_groups, price_scale=price_scale)
        if norm is None:
            skipped.append(target_name)
            continue
        verified, issues = verify_item_against_source(
            raw_text,
            target_name,
            item_with_groups,
            source_nums=source_nums,
            in_upstream_scope=in_scope,
        )
        items.append(
            {
                "model": target_name,
                "groups": groups or _sanitize_groups(norm.get("groups")),
                "category": norm["category"],
                "billing": norm["billing"],
                "entry": {
                    k: v
                    for k, v in norm.items()
                    if not k.startswith("raw_")
                },
                "raw_summary": format_entry_summary(norm, raw=True),
                "scaled_summary": format_entry_summary(norm, raw=False),
                "excerpt": norm.get("excerpt", ""),
                "verified": verified,
                "issues": issues,
            }
        )
    items.sort(key=lambda x: (not x["verified"], x["model"]))
    return {
        "engine": engine,
        "price_scale": round_num(price_scale, 6),
        "items": items,
        "verified_count": sum(1 for x in items if x["verified"]),
        "unverified_count": sum(1 for x in items if not x["verified"]),
        "skipped_count": len(skipped),
        "ignored_unlisted_count": len(ignored_unlisted),
    }


# -------------------------
# 5. 引擎 B：AI 实时抓取 + 内部比对复检（OpenAI 兼容中转站 + 程序硬核对）
# -------------------------

_AI_EXTRACT_PROMPT = """你是一个严谨的 API 价目表提取器。请只从用户提供的文档原文中提取有明确价格的模型，返回纯 JSON，不要包含任何解释文字或 Markdown 代码块。

严格规则：
1. 绝不编造或推算原文中没有出现的数字，也不要自行换算汇率。
2. 如果用户提供了【上游分组在架模型清单（唯一权威白名单）】：
   - 只为该清单中存在的模型查价，清单之外的未上架模型一律直接忽略、禁止输出！
   - 若文档使用斜杠/简写合并多个型号（如 "model-480p / 720p" 或 "foo / -480p"），请严格对齐到权威清单里的精确模型名，并在该条附加 "source_label" 填写文档原文里出现的基础名。
   - 若清单中的某个模型在文档里未写明确价格、或写着"按现网标准计费"，直接跳过，不要输出。
3. 仅提取以下 4 种计费方式之一：
   - per_request: 固定按次/按张/按首，字段 {"model","category","billing":"per_request","price":数字,"excerpt":"原文片段"}
   - per_second: 单一按秒计费，字段 {"model","category":"video","billing":"per_second","price":数字,"excerpt":"原文片段"}
   - per_second_res: 按分辨率每秒计费，字段 {"model","category":"video","billing":"per_second_res","tiers":{"720p":数字,"1080p":数字},"excerpt":"原文片段"}
   - token_ratio: 文本按 Token 计费，字段 {"model","category":"text","billing":"token_ratio","input_price_per_1m":数字,"output_price_per_1m":数字,"excerpt":"原文片段"}（若原文直接写模型倍率与补全倍率则用 "model_ratio" 与 "completion_ratio"）
4. category 只能是 "video" | "audio" | "image" | "text"。
5. 纯规格参数表（无价格）、写着"按现网计费"、或价格为 0 的模型直接跳过，不要输出。
6. 输出 JSON 格式必须为：{"models":[...]}。"""

_AI_AUDIT_PROMPT = """你是一个严格的 API 定价审计员。你会收到：
1. 文档原文；
2. 第一轮 AI 提取的候选价格表；
3. 程序确定性规则解析出的对照参考（可能不完整，仅供交叉核对）；
4. 可选的【上游分组在架模型清单（唯一权威白名单）】。

请把候选价格表逐条对照文档原文复检，检查以下致命错误：
- 若提供了【上游分组在架模型清单】，严禁输出不在该清单中的模型，并核对斜杠简写是否精确对齐到了清单中的真实模型名；
- 严禁把规格参数（如 4K、10种、4-45秒）当成价格；
- 严禁把按次(/次)误标成按秒(/秒)，或把按秒(/秒)误标成按次(/次)；
- 严禁把斜杠合并的多变体模型价格张冠李戴；
- 严禁遗漏清单中在文档有明确标价的模型或漏掉某个分辨率档位；
- 所有价格数字必须与原文完全一致，不得自行换算汇率。

只返回纯 JSON，格式必须为：
{"models":[...], "dropped":[{"model":"...","reason":"..."}], "fixed_count": 整数}
其中 "models" 为复检通过/修正后的最终完整模型数组（每项字段格式与提取要求完全一致，保留 excerpt 与 source_label）。"""


def normalize_ai_base_url(raw_url: str) -> str:
    """规范化用户填入的 OpenAI 兼容中转站地址，自动去除末尾 /v1/chat/completions、/v1/models 或 /v1。"""
    s = str(raw_url or "").strip().rstrip("/")
    for suffix in ("/v1/chat/completions", "/chat/completions", "/v1/models", "/models", "/v1"):
        if s.lower().endswith(suffix):
            s = s[: -len(suffix)].rstrip("/")
            break
    h = host(s)
    if s != "https://" + h:
        raise ValueError("AI 中转站地址必须是合法的公网 HTTPS 域名（如 https://api.example.com）")
    return s


def fetch_ai_models(base_url: str, api_key: str) -> list[str]:
    """SSRF-safe 调用中转站 GET /v1/models 获取该 API Key 可用的模型列表。"""
    clean_base = normalize_ai_base_url(base_url)
    key = str(api_key or "").strip()
    if not key:
        raise ValueError("请先填写中转站 API Key")
    req = http.Request(
        clean_base + "/v1/models",
        headers={
            "Authorization": "Bearer " + key,
            "Accept": "application/json",
            "User-Agent": "autosync-doc-ai/1",
        },
        method="GET",
    )
    deadline = time.monotonic() + 25
    try:
        with http.build_opener(
            NoRedirect(), http.ProxyHandler({}), PublicHTTPS()
        ).open(req, timeout=15) as res:
            body = bytearray()
            while True:
                part = res.read1(65536)
                if not part:
                    break
                body.extend(part)
                if len(body) > 2_097_152 or time.monotonic() > deadline:
                    raise RemoteError("模型列表响应超限或超时")
    except urllib.error.HTTPError as exc:
        exc.close()
        raise RemoteError(f"获取模型列表失败：HTTP {exc.code}（请检查中转站地址与 API Key）") from None
    except RemoteError:
        raise
    except (OSError, ValueError):
        raise RemoteError("连接中转站失败或被拒绝") from None

    try:
        obj = json.loads(body.decode("utf-8"))
    except ValueError:
        raise RemoteError("中转站 /v1/models 返回内容不是合法 JSON") from None
    raw_list = obj.get("data") if isinstance(obj, dict) else (obj if isinstance(obj, list) else None)
    if not isinstance(raw_list, list):
        raise RemoteError("中转站 /v1/models 缺少 data 模型列表")
    models: list[str] = []
    seen: set[str] = set()
    for item in raw_list:
        mid = ""
        if isinstance(item, dict):
            mid = str(item.get("id") or item.get("name") or "").strip()
        elif isinstance(item, str):
            mid = item.strip()
        if mid and len(mid) <= 128 and not any(c.isspace() for c in mid) and mid not in seen:
            seen.add(mid)
            models.append(mid)
    if not models:
        raise RemoteError("该 API Key 在 /v1/models 返回的可用模型为空")
    models.sort(key=str.lower)
    return models


def _strip_json_fences(text: str) -> str:
    s = (text or "").strip()
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", s, re.I)
    if m:
        return m.group(1).strip()
    start = s.find("{")
    end = s.rfind("}")
    if start != -1 and end > start:
        return s[start : end + 1]
    return s


def call_openai_compatible_json(
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_content: str,
) -> dict[str, Any]:
    """SSRF-safe 调用 OpenAI 兼容 /v1/chat/completions 并解析纯 JSON 响应。"""
    clean_base = normalize_ai_base_url(base_url)
    key = str(api_key or "").strip()
    if not key:
        raise ValueError("请先配置 AI 中转站 API Key")
    model_name = str(model or "").strip()
    if not model_name or len(model_name) > 128 or any(c.isspace() for c in model_name):
        raise ValueError("AI 模型名格式无效")

    payload = {
        "model": model_name,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
    }
    req = http.Request(
        clean_base + "/v1/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + key,
            "User-Agent": "autosync-doc-ai/1",
        },
        method="POST",
    )
    deadline = time.monotonic() + 75
    try:
        with http.build_opener(
            NoRedirect(), http.ProxyHandler({}), PublicHTTPS()
        ).open(req, timeout=60) as res:
            body = bytearray()
            while True:
                part = res.read1(65536)
                if not part:
                    break
                body.extend(part)
                if len(body) > 2_097_152 or time.monotonic() > deadline:
                    raise RemoteError("AI 接口响应超限或超时")
    except urllib.error.HTTPError as exc:
        exc.close()
        raise RemoteError(f"AI 中转站调用失败：HTTP {exc.code}") from None
    except RemoteError:
        raise
    except (OSError, ValueError):
        raise RemoteError("AI 中转站连接失败或被拒绝") from None

    try:
        resp = json.loads(body.decode("utf-8"))
        content = resp["choices"][0]["message"]["content"]
        if isinstance(content, list):
            content = "".join(
                str(p.get("text") or "") for p in content if isinstance(p, dict)
            )
        parsed = json.loads(_strip_json_fences(str(content)))
    except (KeyError, IndexError, TypeError, ValueError):
        raise RemoteError("AI 返回内容不是有效的 JSON 结构，请重试或更换模型") from None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("models"), list):
        raise RemoteError("AI 返回 JSON 缺少 models 列表")
    return parsed


def _entries_list_to_map(entries: list[Any]) -> dict[str, dict[str, Any]]:
    raw_models: dict[str, dict[str, Any]] = {}
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        m_name = str(entry.get("model") or entry.get("model_name") or "").strip()
        if m_name:
            raw_models[m_name] = dict(entry)
    return raw_models


def _format_scope_for_ai(allowed_model_groups: dict[str, list[str]]) -> str:
    by_group: dict[str, list[str]] = {}
    for m, gs in sorted(allowed_model_groups.items()):
        for g in gs or ["default"]:
            by_group.setdefault(g, []).append(m)
    lines = [
        f"【上游分组在架模型清单（唯一权威白名单，共 {len(allowed_model_groups)} 个；仅查清单内模型的价格，清单外未上架模型直接忽略）】"
    ]
    for g, ms in sorted(by_group.items()):
        lines.append(f"- 分组 {g}: {', '.join(sorted(ms))}")
    return "\n".join(lines)[:16_000]


def parse_with_ai_and_audit(
    raw_text: str,
    *,
    base_url: str,
    api_key: str,
    model: str,
    html_tables: list[list[list[str]]] | None = None,
    price_scale: float = 1.0,
    allowed_model_groups: dict[str, list[str]] | None = None,
    caller=None,
) -> dict[str, Any]:
    """
    三步 AI 文档解析与内部复检闭环：
      1) 第 1 轮 AI 定向查价（带上游分组在架模型清单，忽略未上架模型）；
      2) 第 2 轮 AI 内部比对复检（结合文档原文 + 程序确定性规则对照参考 + 权威清单）；
      3) 第 3 轮程序确定性硬过滤与硬复检（强白名单截断 + 原文数字核对 + 单位一致性核对 + 规则形态差异提示）。
    """
    fn = caller or call_openai_compatible_json
    doc_snippet = (raw_text or "")[:MAX_AI_INPUT_CHARS]

    # 对照基线：程序确定性规则解析（同样限定在上游在架清单内）
    det_ref = parse_deterministic(
        raw_text,
        html_tables=html_tables,
        price_scale=1.0,
        allowed_model_groups=allowed_model_groups,
    )
    det_map = {it["model"]: it["entry"] for it in det_ref["items"] if it["verified"]}
    scope_block = (
        "\n\n" + _format_scope_for_ai(allowed_model_groups)
        if allowed_model_groups is not None
        else ""
    )

    # 第 1 轮：AI 定向提取
    step1 = fn(
        base_url,
        api_key,
        model,
        _AI_EXTRACT_PROMPT,
        "请从以下文档原文中提取模型价格表（严格只输出 JSON）："
        + scope_block
        + "\n\n【文档原文】\n"
        + doc_snippet,
    )
    step1_models = step1.get("models") or []

    # 第 2 轮：AI 内部对照原文与权威清单复检
    audit_user_msg = (
        (scope_block.lstrip("\n") + "\n\n" if scope_block else "")
        + "【文档原文】\n"
        + doc_snippet
        + "\n\n【第一轮 AI 提取结果】\n"
        + json.dumps(step1_models, ensure_ascii=False)
        + "\n\n【程序确定性解析对照参考（可能不完整）】\n"
        + json.dumps(det_map, ensure_ascii=False)
        + "\n\n请逐条复检并返回最终 JSON："
    )
    step2 = fn(base_url, api_key, model, _AI_AUDIT_PROMPT, audit_user_msg)
    audited_raw = _entries_list_to_map(step2.get("models") or [])
    dropped = step2.get("dropped") if isinstance(step2.get("dropped"), list) else []
    fixed_count = int(step2.get("fixed_count") or 0) if isinstance(step2.get("fixed_count"), int) else 0

    # 第 3 轮：程序确定性硬过滤 + 硬复检（白名单截断 + 原文数字 + 单位一致性）
    source_nums = extract_source_number_set(raw_text)
    preview = _build_preview_items(
        raw_text,
        audited_raw,
        price_scale=price_scale,
        source_nums=source_nums,
        engine="ai_audited",
        allowed_model_groups=allowed_model_groups,
    )

    # 补充与确定性解析器的一致性标记（供审阅与日志）
    det_disagreements = 0
    for it in preview["items"]:
        m_name = it["model"]
        if m_name in det_map:
            det_entry = det_map[m_name]
            if det_entry.get("billing") != it["billing"]:
                det_disagreements += 1
                it["issues"].append(
                    f"与规则解析计费形态不一致（规则={det_entry.get('billing')}，AI={it['billing']}）"
                )
                it["verified"] = False

    preview["verified_count"] = sum(1 for x in preview["items"] if x["verified"])
    preview["unverified_count"] = sum(1 for x in preview["items"] if not x["verified"])
    preview["doc_hash"] = compute_doc_hash(
        raw_text,
        allowed_models=allowed_model_groups.keys() if allowed_model_groups is not None else None,
    )
    preview["audit_summary"] = {
        "round1_count": len(step1_models),
        "round2_count": len(audited_raw),
        "ai_fixed_count": fixed_count,
        "ai_dropped_count": len(dropped),
        "det_ref_count": len(det_map),
        "det_disagreements": det_disagreements,
        "ignored_unlisted_count": preview.get("ignored_unlisted_count", 0),
        "verified_count": preview["verified_count"],
        "unverified_count": preview["unverified_count"],
    }
    return preview


def collect_upstream_group_models(
    u: dict[str, Any],
    db=None,
    vault=None,
    *,
    parsed_api: dict[str, Any] | None = None,
    pricing_fetcher=None,
    models_fetcher=None,
) -> dict[str, Any]:
    """
    先拉取上游各分组的真实在架可用模型清单，作为文档查价的权威白名单（方案 A）：
      1) 若该上游已录入未排除分组的加密 API Key：逐组调用上游 /v1/models 获取该分组真实可调用模型
         （单个分组 /v1/models 失败时降级用 /api/pricing 中该分组 enable_groups 补全并记告警）；
      2) 若尚未录入任何分组 Key：自动退而拉取上游公开 /api/pricing 中所有未排除分组的在架模型，
         并返回清晰提示建议录入分组 Key 以精确按已配分组过滤；
      3) 若无法连上上游且没有任何可用分组 Key：抛出 RemoteError 阻断盲抓。
    """
    code = str(u.get("code") or "").strip()
    exclude_groups = set(u.get("exclude_groups") or [])
    exclude_models = set(u.get("exclude_models") or [])
    warnings: list[str] = []

    saved_group_keys: dict[str, str] = {}
    if db is not None and vault is not None and code:
        for row in db.execute(
            "SELECT upstream_group FROM upstream_tokens WHERE upstream_code=?",
            (code,),
        ):
            g = str(row[0] or "").strip()
            if not g or g in exclude_groups:
                continue
            try:
                sk = vault.get(u, g)
            except ValueError:
                sk = None
            if sk:
                saved_group_keys[g] = sk

    api_data = parsed_api
    pricing_err = ""
    if api_data is None:
        try:
            if pricing_fetcher is not None:
                api_data = pricing_fetcher(u)
            else:
                raw_pricing = Client(u).call(u.get("pricing_path") or "/api/pricing", raw=True)
                api_data = parse_upstream_pricing(raw_pricing)
        except Exception as exc:  # noqa: BLE001
            pricing_err = type(exc).__name__
            api_data = None

    model_groups: dict[str, list[str]] = {}
    covered_groups: set[str] = set()
    scope_notice = ""

    if saved_group_keys:
        scope_mode = "configured_groups"
        fetch_models_fn = models_fetcher or fetch_ai_models
        api_models = (api_data or {}).get("models") or {}
        for g in sorted(saved_group_keys):
            sk = saved_group_keys[g]
            grp_models: list[str] = []
            try:
                grp_models = list(fetch_models_fn(u["base_url"], sk))
            except Exception:  # noqa: BLE001
                grp_models = [
                    m
                    for m, info in api_models.items()
                    if g in (info.get("enable_groups") or [])
                ]
                if grp_models:
                    warnings.append(
                        f"分组 {g} 调用 /v1/models 失败，已降级使用 /api/pricing 分组清单"
                    )
                else:
                    warnings.append(f"分组 {g} 拉取可用模型失败")
            if grp_models:
                covered_groups.add(g)
                for m in grp_models:
                    ms = str(m or "").strip()
                    if not ms or ms in exclude_models:
                        continue
                    model_groups.setdefault(ms, []).append(g)
        if not model_groups:
            raise RemoteError(
                "无法从已配分组拉取可用模型清单，请先在「渠道与分组」检查上游地址、网络连通性或分组 Key 是否有效"
            )
    else:
        scope_mode = "pricing_all_groups"
        if not api_data or not isinstance(api_data.get("models"), dict):
            detail = f"（{pricing_err}）" if pricing_err else ""
            raise RemoteError(
                f"无法拉取该上游的公开分组与在架模型清单{detail}，请先在「渠道与分组」确认上游地址、网络连通性或录入分组 Key"
            )
        for m, info in api_data["models"].items():
            ms = str(m or "").strip()
            if not ms or ms in exclude_models:
                continue
            gs = sorted(
                {
                    str(g).strip()
                    for g in (info.get("enable_groups") or [])
                    if str(g).strip() and str(g).strip() not in exclude_groups
                }
            )
            if not gs:
                continue
            covered_groups.update(gs)
            model_groups[ms] = gs
        if not model_groups:
            raise ValueError(
                "上游 /api/pricing 中未发现未排除分组的在架模型，请先在「渠道与分组」核对分组配置"
            )
        scope_notice = (
            "当前尚未录入分组 Key，暂按上游 /api/pricing 未排除分组的在架模型查价；"
            "录入分组 Key 后将精确按已配分组的 /v1/models 清单过滤。"
        )

    clean_map = {m: sorted(set(gs)) for m, gs in sorted(model_groups.items())}
    return {
        "scope_mode": scope_mode,
        "groups": sorted(covered_groups),
        "model_groups": clean_map,
        "model_count": len(clean_map),
        "scope_notice": scope_notice,
        "warnings": warnings,
    }


# -------------------------
# 6. 外部价目表原子存储、AI 自动跟进刷新与严格校验（data/feeds/<code>.json）
# -------------------------


def _feed_path(folder: str | Path, code: str) -> Path:
    if not isinstance(code, str) or not _CODE_RE.fullmatch(code):
        raise ValueError("上游代号格式无效")
    base = (Path(folder).resolve() / "feeds").resolve()
    target = (base / f"{code}.json").resolve()
    if target.parent != base:
        raise ValueError("价目表路径非法")
    return target


def validate_feed_models(models: Any) -> dict[str, dict[str, Any]]:
    """严格校验待保存或加载的外部价目表 models 字典。"""
    if not isinstance(models, dict):
        raise ValueError("价目表 models 必须是对象")
    clean: dict[str, dict[str, Any]] = {}
    for m_name, raw in models.items():
        if not isinstance(raw, dict):
            raise ValueError(f"模型 {m_name} 价格条目格式无效")
        norm = normalize_entry(str(m_name), raw, price_scale=1.0)
        if norm is None:
            raise ValueError(f"模型 {m_name} 价格条目校验未通过")
        clean[str(m_name).strip()] = {
            k: v for k, v in norm.items() if not k.startswith("raw_")
        }
    return clean


def load_feed_meta(folder: str | Path, code: str) -> dict[str, Any] | None:
    path = _feed_path(folder, code)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        models = validate_feed_models(raw.get("models") or {})
        ps = float(raw.get("price_scale") or 1.0)
        return {
            "schema_version": int(raw.get("schema_version") or 1),
            "updated_at": int(raw.get("updated_at") or 0),
            "source_mode": str(raw.get("source_mode") or "table"),
            "source_url": str(raw.get("source_url") or ""),
            "price_scale": ps if (math.isfinite(ps) and ps > 0) else 1.0,
            "auto_sync": bool(raw.get("auto_sync", False)),
            "doc_hash": str(raw.get("doc_hash") or ""),
            "last_checked_at": int(raw.get("last_checked_at") or 0),
            "last_audit_summary": raw.get("last_audit_summary")
            if isinstance(raw.get("last_audit_summary"), dict)
            else None,
            "last_error": str(raw.get("last_error") or ""),
            "models": models,
        }
    except (OSError, ValueError, TypeError):
        return None


def load_feed_models(folder: str | Path, code: str) -> dict[str, dict[str, Any]]:
    meta = load_feed_meta(folder, code)
    return dict(meta["models"]) if meta else {}


def save_feed(
    folder: str | Path,
    code: str,
    models: dict[str, dict[str, Any]],
    *,
    source_mode: str | None = None,
    source_url: str | None = None,
    price_scale: float | None = None,
    merge: bool = False,
    auto_sync: bool | None = None,
    doc_hash: str | None = None,
    last_checked_at: int | None = None,
    last_audit_summary: dict[str, Any] | None = None,
    last_error: str | None = None,
) -> dict[str, Any]:
    path = _feed_path(folder, code)
    prev = load_feed_meta(folder, code)
    clean_new = validate_feed_models(models)
    if merge and prev:
        existing = dict(prev["models"])
        existing.update(clean_new)
        final_models = existing
    else:
        final_models = clean_new
    if len(final_models) > MAX_FEED_MODELS:
        raise ValueError(f"单上游外部价目表最多包含 {MAX_FEED_MODELS} 个模型")
    now_ts = int(time.time())
    eff_scale = (
        price_scale
        if (price_scale is not None and is_valid_positive_number(price_scale))
        else (prev["price_scale"] if prev else 1.0)
    )
    payload = {
        "schema_version": 1,
        "updated_at": now_ts,
        "source_mode": str(
            source_mode if source_mode is not None else (prev["source_mode"] if prev else "table")
        )[:32],
        "source_url": str(
            source_url if source_url is not None else (prev["source_url"] if prev else "")
        )[:512],
        "price_scale": round_num(eff_scale, 6),
        "auto_sync": bool(prev["auto_sync"] if (auto_sync is None and prev) else (auto_sync or False)),
        "doc_hash": str(prev["doc_hash"] if (doc_hash is None and prev) else (doc_hash or ""))[:128],
        "last_checked_at": int(
            last_checked_at
            if last_checked_at is not None
            else (now_ts if doc_hash else (prev["last_checked_at"] if prev else 0))
        ),
        "last_audit_summary": (
            last_audit_summary
            if last_audit_summary is not None
            else (prev["last_audit_summary"] if prev else None)
        ),
        "last_error": str(
            last_error
            if last_error is not None
            else (prev["last_error"] if prev else "")
        )[:240],
        "models": final_models,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{code}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return payload


def set_feed_auto_sync(
    folder: str | Path,
    code: str,
    *,
    auto_sync: bool,
    source_url: str | None = None,
    price_scale: float | None = None,
) -> dict[str, Any]:
    """配置或切换单上游的「定时巡检 AI 自动跟进」开关（支持首次尚未导入模型时预先开启）。"""
    prev = load_feed_meta(folder, code)
    final_url = str(source_url if source_url is not None else (prev["source_url"] if prev else "")).strip()
    if auto_sync:
        if not final_url:
            raise ValueError("开启定时 AI 自动跟进前，请先填写公开文档 HTTPS 网址")
        # 校验 URL 合法性（公网 HTTPS）
        parsed = urlsplit(final_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("文档地址必须是合法的公网 HTTPS URL")
        host(final_url)
    final_scale = (
        price_scale
        if (price_scale is not None and is_valid_positive_number(price_scale))
        else (prev["price_scale"] if prev else 1.0)
    )
    return save_feed(
        folder,
        code,
        prev["models"] if prev else {},
        source_mode=prev["source_mode"] if prev else "ai_audited",
        source_url=final_url,
        price_scale=final_scale,
        merge=False,
        auto_sync=bool(auto_sync),
        doc_hash=prev["doc_hash"] if (prev and final_url == prev["source_url"]) else "",
        last_error="",
    )


def delete_feed(folder: str | Path, code: str, model: str | None = None) -> dict[str, Any]:
    path = _feed_path(folder, code)
    if not path.exists():
        return {"deleted": False, "remaining": 0}
    if not model:
        path.unlink(missing_ok=True)
        return {"deleted": True, "remaining": 0}
    meta = load_feed_meta(folder, code)
    if not meta:
        path.unlink(missing_ok=True)
        return {"deleted": True, "remaining": 0}
    models = dict(meta["models"])
    existed = model in models
    models.pop(model, None)
    if not models and not meta["auto_sync"]:
        path.unlink(missing_ok=True)
        return {"deleted": existed, "remaining": 0}
    save_feed(
        folder,
        code,
        models,
        source_mode=meta["source_mode"],
        source_url=meta["source_url"],
        price_scale=meta["price_scale"],
        merge=False,
        auto_sync=meta["auto_sync"],
        doc_hash=meta["doc_hash"],
        last_checked_at=meta["last_checked_at"],
        last_audit_summary=meta["last_audit_summary"],
        last_error=meta["last_error"],
    )
    return {"deleted": existed, "remaining": len(models)}


# -------------------------
# 7. 全局 AI 中转站凭据（kv_settings + AES-256-GCM 密库）与定时巡检自动刷新
# -------------------------


def _doc_ai_aad(base_url: str) -> list[str]:
    return ["doc_ai", host(base_url)]


def get_doc_ai_status(db, vault, cfg: dict[str, Any]) -> dict[str, Any]:
    from ..storage.repo import get_setting

    saved_url = (get_setting(db, "doc_ai_base_url") or "").strip()
    base_url = saved_url or str((cfg.get("local_site") or {}).get("base_url") or "").strip()
    model = (get_setting(db, "doc_ai_model") or "").strip()
    key_source = "none"
    fingerprint = ""
    key_mismatch = False
    if base_url:
        try:
            val, fp = vault.get_named(DOC_AI_SECRET_KEY, _doc_ai_aad(base_url))
            if val:
                key_source = "vault"
                fingerprint = fp
        except ValueError:
            key_mismatch = True
    if key_source == "none":
        env_key = (os.environ.get("DOC_AI_API_KEY") or "").strip()
        if env_key:
            key_source = "env"
            fingerprint = "****" + env_key[-3:] if len(env_key) >= 4 else "****"
    return {
        "base_url": base_url,
        "model": model,
        "key_set": key_source != "none",
        "key_source": key_source,
        "key_fingerprint": fingerprint,
        "key_mismatch": key_mismatch,
    }


def resolve_doc_ai_credentials(
    db,
    vault,
    cfg: dict[str, Any],
    *,
    override_base_url: str = "",
    override_model: str = "",
    override_api_key: str = "",
    require_model: bool = True,
) -> tuple[str, str, str]:
    from ..storage.repo import get_setting

    raw_url = (
        str(override_base_url or "").strip()
        or (get_setting(db, "doc_ai_base_url") or "").strip()
        or str((cfg.get("local_site") or {}).get("base_url") or "").strip()
    )
    clean_base = normalize_ai_base_url(raw_url)
    model = (
        str(override_model or "").strip()
        or (get_setting(db, "doc_ai_model") or "").strip()
    )
    if require_model and not model:
        raise ValueError("尚未选择抓价 AI 模型，请先点击「获取模型」选择一个可用模型")
    api_key = str(override_api_key or "").strip()
    if not api_key:
        val, _ = vault.get_named(DOC_AI_SECRET_KEY, _doc_ai_aad(clean_base))
        if val:
            api_key = val
    if not api_key:
        api_key = (os.environ.get("DOC_AI_API_KEY") or "").strip()
    if not api_key:
        raise ValueError("尚未配置 AI 中转站 API Key，请先在「🤖 配置 AI 中转站」中录入并加密保存")
    return clean_base, model, api_key


def save_doc_ai_config(
    db,
    vault,
    *,
    base_url: str,
    model: str,
    api_key: str = "",
) -> dict[str, Any]:
    from ..storage.db import transaction
    from ..storage.repo import get_setting, set_setting

    clean_base = normalize_ai_base_url(base_url)
    clean_model = str(model or "").strip()
    if not clean_model or len(clean_model) > 128 or any(c.isspace() for c in clean_model):
        raise ValueError("AI 模型名格式无效")
    prev_url = (get_setting(db, "doc_ai_base_url") or "").strip()
    clean_key = str(api_key or "").strip()
    if not clean_key:
        # 未输入新 Key 时：若更换了中转站域名，旧密文 AAD 不再匹配，强制要求重新录入 Key
        if prev_url and prev_url != clean_base:
            raise ValueError("更换中转站地址后，请重新输入对应的 API Key（密文绑定域名 AAD）")
        existing, _ = vault.get_named(DOC_AI_SECRET_KEY, _doc_ai_aad(clean_base))
        if not existing and not (os.environ.get("DOC_AI_API_KEY") or "").strip():
            raise ValueError("首次保存 AI 中转站配置必须填写 API Key")
    set_setting(db, "doc_ai_base_url", clean_base)
    set_setting(db, "doc_ai_model", clean_model)
    if clean_key:
        with transaction(db):
            vault.put_named(DOC_AI_SECRET_KEY, _doc_ai_aad(clean_base), clean_key)
    return {"base_url": clean_base, "model": clean_model}


def clear_doc_ai_config(db, vault) -> None:
    from ..storage.db import transaction

    with transaction(db):
        vault.delete_named(DOC_AI_SECRET_KEY)
        db.execute("DELETE FROM kv_settings WHERE key IN ('doc_ai_base_url', 'doc_ai_model')")


def refresh_upstream_doc_feed(
    folder: str | Path,
    db,
    vault,
    cfg: dict[str, Any],
    code: str,
    *,
    dry: bool = False,
    force: bool = False,
    allowed_model_groups: dict[str, list[str]] | None = None,
    scope_info: dict[str, Any] | None = None,
    fetcher=None,
    ai_caller=None,
) -> dict[str, Any]:
    """
    定时巡检 / 同步前自动检查并刷新上游外部文档价：
      - 未开启 auto_sync 或无 source_url -> 直接返回现有 models（0 网络、0 AI）；
      - 拉取文档并算 SHA-256 联合指纹（文档正文 + 上游分组在架模型清单），未变化 -> 复用旧价目表（0 AI 调用）；
      - 文档或分组模型清单已变化 -> 走「AI 第 1 轮定向查价 → AI 第 2 轮内部复检 → 程序第 3 轮白名单截断与硬复检 + 防暴跌保护」；
      - 任何抓取/AI/复检异常 -> Fail-Closed 保留上一版旧价目表并记录告警，不覆盖线上。
    """
    meta = load_feed_meta(folder, code)
    if not meta or not meta["auto_sync"] or not meta["source_url"]:
        return {
            "status": "skipped",
            "models": dict(meta["models"]) if meta else {},
            "warnings": [],
        }

    old_models = dict(meta["models"])
    now_ts = int(time.time())
    fetch_fn = fetcher or fetch_doc_url
    try:
        raw_text, html_tables = fetch_fn(meta["source_url"])
    except Exception as exc:  # noqa: BLE001
        err = f"文档抓取失败: {type(exc).__name__}"
        if not dry:
            save_feed(folder, code, old_models, merge=False, last_checked_at=now_ts, last_error=err)
        return {
            "status": "failed",
            "error": err,
            "models": old_models,
            "warnings": [f"AI 文档巡检跳过（{err}），已沿用上一版文档价"],
        }

    new_hash = compute_doc_hash(
        raw_text,
        allowed_models=allowed_model_groups.keys() if allowed_model_groups is not None else None,
    )
    if not force and meta["doc_hash"] and new_hash == meta["doc_hash"]:
        if not dry:
            save_feed(folder, code, old_models, merge=False, last_checked_at=now_ts, last_error="")
        return {
            "status": "unchanged",
            "doc_hash": new_hash,
            "models": old_models,
            "warnings": [],
        }

    try:
        ai_base, ai_model, ai_key = resolve_doc_ai_credentials(db, vault, cfg)
        preview = parse_with_ai_and_audit(
            raw_text,
            base_url=ai_base,
            api_key=ai_key,
            model=ai_model,
            html_tables=html_tables,
            price_scale=meta["price_scale"],
            allowed_model_groups=allowed_model_groups,
            caller=ai_caller,
        )
    except Exception as exc:  # noqa: BLE001
        err = f"AI 提取复检失败: {exc}" if isinstance(exc, (ValueError, RemoteError)) else f"AI 提取复检失败: {type(exc).__name__}"
        if not dry:
            save_feed(folder, code, old_models, merge=False, last_checked_at=now_ts, last_error=err)
        return {
            "status": "failed",
            "error": err,
            "models": old_models,
            "warnings": [f"{err}，已沿用上一版文档价"],
        }

    verified_models = {
        it["model"]: it["entry"]
        for it in preview["items"]
        if it["verified"]
    }
    audit_summary = preview.get("audit_summary") or {}

    if not verified_models:
        err = "AI 复检后无通过原文核对的有效价格条目"
        if not dry:
            save_feed(
                folder,
                code,
                old_models,
                merge=False,
                last_checked_at=now_ts,
                last_audit_summary=audit_summary,
                last_error=err,
            )
        return {
            "status": "protected",
            "error": err,
            "models": old_models,
            "audit_summary": audit_summary,
            "warnings": [f"AI 文档复检保护拦截（{err}），已沿用上一版文档价"],
        }

    # 防模型数量暴跌保护（已有 >=4 个在架模型时，新结果不得骤降超过一半）
    old_in_scope_count = (
        sum(1 for m in old_models if m in allowed_model_groups)
        if allowed_model_groups is not None
        else len(old_models)
    )
    if not force and old_in_scope_count >= 4 and len(verified_models) < old_in_scope_count * 0.5:
        err = f"新提取核准模型数({len(verified_models)})较上一版在架数({old_in_scope_count})骤降超过 50%"
        if not dry:
            save_feed(
                folder,
                code,
                old_models,
                merge=False,
                last_checked_at=now_ts,
                last_audit_summary=audit_summary,
                last_error=err,
            )
        return {
            "status": "protected",
            "error": err,
            "models": old_models,
            "audit_summary": audit_summary,
            "warnings": [f"AI 文档复检防暴跌拦截（{err}），已沿用上一版文档价"],
        }

    if not dry:
        save_feed(
            folder,
            code,
            verified_models,
            source_mode="ai_audited",
            source_url=meta["source_url"],
            price_scale=meta["price_scale"],
            merge=False,
            auto_sync=True,
            doc_hash=new_hash,
            last_checked_at=now_ts,
            last_audit_summary=audit_summary,
            last_error="",
        )
    warns = list((scope_info or {}).get("warnings") or [])
    if preview["unverified_count"] > 0:
        warns.append(
            f"AI 文档更新已通过复检入库 {len(verified_models)} 个模型，另有 {preview['unverified_count']} 个未通过原文数字/单位核对已自动丢弃"
        )
    return {
        "status": "updated",
        "dry_run": bool(dry),
        "doc_hash": new_hash,
        "count": len(verified_models),
        "unverified_count": preview["unverified_count"],
        "ignored_unlisted_count": preview.get("ignored_unlisted_count", 0),
        "scope_mode": (scope_info or {}).get("scope_mode", ""),
        "audit_summary": audit_summary,
        "models": verified_models,
        "warnings": warns,
    }
