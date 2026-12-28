import hashlib
import hmac
import json
import os
import threading
from contextlib import closing
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from sync import run

from ..clients.http_base import Client
from ..config import load
from ..log_buffer import LOG_BUFFER, get_logger
from ..security import Vault
from ..storage.db import connect
from ..storage.repo import channels
from .admin import (
    Notice,
    apply_doc_feed,
    change,
    clear_doc_ai_settings,
    delete_doc_feed,
    discover,
    full_dashboard,
    get_full_config,
    list_doc_ai_models,
    overview,
    preview_doc_feed,
    records,
    reset_miss,
    resolve_blocked_model,
    revision,
    rollback_snapshot,
    save_doc_ai_settings,
    save_full_config,
    test_webhook,
    toggle_doc_feed_auto_sync,
)
from .auth import SECURITY_HEADERS

log = get_logger("autosync.web")


def dashboard(path, u, keyfile, scheduled):
    code = u["code"]
    with closing(connect(Path(path).resolve().parent)) as db:
        v = Vault(db, keyfile)
        saved = {}
        for row in db.execute(
            "select upstream_group from upstream_tokens where upstream_code=?", (code,)
        ):
            g = row[0]
            try:
                saved[g] = bool(v.get(u, g))
            except ValueError:
                saved[g] = False
        known = channels(db, code)
        latest = None
        sync = None
        for row in db.execute(
            """select r.trigger,r.finished_at,s.summary_json from sync_runs r join sync_upstream_runs s on s.run_id=r.run_id where s.upstream_code=? and r.finished_at is not null order by r.run_id desc limit 100""",
            (code,),
        ):
            r = json.loads(row["summary_json"])
            if "candidates" not in r:
                continue
            if latest is None:
                latest = r
            if row["trigger"] != "dry" and r["status"] in ("ok", "protected"):
                sync = row["finished_at"]
                break
        candidates = (latest or {}).get("candidates", {})
        rows = []
        for g in sorted(
            set(saved) | set(known) | set(candidates), key=lambda g: (g not in saved, g)
        ):
            c = known.get(g, {})
            rows.append(
                {
                    "group": g,
                    "saved": saved.get(g, False),
                    "count": candidates.get(g, 0),
                    "channel": c.get("local_channel_name"),
                    "local": c.get("local_group"),
                    "state": c.get("status"),
                    "id": c.get("local_channel_id"),
                    "mapping": json.loads(c.get("last_models_json", "{}")),
                    "models": list(
                        json.loads(c.get("last_models_json", "{}")).values()
                    ),
                }
            )
        return dict(
            rows=rows,
            **records(db, code),
            last=sync,
            interval=load(path)["scheduler"]["interval_seconds"] if scheduled else 0,
            blocked=(latest or {}).get("blocked", {}),
            unsupported=(latest or {}).get("unsupported_names", 0),
        )


_MATCH_STATE = threading.local()


def match_group(u, g, key):
    _MATCH_STATE.reason = ""
    if (
        not g
        or not isinstance(key, str)
        or not key.startswith("sk-")
        or not key.isascii()
        or not key.isprintable()
        or any(c.isspace() for c in key)
    ):
        _MATCH_STATE.reason = "Key 格式无效：必须以 sk- 开头，且不能包含空格或非法字符。"
        return False
    api = Client(u)
    try:
        raw = api.call(u["pricing_path"], raw=True)
    except Exception as exc:  # noqa: BLE001
        _MATCH_STATE.reason = f"拉取上游分组清单失败（{type(exc).__name__}），请稍后重试。"
        return False
    if g not in raw["group_ratio"]:
        _MATCH_STATE.reason = f"上游定价接口中未找到分组「{g}」。"
        return False
    api.headers["Authorization"] = "Bearer " + key
    try:
        models_data = api.call("/v1/models")
        visible = {m["id"] for m in (models_data or []) if isinstance(m, dict) and m.get("id")}
    except Exception as exc:  # noqa: BLE001
        _MATCH_STATE.reason = f"使用该 Key 调用上游 /v1/models 核验失败（{exc}），请检查 Key 是否有效或已启用。"
        return False
    if not visible:
        _MATCH_STATE.reason = "该 Key 在上游 /v1/models 返回的可用模型为空，请确认 Key 已启用且未限制模型。"
        return False
    group_sets = {
        n: {m["model_name"] for m in raw["data"] if n in m["enable_groups"]}
        for n in raw["group_ratio"]
    }
    exact = [n for n, s in group_sets.items() if s == visible]
    if exact == [g]:
        return True
    if exact:
        _MATCH_STATE.reason = (
            f"该 Key 实际归属上游分组「{'、'.join(exact)}」，与当前所选「{g}」不匹配，未保存。"
        )
        return False
    expected = group_sets.get(g, set())
    missing = sorted(expected - visible)
    extra = sorted(visible - expected)
    if (
        not extra
        and expected
        and visible <= expected
        and len(visible) >= 2
        and len(visible) / len(expected) >= 0.8
    ):
        supersets = [n for n, s in group_sets.items() if visible <= s]
        if g in supersets and all(
            expected < group_sets[other] for other in supersets if other != g
        ):
            log.info(
                "[%s] 分组「%s」Key 唯一子集核验通过（%d/%d 个模型匹配，定价表多列 %d 个未在 /v1/models 返回的模型: %s）",
                u["code"],
                g,
                len(visible),
                len(expected),
                len(missing),
                ", ".join(missing[:5]) + ("…" if len(missing) > 5 else ""),
            )
            return True
    parts = [f"Key 可用模型({len(visible)}个)与分组「{g}」({len(expected)}个)不完全一致"]
    if missing:
        parts.append("缺少: " + ", ".join(missing[:5]) + ("…" if len(missing) > 5 else ""))
    if extra:
        parts.append("多出: " + ", ".join(extra[:5]) + ("…" if len(extra) > 5 else ""))
    _MATCH_STATE.reason = "；".join(parts) + "（未保存）。"
    return False


def csrf(token):
    return hashlib.sha256(("csrf:" + token).encode()).hexdigest()


def make_handler(
    path,
    auth,
    keyfile="/run/secrets/vault.key",
    scheduled=False,
    service=None,
    trust_proxy=False,
):
    class Handler(BaseHTTPRequestHandler):
        server_version = "autosync-console"
        sys_version = ""

        def log_message(self, *args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(30)

        def _client_ip(self):
            if trust_proxy:
                vals = self.headers.get_all("X-Forwarded-For") or []
                if vals:
                    hop = vals[-1].split(",")[-1].strip()[:64]
                    if hop:
                        return hop
            return self.client_address[0] if self.client_address else "unknown"

        def _session_token(self):
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get("session")
            return cookie.value if cookie else ""

        def _same_origin_ok(self):
            sfs = (self.headers.get("Sec-Fetch-Site") or "").lower()
            if sfs and sfs not in ("same-origin", "none"):
                return False
            origin = (self.headers.get("Origin") or "").strip()
            req_host = (self.headers.get("Host") or "").strip()
            return not (
                origin
                and req_host
                and urlparse(origin).netloc.lower() != req_host.lower()
            )

        def _service_state(self):
            if service is not None:
                return service.state_snapshot()
            cfg = load(path)
            return {
                "running": False,
                "current_mode": "",
                "scheduler_paused": not scheduled,
                "interval_seconds": cfg["scheduler"]["interval_seconds"],
                "next_run_in_seconds": cfg["scheduler"]["interval_seconds"]
                if scheduled
                else None,
                "last_run_at": None,
                "last_duration_ms": None,
                "last_error": None,
            }

        def send(self, obj, status=200, cookie=None, mime="application/json"):
            data = (
                obj
                if isinstance(obj, bytes)
                else json.dumps(obj, ensure_ascii=False).encode("utf-8")
            )
            self.send_response(status)
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if cookie is not None:
                max_age = "" if cookie else "; Max-Age=0"
                self.send_header(
                    "Set-Cookie",
                    "session="
                    + cookie
                    + "; HttpOnly; SameSite=Strict; Path=/"
                    + max_age
                    + ("; Secure" if os.getenv("COOKIE_SECURE") == "1" else ""),
                )
            self.end_headers()
            self.wfile.write(data)

        def _read_json(self, max_bytes=16384):
            n = int(self.headers.get("Content-Length", "0"))
            if (
                not 0 < n <= max_bytes
                or self.headers.get_content_type() != "application/json"
            ):
                return None
            return json.loads(self.rfile.read(n))

        def _require_auth_csrf(self):
            token = self._session_token()
            if not auth.validate_token(token) or not hmac.compare_digest(
                self.headers.get("X-CSRF", ""), csrf(token)
            ):
                return None
            return token

        def do_GET(self):
            parsed = urlparse(self.path)
            req_path = parsed.path
            qs = parse_qs(parsed.query)

            if req_path == "/favicon.ico":
                return self.send(b"", 204)
            if req_path == "/api/health":
                return self.send({"ok": True})
            if req_path == "/api/auth/status":
                token = self._session_token()
                if auth.validate_token(token):
                    return self.send({"authenticated": True, "csrf": csrf(token)})
                return self.send({"authenticated": False})

            static_file = {
                "/": "web_ui.html",
                "/index.html": "web_ui.html",
                "/app.js": "app.js",
                "/style.css": "style.css",
            }.get(req_path)
            if static_file:
                return self.send(
                    (Path(__file__).parent / "static" / static_file).read_bytes(),
                    mime="text/html"
                    if static_file.endswith("html")
                    else "text/css"
                    if static_file.endswith("css")
                    else "application/javascript",
                )

            token = self._session_token()
            if not auth.validate_token(token):
                return self.send({"error": "未登录或登录已过期"}, 401)

            try:
                if req_path == "/api/dashboard":
                    sel = (qs.get("code") or [None])[0]
                    return self.send(
                        full_dashboard(
                            path, keyfile, self._service_state(), selected_code=sel
                        )
                    )
                if req_path == "/api/config":
                    return self.send(get_full_config(path))
                if req_path == "/api/discover":
                    sel = (qs.get("code") or [None])[0]
                    return self.send(discover(path, keyfile, code=sel))
                return self.send({}, 404)
            except Notice as e:
                return self.send({"error": str(e)}, 409)
            except Exception:  # noqa: BLE001
                return self.send({"error": "读取数据失败，请查看控制台日志"}, 500)

        def do_PUT(self):
            parsed = urlparse(self.path)
            req_path = parsed.path
            if not self._same_origin_ok():
                return self.send({"error": "拒绝非同源请求"}, 403)
            if not self._require_auth_csrf():
                return self.send({"error": "登录已过期或 CSRF 校验失败"}, 403)
            try:
                data = self._read_json(max_bytes=262144)
                if data is None:
                    return self.send({"error": "请求体格式无效或超限"}, 400)
                if req_path == "/api/config":
                    updated = save_full_config(path, data)
                    if service is not None:
                        service.notify_config_changed()
                    return self.send(updated)
                return self.send({}, 404)
            except Notice as e:
                return self.send({"error": str(e)}, 409)
            except ValueError:
                return self.send(
                    {"error": "配置校验未通过，请检查倍率、域名、白名单及字段格式。"},
                    422,
                )
            except RuntimeError:
                return self.send({"error": "任务正在执行中，请稍后再试。"}, 409)
            except Exception:  # noqa: BLE001
                return self.send({"error": "保存配置失败，请检查配置与任务锁"}, 400)

        def do_POST(self):
            parsed = urlparse(self.path)
            req_path = parsed.path
            if not self._same_origin_ok():
                return self.send({"error": "拒绝非同源请求"}, 403)
            try:
                max_post = (
                    262144
                    if req_path in ("/api/doc-feed/preview", "/api/doc-feed/apply")
                    else 32768
                )
                data = self._read_json(max_bytes=max_post)
                if data is None:
                    return self.send({}, 400)
                if req_path in ("/login", "/api/login"):
                    ip = self._client_ip()
                    if auth.is_rate_limited(ip):
                        return self.send(
                            {"error": "密码错误次数过多，请 5 分钟后再试"}, 429
                        )
                    token = auth.verify_and_login(str(data.get("password") or ""), ip)
                    if not token:
                        return self.send({"error": "管理密码错误"}, 403)
                    users = [
                        {
                            k: u[k]
                            for k in (
                                "code",
                                "internal_name",
                                "access_mode",
                                "base_url",
                            )
                        }
                        for u in load(path)["upstreams"]
                    ]
                    log.info("管理员已登录总控台 (%s)", ip)
                    return self.send(
                        {"csrf": csrf(token), "users": users}, cookie=token
                    )

                token = self._require_auth_csrf()
                if not token:
                    return self.send({}, 403)

                if req_path in ("/logout", "/api/logout"):
                    auth.logout(token)
                    return self.send({}, cookie="")

                if req_path == "/overview":
                    sched_active = (
                        not service.scheduler_paused
                        if service is not None
                        else scheduled
                    )
                    return self.send(overview(path, keyfile, sched_active))

                if req_path in (
                    "/add",
                    "/edit",
                    "/rename",
                    "/stop",
                    "/release",
                    "/remove",
                    "/menu",
                ):
                    res = change(path, keyfile, req_path[1:], data)
                    if service is not None:
                        service.notify_config_changed()
                    return self.send(res)

                if req_path == "/status":
                    u = next(
                        x for x in load(path)["upstreams"] if x["code"] == data["code"]
                    )
                    sched_active = (
                        not service.scheduler_paused
                        if service is not None
                        else scheduled
                    )
                    return self.send(dashboard(path, u, keyfile, sched_active))

                if req_path == "/api/scheduler/toggle":
                    paused = data.get("paused")
                    if not isinstance(paused, bool):
                        return self.send({"error": "paused 参数必须是布尔值"}, 400)
                    if service is not None:
                        service.set_scheduler_paused(paused)
                        return self.send({"scheduler_paused": service.scheduler_paused})
                    from ..storage.repo import set_setting

                    with closing(connect(Path(path).resolve().parent)) as db:
                        set_setting(db, "scheduler_paused", "true" if paused else "false")
                    return self.send({"scheduler_paused": paused})

                if req_path == "/api/state/reset-miss":
                    clear_all = bool(data.get("clear_all", False))
                    return self.send(
                        reset_miss(
                            path,
                            code=data.get("code") or None,
                            group=data.get("group") or None,
                            model=data.get("model") or None,
                            clear_all=clear_all,
                        )
                    )

                if req_path == "/api/logs/clear":
                    LOG_BUFFER.clear()
                    return self.send({"cleared": True})

                if req_path == "/api/webhook/test":
                    return self.send(test_webhook(path))

                if req_path == "/api/rollback":
                    return self.send(rollback_snapshot(path, keyfile, data))

                if req_path == "/api/blocked/resolve":
                    res = resolve_blocked_model(path, keyfile, data)
                    if service is not None:
                        service.notify_config_changed()
                    return self.send(res)

                if req_path == "/api/doc-ai/save":
                    return self.send(save_doc_ai_settings(path, keyfile, data))

                if req_path == "/api/doc-ai/clear":
                    return self.send(clear_doc_ai_settings(path, keyfile, data))

                if req_path == "/api/doc-ai/models":
                    return self.send(list_doc_ai_models(path, keyfile, data))

                if req_path == "/api/doc-feed/preview":
                    return self.send(preview_doc_feed(path, data, keyfile=keyfile))

                if req_path == "/api/doc-feed/apply":
                    res = apply_doc_feed(path, data, keyfile=keyfile)
                    if service is not None:
                        service.notify_config_changed()
                    return self.send(res)

                if req_path == "/api/doc-feed/auto-sync":
                    res = toggle_doc_feed_auto_sync(path, keyfile, data)
                    if service is not None:
                        service.notify_config_changed()
                    return self.send(res)

                if req_path == "/api/doc-feed/delete":
                    res = delete_doc_feed(path, data)
                    if service is not None:
                        service.notify_config_changed()
                    return self.send(res)

                if req_path == "/api/sync/run":
                    dry_run = bool(data.get("dry_run", True))
                    force = bool(data.get("force", False))
                    billing = bool(data.get("billing", False))
                    code = data.get("code") or None
                    action = (
                        "billing"
                        if billing
                        else ("dry" if dry_run else ("force" if force else "once"))
                    )
                    if service is not None:
                        started, msg = service.trigger_async(
                            action, code=code, force=force, trigger="web"
                        )
                        return self.send(
                            {"ok": started, "message": msg},
                            200 if started else 409,
                        )
                    result = run(
                        path,
                        "once" if action == "force" else action,
                        code=code,
                        keyfile=keyfile,
                        trigger="web",
                        force=force,
                    )
                    return self.send({"ok": True, "message": "同步完成", "result": result})

                if req_path not in ("/secret", "/dry", "/once", "/billing", "/force"):
                    return self.send({}, 404)
                code = data.get("code")
                if not code:
                    return self.send({}, 400)
                cfg = load(path)
                u = next(x for x in cfg["upstreams"] if x["code"] == code)
                if data.get("revision", revision(cfg)) != revision(cfg):
                    return self.send({"error": "配置已变化，请刷新后再试。"}, 409)
                if req_path == "/secret":
                    if data["host"] != u["base_url"]:
                        return self.send({"error": "站点地址与当前配置不一致，请刷新页面后重试。"}, 409)
                    _MATCH_STATE.reason = ""
                    if (
                        data.get("group") or u["access_mode"] == "manual"
                    ) and not match_group(u, data.get("group"), data.get("secret")):
                        reason = getattr(_MATCH_STATE, "reason", "") or "Key 可用模型与所选分组不匹配，未保存。"
                        log.warning("[%s] 录入分组「%s」Key 校验未通过: %s", code, data.get("group") or "", reason)
                        return self.send({"error": reason}, 422)
                action_name = "once" if req_path == "/force" else req_path[1:]
                result = run(
                    path,
                    action_name,
                    code,
                    data.get("group", ""),
                    data.get("secret"),
                    keyfile=keyfile,
                    trigger="web",
                    expected=u,
                    force=bool(req_path == "/force" or data.get("force")),
                )
                if req_path == "/secret":
                    log.info("[%s] 已加密保存凭据 (分组: %s)", code, data.get("group") or "系统令牌")
                self.send(result)
            except Notice as e:
                self.send({"error": str(e)}, 409)
            except ValueError:
                self.send(
                    {
                        "error": "请检查代号、域名、倍率、密钥格式及名称是否重复或含上游品牌。"
                    },
                    422,
                )
            except RuntimeError:
                self.send({"error": "任务正在执行或上游未响应，请刷新后再试。"}, 409)
            except Exception:  # noqa: BLE001 - 服务边界禁止暴露远端正文
                self.send({"error": "请求失败，请检查配置、登录状态或任务锁"}, 400)

    return Handler
