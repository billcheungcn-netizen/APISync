"""通用文档读价引擎：确定性表格/JSON/CSV/Markdown解析 + 原文数字核对 + 外部价目表存储。"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import tempfile
import time
import urllib.error
import urllib.request as http
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..clients.http_base import NoRedirect, PublicHTTPS, RemoteError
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

MAX_DOC_CHARS = 120_000
MAX_FEED_MODELS = 2000
_CODE_RE = re.compile(r"^[a-z][a-z0-9]{1,9}$")

_VALID_CATEGORIES = ("video", "audio", "image", "text")
_VALID_BILLINGS = ("per_request", "per_second", "per_second_res", "token_ratio")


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


def verify_item_against_source(
    raw_text: str,
    model_name: str,
    raw_item: dict[str, Any],
    source_nums: set[str] | None = None,
) -> tuple[bool, list[str]]:
    """校验模型名和所有原始价格数字是否真实出现在文档原文中（防编造价格）。"""
    issues: list[str] = []
    if not raw_text:
        return False, ["缺少原文内容"]
    low_src = raw_text.lower()
    src_alias = str(raw_item.get("source_label") or "").strip().lower()
    name_found = model_name.lower() in low_src or (bool(src_alias) and src_alias in low_src)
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
        return {
            "category": "video" if category not in ("video", "audio") else category,
            "billing": "per_second_res",
            "tiers": ordered_tiers,
            "raw_tiers": raw_clean_tiers,
            "excerpt": excerpt,
        }

    if billing in ("per_second", "per_request"):
        raw_p = raw_item.get("price")
        if not is_valid_positive_number(raw_p):
            return None
        scaled_p = round_num(to_decimal(raw_p) * scale, 6)
        if not is_valid_positive_number(scaled_p):
            return None
        return {
            "category": category,
            "billing": billing,
            "price": scaled_p,
            "raw_price": round_num(raw_p, 6),
            "excerpt": excerpt,
        }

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
        return {
            "category": "text",
            "billing": "token_ratio",
            "model_ratio": mr,
            "completion_ratio": cr,
            "raw_input_1m": round_num(in_1m, 6),
            "raw_output_1m": round_num(out_1m, 6),
            "excerpt": excerpt,
        }

    mr_raw = raw_item.get("model_ratio")
    cr_raw = raw_item.get("completion_ratio")
    if is_valid_positive_number(mr_raw) and is_valid_positive_number(cr_raw):
        mr = round_num(to_decimal(mr_raw) * scale, 6)
        cr = round_num(cr_raw, 6)
        if not is_valid_positive_number(mr) or not is_valid_positive_number(cr):
            return None
        return {
            "category": "text",
            "billing": "token_ratio",
            "model_ratio": mr,
            "completion_ratio": cr,
            "excerpt": excerpt,
        }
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
) -> dict[str, dict[str, Any]]:
    """当一行含多个变体且定价列含多个分号分段时，按标签精确拆分到各变体模型。"""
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
    ordered_segs = sorted(seg_entries, key=lambda x: len(x[0]), reverse=True)
    matched: dict[str, dict[str, Any]] = {}
    for m_name, short_lbl in variants:
        m_low = m_name.lower()
        chosen = None
        for seg_lbl, seg_price in ordered_segs:
            if seg_lbl == short_lbl or m_low == seg_lbl:
                chosen = seg_price
                break
        if chosen is None:
            for seg_lbl, seg_price in ordered_segs:
                if m_low.endswith("-" + seg_lbl):
                    chosen = seg_price
                    break
        if chosen is not None:
            p = _parse_price_cell(chosen, m_name, cat_hint, unit_hint)
            if p is not None:
                p["source_label"] = variants[0][0]
                matched[m_name] = p
    # 如果首个基础模型没直接匹配到独立标签，但所有分段本身构成分辨率按秒阶梯（如 seedance-2.5-slow / -480p），
    # 让首个基础模型保留完整分辨率按秒价，其余按标签拆分。
    first_name = variants[0][0]
    if matched and first_name not in matched:
        full_p = _parse_price_cell(price_text, first_name, cat_hint, unit_hint)
        if full_p is not None and full_p.get("billing") == "per_second_res":
            full_p["source_label"] = first_name
            matched[first_name] = full_p
    return matched


def _parse_rows_to_models(rows: list[list[str]]) -> dict[str, dict[str, Any]]:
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
                    variants, price_txt, cat_hint, unit_hint, raw_m_cell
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
) -> dict[str, Any]:
    """引擎 A：确定性解析 JSON / HTML表格 / Markdown表格 / CSV / TSV / 结构化行文本。"""
    source_nums = extract_source_number_set(raw_text)
    raw_models: dict[str, dict[str, Any]] = {}
    detected_format = "table"

    json_models = _parse_json_feed(raw_text)
    if json_models:
        raw_models = json_models
        detected_format = "json"
    else:
        tables = list(html_tables or []) + _extract_markdown_and_delimited_tables(raw_text)
        for tbl in tables:
            raw_models.update(_parse_rows_to_models(tbl))
        if not raw_models:
            raw_models = _parse_free_lines(raw_text)
            detected_format = "lines"

    return _build_preview_items(
        raw_text,
        raw_models,
        price_scale=price_scale,
        source_nums=source_nums,
        engine=detected_format,
    )


def _build_preview_items(
    raw_text: str,
    raw_models: dict[str, dict[str, Any]],
    *,
    price_scale: float,
    source_nums: set[str],
    engine: str,
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    skipped: list[str] = []
    for m_name, raw_item in list(raw_models.items())[:MAX_FEED_MODELS]:
        norm = normalize_entry(m_name, raw_item, price_scale=price_scale)
        if norm is None:
            skipped.append(str(m_name))
            continue
        verified, issues = verify_item_against_source(
            raw_text, m_name, raw_item, source_nums=source_nums
        )
        items.append(
            {
                "model": m_name,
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
    }


# -------------------------
# 5. 外部价目表原子存储与严格校验（data/feeds/<code>.json）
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
        return {
            "schema_version": int(raw.get("schema_version") or 1),
            "updated_at": int(raw.get("updated_at") or 0),
            "source_mode": str(raw.get("source_mode") or "table"),
            "source_url": str(raw.get("source_url") or ""),
            "price_scale": float(raw.get("price_scale") or 1.0)
            if math.isfinite(float(raw.get("price_scale") or 1.0))
            else 1.0,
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
    source_mode: str = "table",
    source_url: str = "",
    price_scale: float = 1.0,
    merge: bool = False,
) -> dict[str, Any]:
    path = _feed_path(folder, code)
    clean_new = validate_feed_models(models)
    if merge:
        existing = load_feed_models(folder, code)
        existing.update(clean_new)
        final_models = existing
    else:
        final_models = clean_new
    if len(final_models) > MAX_FEED_MODELS:
        raise ValueError(f"单上游外部价目表最多包含 {MAX_FEED_MODELS} 个模型")
    payload = {
        "schema_version": 1,
        "updated_at": int(time.time()),
        "source_mode": str(source_mode or "table")[:32],
        "source_url": str(source_url or "")[:512],
        "price_scale": round_num(price_scale, 6) if is_valid_positive_number(price_scale) else 1.0,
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
    if not models:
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
    )
    return {"deleted": existed, "remaining": len(models)}
