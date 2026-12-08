"""Tornado version-2 signed cookies.

Login stores ``sickchill_user`` with Tornado's ``set_secure_cookie``. This module
signs and checks that same byte format so those cookies still validate after the
web server no longer imports Tornado. Version 1 cookies are rejected.
"""

import base64
import hashlib
import hmac
import time
from collections.abc import Callable

_COOKIE_NAME = "sickchill_user"


def _utf8(value: str | bytes) -> bytes:
    if isinstance(value, bytes):
        return value
    return str(value).encode("utf-8")


def _format_field(value: str | bytes) -> bytes:
    # Tornado prefixes the character length for str and the byte length for bytes.
    return _utf8(f"{len(value)}:") + _utf8(value)


def _signature(secret: str | bytes, signed: bytes) -> bytes:
    digest = hmac.new(_utf8(secret), digestmod=hashlib.sha256)
    # HMAC-SHA256 is the Tornado version-2 cookie MAC. The payload can contain the API key.
    digest.update(_utf8(signed))  # lgtm[py/weak-sensitive-data-hashing]
    return _utf8(digest.hexdigest())


def create_signed_value(secret: str | bytes, name: str, value: str | bytes, clock: Callable[[], float] | None = None) -> bytes:
    """Return a Tornado version-2 signed cookie value."""
    if not secret:
        raise ValueError("A cookie secret is required to sign a value")
    timestamp = _utf8(str(int((clock or time.time)())))
    encoded = base64.b64encode(_utf8(value))
    to_sign = b"|".join(
        [
            b"2",
            _format_field("0"),
            _format_field(timestamp),
            _format_field(name),
            _format_field(encoded),
            b"",
        ]
    )
    return to_sign + _signature(secret, to_sign)


def _consume_field(rest: bytes) -> tuple[bytes, bytes]:
    length, _, rest = rest.partition(b":")
    size = int(length)
    field = rest[:size]
    if rest[size : size + 1] != b"|":
        raise ValueError("malformed v2 signed value field")
    return field, rest[size + 1 :]


def decode_signed_value(
    secret: str | bytes | None,
    name: str,
    value: str | bytes | None,
    max_age_days: float = 31,
    clock: Callable[[], float] | None = None,
) -> bytes | None:
    """Return the decoded cookie value, or None when the signature, name, or age fails."""
    if not secret or not value:
        return None
    raw = _utf8(value)
    if not raw.startswith(b"2|"):
        return None
    now = (clock or time.time)()
    try:
        rest = raw[2:]
        _key_version, rest = _consume_field(rest)
        timestamp_bytes, rest = _consume_field(rest)
        name_field, rest = _consume_field(rest)
        value_field, passed_sig = _consume_field(rest)
    except (ValueError, IndexError):
        return None
    signed = raw[: -len(passed_sig)]
    expected = _signature(secret, signed)
    if not hmac.compare_digest(passed_sig, expected):
        return None
    if name_field != _utf8(name):
        return None
    try:
        timestamp = int(timestamp_bytes)
    except ValueError:
        return None
    if timestamp < now - max_age_days * 86400:
        return None
    try:
        return base64.b64decode(value_field)
    except (ValueError, TypeError):
        return None


def read_user_cookie(secret: str | bytes | None, cookie_value: str | None, clock: Callable[[], float] | None = None) -> bytes | None:
    """Decode the ``sickchill_user`` cookie."""
    return decode_signed_value(secret, _COOKIE_NAME, cookie_value, clock=clock)
