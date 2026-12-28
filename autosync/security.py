import base64
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def host(url):
    p = urlsplit(url)
    if (
        p.scheme != "https"
        or p.netloc != p.hostname
        or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}", p.hostname or "")
        or p.fragment
        or any(c.isspace() or ord(c) < 32 for c in url)
        or "\\" in url
    ):
        raise ValueError("仅允许 HTTPS 域名")
    return p.hostname


def encode(x):
    return base64.b64encode(x).decode()


def decode(x):
    return base64.b64decode(x, validate=True)


def identity(u, g):
    purpose = "upstream_sk" if g else "upstream_access"
    ref = purpose + ":" + u["code"] + (":" + g if g else "")
    return ref, json.dumps(
        [u["code"], host(u["base_url"]), str(u["user_id"]), g, purpose],
        separators=(",", ":"),
    )


class Vault:
    def __init__(self, db, path="/run/secrets/vault.key"):
        key = Path(path).read_bytes()
        if len(key) != 32:
            raise ValueError("主密钥必须是 32 字节")
        self.aes = AESGCM(key)
        self.db = db

    def put(self, u, g, value):
        if (
            not re.fullmatch(r"[!-~]{8,1024}", value)
            or "*" in value
            or (g and not value.startswith("sk-"))
        ):
            raise ValueError("凭据格式无效")
        ref, aad = identity(u, g)
        nonce = os.urandom(12)
        cipher = self.aes.encrypt(nonce, value.encode(), aad.encode())
        self.db.execute(
            "INSERT OR REPLACE INTO secrets_vault VALUES(?,?,?,?,?,unixepoch())",
            (ref, encode(nonce), encode(cipher), aad, "****" + value[-3:]),
        )
        return ref

    def get(self, u, g=""):
        ref, aad = identity(u, g)
        row = self.db.execute(
            "SELECT nonce_b64,ciphertext_b64 FROM secrets_vault WHERE secret_key=?",
            (ref,),
        ).fetchone()
        if not row:
            return None
        try:
            return self.aes.decrypt(
                decode(row[0]), decode(row[1]), aad.encode()
            ).decode()
        except (InvalidTag, ValueError):
            raise ValueError("凭据身份不匹配，请重新录入") from None
