"""Shared-key authentication for private Workshop service transports."""
import hmac
import os
import re

_HEADER = "x-api-key"
_KEY = re.compile(r"[A-Za-z0-9_-]{32,512}", re.ASCII)
_DEV_KEYS = {
    "IMAGE_CAD_BROWSER_API_KEY": "test-browser",
    "WORKSHOP_INTERNAL_API_KEY": "test-internal",
}


def environment(value=None):
    value = os.getenv("WORKSHOP_ENV", "production") if value is None else value
    if value not in {"development", "production"}:
        raise ValueError("WORKSHOP_ENV must be development or production.")
    return value


def validate_key(value, *, name=None, mode=None):
    mode = environment(mode)
    if not isinstance(value, str) or not (
        (mode == "development" and name in _DEV_KEYS and value == _DEV_KEYS[name])
        or (_KEY.fullmatch(value) and not value.startswith("REPLACE_"))
    ):
        raise ValueError("Invalid private service API key configuration.")
    return value


def configured_key(name):
    mode = environment()
    value = validate_key(os.getenv(name), name=name, mode=mode)
    # Containers receive only their own keys. If more than one is supplied,
    # reject accidental credential reuse in any environment.
    keys = [
        validate_key(os.environ[k], name=k, mode=mode)
        for k in _DEV_KEYS
        if os.getenv(k)
    ]
    if len(keys) != len(set(keys)):
        raise ValueError("Private and public service API keys must be distinct.")
    return value


def matches_key(headers, expected):
    values = headers.getlist(_HEADER)
    return (
        len(values) == 1
        and values[0].isascii()
        and len(values[0]) <= 512
        and hmac.compare_digest(values[0], expected)
    )
