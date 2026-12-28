import hashlib
import json
from copy import deepcopy

from ..clients.local_newapi import MENU
from ..storage.db import transaction
from ..storage.repo import losses
from .pricing_guard import REQUIRED_LOCAL_OPTIONS as PRICES
from .pricing_guard import _build_ordered_option_steps


def groups_ok(opts, groups):
    for overrides in opts["GroupGroupRatio"].values():
        if not isinstance(overrides, dict) or set(overrides) & set(groups):
            raise ValueError("GroupGroupRatio 覆盖")


def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()


class Writer:
    def __init__(self, db, site, code, run):
        self.db, self.site, self.code, self.run = db, site, code, run

    def owned(self):
        return {
            (x["option_name"], x["option_key"]): x
            for x in self.db.execute("SELECT * FROM managed_option_keys")
        }

    def validate(self, current, changes):
        owners = self.owned()
        for (k, n), (origin, value) in changes.items():
            row = owners.get((k, n))
            if row:
                if row["upstream_code"] != self.code or row["origin"] != origin:
                    raise ValueError("选项归属冲突")
                if k != MENU and json.loads(row["expected"]) != current[k].get(n):
                    raise ValueError("价格已人工修改")
            elif n in current[k] or value is None:
                raise ValueError("禁止修改非受管键")

    def apply(self, changes, current=None):
        if not changes:
            return
        if current is None:
            current = self.site.options()
        self.validate(current, changes)
        target = deepcopy(current)
        for (k, n), (_, v) in changes.items():
            if v is None:
                target[k].pop(n, None)
            else:
                target[k][n] = v
        steps, _ = _build_ordered_option_steps(
            {k: current[k] for k in PRICES}, {k: target[k] for k in PRICES}
        )
        if target[MENU] != current[MENU]:
            steps.append({"key": MENU, "value": target[MENU]})
        for step in steps:
            k = step["key"]
            delta = {
                n: [origin, current[k].get(n), step["value"].get(n)]
                for (opt, n), (origin, _) in changes.items()
                if opt == k and current[k].get(n) != step["value"].get(n)
            }
            if not delta:
                continue
            if self.site.options() != current:
                raise ValueError("写入前选项已变化")
            payload = json.dumps([k, delta], allow_nan=False)
            i = self.db.execute(
                "INSERT INTO option_snapshots(run_id,upstream_code,managed_keys_snapshot_json,sha256,write_state) VALUES(?,?,?,?,'pending')",
                (self.run, self.code, payload, digest(payload)),
            ).lastrowid
            self.site.put(k, step["value"])
            current[k] = step["value"]
            if self.site.options() != current:
                raise ValueError("价格回读不符")
            self.finish(i, k, delta)
        return current

    def finish(self, i, k, delta):
        with transaction(self.db):
            for n, (origin, _, v) in delta.items():
                if v is None:
                    self.db.execute(
                        "DELETE FROM managed_option_keys WHERE option_name=? AND option_key=? AND upstream_code=?",
                        (k, n, self.code),
                    )
                else:
                    self.db.execute(
                        "INSERT OR REPLACE INTO managed_option_keys VALUES(?,?,?,?,?,unixepoch())",
                        (k, n, self.code, origin, json.dumps(v)),
                    )
            self.db.execute(
                "UPDATE option_snapshots SET write_state='done' WHERE snapshot_id=?",
                (i,),
            )

    def recover(self):
        for r in self.db.execute(
            "SELECT * FROM option_snapshots WHERE upstream_code=? AND write_state='pending'",
            (self.code,),
        ).fetchall():
            k, delta = unpack(r)
            now = self.site.options()[k]
            owners = self.owned()
            for n, (origin, _, _) in delta.items():
                row = owners.get((k, n))
                if row and (
                    row["upstream_code"] != self.code or row["origin"] != origin
                ):
                    raise ValueError("快照归属变化")
            if all(now.get(n) == v[2] for n, v in delta.items()):
                self.finish(r["snapshot_id"], k, delta)
            elif all(now.get(n) == v[1] for n, v in delta.items()):
                self.db.execute(
                    "UPDATE option_snapshots SET write_state='skipped' WHERE snapshot_id=?",
                    (r["snapshot_id"],),
                )
            else:
                raise ValueError("中断后选项发生变化")

    def rollback(self, i):
        r = self.db.execute(
            "SELECT * FROM option_snapshots WHERE snapshot_id=? AND upstream_code=? AND write_state='done'",
            (i, self.code),
        ).fetchone()
        if not r or losses(self.db, self.code):
            raise ValueError("快照不可用或存在隔离")
        k, delta = unpack(r)
        now = self.site.options()
        groups_ok(
            now,
            [
                r[0]
                for r in self.db.execute(
                    "SELECT local_group FROM managed_channels WHERE upstream_code=?",
                    (self.code,),
                )
            ],
        )
        if any(
            old is None or new is None or now[k].get(n) != new
            for n, (_, old, new) in delta.items()
        ):
            raise ValueError("仅支持归属和值未变的在管调价")
        self.apply(
            {(k, n): (origin, old) for n, (origin, old, _) in delta.items()}, now
        )


def unpack(r):
    payload = r["managed_keys_snapshot_json"]
    if r["sha256"] != digest(payload):
        raise ValueError("快照损坏")
    return json.loads(payload)
