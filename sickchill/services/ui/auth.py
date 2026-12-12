"""The same four access rules as ``WebHandler.get_current_user``.

Password configured: signed ``sickchill_user`` cookie, Cloudflare Access JWT, or
HTTP basic auth. No password: local-network address.
"""

import base64
import binascii
import time
from secrets import compare_digest

from sickchill import logger, settings
from sickchill.helper import helpers
from sickchill.helper.signed_cookie import read_user_cookie

try:
    import jwt
    from jwt.algorithms import RSAAlgorithm
except (ImportError, Exception):
    jwt = None
    RSAAlgorithm = None


def _local_network(remote_ip: str | None) -> bool:
    if not remote_ip:
        return False
    try:
        return helpers.is_ip_local(remote_ip.rsplit("%", 1)[0])
    except ValueError:
        return False


def _basic_auth(authorization: str | None) -> bool:
    if not authorization or not authorization.startswith("Basic "):
        return False
    try:
        decoded = base64.decodebytes(authorization[6:].encode()).decode()
    except (binascii.Error, UnicodeError, ValueError):
        return False
    username, separator, password = decoded.partition(":")
    if not separator:
        return False
    # compare_digest rejects non-ASCII str. Bytes accept the same UTF-8 credentials.
    return compare_digest(username.encode(), settings.WEB_USERNAME.encode()) and compare_digest(password.encode(), settings.WEB_PASSWORD.encode())


_CF_KEY_TTL = 600
_CF_FAIL_TTL = 30
_cf_keys: dict = {"at": 0.0, "keys": None}


def _cloudflare_keys() -> list:
    """Certificate keys, cached so each authenticated request does not fetch them."""
    now = time.monotonic()
    cached = _cf_keys["keys"]
    # An empty list is a failed lookup. Retry that sooner than a successful key set.
    ttl = _CF_KEY_TTL if cached else _CF_FAIL_TTL
    if cached is not None and now - _cf_keys["at"] < ttl:
        return cached
    payload = helpers.getURL(f"{settings.CF_AUTH_DOMAIN}/cdn-cgi/access/certs", returns="json", timeout=10)
    keys = payload.get("keys") if isinstance(payload, dict) else None
    _cf_keys["at"] = now
    _cf_keys["keys"] = keys or []
    return _cf_keys["keys"]


def _cloudflare(cf_cookie: str | None, cf_assertion: str | None) -> bool:
    if not (settings.CF_AUTH_DOMAIN and settings.CF_POLICY_AUD and jwt):
        return False
    token = cf_cookie or cf_assertion
    if not token:
        return False
    for key in _cloudflare_keys():
        try:
            if jwt.decode(token, key=RSAAlgorithm.from_jwk(key), algorithms=["RS256"], audience=settings.CF_POLICY_AUD):
                return True
        except Exception as error:
            logger.debug(f"Cloudflare Access JWT was rejected: {error}")
    return False


def request_is_allowed(
    cookie_value: str | None,
    authorization: str | None,
    remote_ip: str | None,
    cf_cookie: str | None = None,
    cf_assertion: str | None = None,
) -> bool:
    """Return True when this request may see HTML or ``/api/ui``."""
    if settings.WEB_USERNAME and settings.WEB_PASSWORD:
        if read_user_cookie(settings.WEB_COOKIE_SECRET, cookie_value):
            return True
        if _cloudflare(cf_cookie, cf_assertion):
            return True
        return _basic_auth(authorization)
    return _local_network(remote_ip)
