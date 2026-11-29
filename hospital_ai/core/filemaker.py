import base64
import codecs
from dataclasses import dataclass
import hmac
import json
import re
import unicodedata


KEY_ID = re.compile(r"[A-Za-z0-9_-]{1,40}")
BASE64URL = re.compile(r"[A-Za-z0-9_-]+")
NONCE = re.compile(r"[A-Za-z0-9_-]{16,128}")
MAX_TOKEN = 8192


class TokenError(Exception):
    pass


@dataclass(frozen=True)
class User:
    uid: str
    name: str
    depts: tuple[str, ...]
    role: str = "user"


@dataclass(frozen=True)
class Verified:
    user: User
    nonce: str
    expires: int
    dest: str | None


def read_keys(values):
    if not isinstance(values, dict):
        raise ValueError("FileMakerの鍵の設定は鍵IDと16進数の組で指定してください。")
    keys = {}
    for kid, key in values.items():
        if not isinstance(kid, str) or not KEY_ID.fullmatch(kid) or not isinstance(key, str):
            raise ValueError("FileMakerの鍵のIDと形式を確認してください。")
        try:
            raw = codecs.decode(key, "hex")
        except (ValueError, UnicodeError):
            raise ValueError("FileMakerの鍵には16進数を指定してください。") from None
        if len(raw) < 32:
            raise ValueError("FileMakerの鍵は32バイト以上で指定してください。")
        keys[kid] = raw
    return keys


def encode_part(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def sign(payload, key):
    return hmac.digest(key, payload.encode("ascii"), "sha256")


def make_token(fields, key):
    payload = encode_part(json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return payload + "." + encode_part(sign(payload, key))


def _decode(part):
    if not BASE64URL.fullmatch(part):
        raise ValueError()
    raw = base64.b64decode(part + "=" * (-len(part) % 4), altchars=b"-_", validate=True)
    if encode_part(raw) != part:
        raise ValueError()
    return raw


def _json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError()
    return result


def valid_text(value, length):
    return (isinstance(value, str) and 1 <= len(value) <= length and value == value.strip()
            and not any(unicodedata.category(char).startswith("C") for char in value))


def verify(token, keys, modules, now, ttl, skew):
    if not token:
        raise TokenError("missing")
    if not isinstance(token, str) or len(token) > MAX_TOKEN:
        raise TokenError("format")
    try:
        payload, signature = token.split(".")
        signature = _decode(signature)
        fields = json.loads(_decode(payload).decode("utf-8"), object_pairs_hook=_json_object)
        if len(signature) != 32 or not isinstance(fields, dict):
            raise ValueError()
        kid = fields.get("kid")
        if not isinstance(kid, str) or not KEY_ID.fullmatch(kid):
            raise ValueError()
    except (ValueError, UnicodeError, RecursionError):
        raise TokenError("format") from None
    key = keys.get(kid)
    if key is None:
        raise TokenError("key")
    if not hmac.compare_digest(sign(payload, key), signature):
        raise TokenError("signature")
    v, iat, uid, name, depts, role, nonce = (fields.get(field) for field in ("v", "iat", "uid", "name", "depts", "role", "nonce"))
    if (type(v) is not int or v != 1 or type(iat) is not int or not valid_text(uid, 128) or not valid_text(name, 160)
            or not isinstance(depts, list) or len(depts) > 40 or not all(valid_text(item, 64) for item in depts)
            or role not in ("user", "admin") or not isinstance(nonce, str) or not NONCE.fullmatch(nonce)):
        raise TokenError("format")
    if now > iat + ttl:
        raise TokenError("expired")
    if iat > now + skew:
        raise TokenError("future")
    dest = fields.get("dest")
    if "dest" in fields and (not isinstance(dest, str) or dest not in modules):
        raise TokenError("dest")
    return Verified(User(uid, name, tuple(dict.fromkeys(depts)), role), nonce, iat + ttl, dest)
