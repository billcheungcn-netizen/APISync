import hashlib
import re

from .security import host


def safe(u, s):
    words = set(host(u["base_url"]).split(".")[:-1]) - {
        "api",
        "www",
        "open",
        "gateway",
        "com",
        "net",
        "ai",
    }
    words.update(re.findall(r"[a-zA-Z]{3,}|[\u4e00-\u9fff]{2,}", u["internal_name"]))
    words.update(w.removesuffix("ai") for w in tuple(words) if len(w) > 4)
    if (
        not isinstance(s, str)
        or not s.strip()
        or re.search(r"[\x00-\x1f,\x7f]|\[autosync:", s, re.IGNORECASE)
        or any(w.casefold() in s.casefold() for w in words)
    ):
        raise ValueError("名称含上游标识或非法字符")
    return s


def local(u, kind, raw):
    group = kind == "group"
    limit = 64 if group else 128
    alias = u[kind + "_aliases"].get(raw)
    val = re.sub(r"[^\w.-]+", "-", raw).strip("-") if group else raw
    name = (
        alias
        if alias is not None
        else u["code"] + ("-" if group else u["model_prefix_separator"]) + val
    )
    if alias is None and (len(name) > limit or not val):
        name = name[: limit - 9] + "-" + hashlib.sha256(raw.encode()).hexdigest()[:8]
    if len(name) > limit or not re.fullmatch(
        r"[\w.-]+" if group else r"[a-zA-Z0-9][a-zA-Z0-9_./:@+-]*", name
    ):
        raise ValueError("别名过长或格式非法")
    return safe(u, name)


def channel_name(u, g):
    display = u["group_aliases"].get(g, g)
    return safe(
        u,
        u["channel_name_template"].format(
            public_name=u["public_name"], upstream_group=display
        ),
    )


def mapping(names):
    return {n: m for m, n in names.items() if n != m}
