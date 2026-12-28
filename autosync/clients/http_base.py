import ipaddress
import json
import re
import socket
import time
import urllib.error
import urllib.request as http
from http.client import HTTPSConnection
from urllib.parse import urlencode

from ..security import host


class NoRedirect(http.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class RemoteError(RuntimeError):
    pass


def public_socket(address, timeout, source_address):
    name, port = address
    addresses = socket.getaddrinfo(name, port, type=socket.SOCK_STREAM)
    if not addresses or any(
        not ipaddress.ip_address(x[4][0]).is_global for x in addresses
    ):
        raise RemoteError("拒绝非公网地址")
    for _, _, _, _, addr in addresses:
        try:
            return socket.create_connection((addr[0], port), timeout, source_address)
        except OSError:
            continue
    raise RemoteError("站点连接失败")


class PublicConnection(HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = public_socket


class PublicHTTPS(http.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(PublicConnection, req)


class Client:
    def __init__(self, site, token=None):
        self.base = site["base_url"]
        if self.base != "https://" + host(self.base):
            raise ValueError("非法地址")
        self.headers = {"Content-Type": "application/json", "User-Agent": "autosync/2"}
        if token:
            self.headers.update(
                {
                    "New-Api-User": str(site["user_id"]),
                    "Authorization": "Bearer " + token,
                }
            )

    def call(self, path, data=None, method=None, *, raw=False, plain=False):
        if (
            not path.startswith("/")
            or path.startswith("//")
            or host(self.base + path) != host(self.base)
        ):
            raise ValueError("非法路径")
        req = http.Request(
            self.base + path,
            None if data is None else json.dumps(data, allow_nan=False).encode(),
            self.headers,
            method=method,
        )
        deadline = time.monotonic() + 35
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
                    if len(body) > 5242880 or time.monotonic() > deadline:
                        raise RemoteError("响应超限")
            if plain:
                return body.decode()
            obj = json.loads(body)
            if not isinstance(obj, dict) or obj.get("success", True) is not True:
                msg = ""
                if isinstance(obj, dict) and isinstance(obj.get("message"), str):
                    msg = re.sub(
                        r"sk-[A-Za-z0-9_-]{6,}", "sk-****", " ".join(obj["message"].split())
                    )[:160]
                raise RemoteError(f"接口拒绝请求: {msg}" if msg else "接口拒绝请求")
            return obj if raw else obj.get("data")
        except urllib.error.HTTPError as exc:
            exc.close()
            raise RemoteError(f"HTTP {exc.code}") from None
        except (OSError, ValueError):
            raise RemoteError("连接或响应异常") from None

    def pages(self, path, **filters):
        rows = []
        total = None
        for p in range(1, 1001):
            data = self.call(
                path + "?" + urlencode(dict(p=p, page_size=100, **filters))
            )
            if total is None:
                total = data["total"]
            items = data["items"]
            if (
                data["page"] != p
                or data["total"] != total
                or not isinstance(items, list)
            ):
                break
            rows.extend(items)
            if len(rows) == total and len({x["id"] for x in rows}) == total:
                return rows
            if not items or len(rows) >= total:
                break
        raise RemoteError("分页不完整或发生变化")

    def unit(self):
        n = self.call("/api/status")["quota_per_unit"]
        if type(n) not in (int, float) or not 0 < n < float("inf"):
            raise RemoteError("额度单位无效")
        return n
