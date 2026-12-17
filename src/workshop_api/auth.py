import os
import re
import secrets

from fastapi import Depends, HTTPException, Request

DEMO = os.getenv("LOCAL_DEMO") == "1"
if not DEMO and len(os.getenv("GATEWAY_TOKEN", "")) < 24:
    raise RuntimeError("Require trusted ingress")


def identity(req: Request):
    if DEMO:
        if req.client.host not in ("127.0.0.1", "::1", "testclient"):
            raise HTTPException(401)
        return ("2027/demo/local", "editor")
    supplied = req.headers.get("x-gateway-token", "")
    if not secrets.compare_digest(supplied.encode(), os.environ["GATEWAY_TOKEN"].encode()):
        raise HTTPException(401)
    key = req.headers.get("x-workshop-project", "")
    role = req.headers.get("x-workshop-role", "")
    if not re.fullmatch(
        r"[0-9]{4}/[a-zA-Z0-9_-]{1,64}/[a-zA-Z0-9_-]{1,64}", key
    ) or role not in ("editor", "judge"):
        raise HTTPException(401)
    return key, role


def editor(who=Depends(identity)):
    if who[1] != "editor":
        raise HTTPException(401)
    return who[0]
