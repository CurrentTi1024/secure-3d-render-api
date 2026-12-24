"""Explicit synthetic identity adapter for disposable Compose fixtures only."""

import hmac
import os

from workshop_api.platform.identity import OfficialClaims


def factory():
    if (
        os.getenv("WORKSHOP_FIXTURE_MODE") != "1"
        or os.getenv("WORKSHOP_COMPOSE_LOCAL_STORAGE") != "1"
    ):
        raise RuntimeError("Synthetic identity is restricted to isolated Compose fixtures.")
    token = os.environ["WORKSHOP_FIXTURE_TOKEN"]
    if (
        not 32 <= len(token) <= 512
        or not token.isascii()
        or any(not 33 <= ord(c) <= 126 for c in token)
        or "REPLACE" in token
    ):
        raise RuntimeError(
            "Configure a randomly generated synthetic fixture token (32+ characters)."
        )

    async def verify(candidate):
        if hmac.compare_digest(candidate, token):
            return OfficialClaims(
                "local-fixture-member", False, ("local-fixture-team",), "local-fixture-team"
            )
        return None

    return verify
