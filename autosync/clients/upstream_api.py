from ..adapters.standard_newapi import parse
from ..models import NormalizedPricing
from .http_base import Client


class Upstream(Client):
    def collect(self, u):
        balance = None
        if u["access_mode"] == "auto":
            user = self.call("/api/user/self")
            if str(user["id"]) != u["user_id"]:
                raise ValueError("账号不匹配")
            balance = user["quota"] / self.unit()
        api = parse(self.call(u["pricing_path"], raw=True))
        return NormalizedPricing(api, {}, balance)

    def tokens(self):
        return self.pages("/api/token/")

    def create(self, name, g):
        self.call(
            "/api/token/",
            {"name": name, "group": g, "expired_time": -1, "unlimited_quota": True},
        )

    def reveal(self, i):
        return "sk-" + self.call(f"/api/token/{int(i)}/key", {})["key"].removeprefix(
            "sk-"
        )

    def logs(self, name, start, end):
        return self.pages(
            "/api/log/self",
            type=2,
            token_name=name,
            start_timestamp=start,
            end_timestamp=end,
        )
