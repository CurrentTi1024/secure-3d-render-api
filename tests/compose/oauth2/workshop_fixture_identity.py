"""Validate genuine local Dex ID tokens; never use in production."""
import asyncio
import os

import jwt

from workshop_api.platform.identity import OfficialClaims

ISSUER = os.getenv("OAUTH2_FIXTURE_ISSUER", "http://127.0.0.1:52981/dex")
AUDIENCE = "workshop-local"
IDENTITIES = {
    "local-fixture-member@example.test": "local-fixture-member",
    "local-fixture-ineligible@example.test": "local-fixture-ineligible",
    "local-fixture-multiteam@example.test": "local-fixture-multiteam",
    "local-fixture-admin@example.test": "local-fixture-admin",
}

def factory():
    if (
        os.getenv("WORKSHOP_ENV") != "development"
        or os.getenv("WORKSHOP_FIXTURE_MODE") != "1"
        or os.getenv("WORKSHOP_COMPOSE_LOCAL_STORAGE") != "1"
        or os.getenv("WORKSHOP_OAUTH2_FIXTURE") != "1"
    ):
        raise RuntimeError("Dex identity is restricted to the disposable OAuth Compose fixture.")
    jwks = jwt.PyJWKClient("http://dex:5556/dex/keys", timeout=3)

    def decode(candidate):
        try:
            key = jwks.get_signing_key_from_jwt(candidate).key
            claims = jwt.decode(candidate, key, algorithms=["RS256"], audience=AUDIENCE,
                                issuer=ISSUER, options={"require": ["exp", "iat", "sub", "email"]})
            nt = IDENTITIES.get(claims["email"])
            if nt and claims.get("email_verified") is True:
                return OfficialClaims(
                    nt, nt == "local-fixture-admin", name=claims.get("name") or nt
                )
        except (jwt.PyJWTError, ValueError, TypeError):
            return None
        return None

    async def verify(candidate):
        return await asyncio.to_thread(decode, candidate)
    return verify

