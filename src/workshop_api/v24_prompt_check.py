"""Private, bounded Text2CAD quality check transport (no generation admission)."""

import asyncio
import os
import ssl
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

from .generation_input import strict_json
from .internal_auth import configured_key, validate_key

LOCALES = frozenset(
    {
        "zh-TW",
        "en-US",
        "ja-JP",
        "ko-KR",
        "vi-VN",
        "th-TH",
        "id-ID",
        "hi-IN",
        "ar-SA",
        "fr-FR",
        "de-DE",
        "es-ES",
        "pt-BR",
        "it-IT",
        "nl-NL",
        "pl-PL",
        "tr-TR",
        "ru-RU",
    }
)
MAX_RESPONSE = 64 * 1024
PROMPT_CHECK_DEADLINE_SECONDS = 300
MAX_PROMPT_CHECK_DEADLINE_SECONDS = 900


def configured_prompt_check_deadline():
    raw = os.getenv("WORKSHOP_PROMPT_CHECK_TIMEOUT_SECONDS", str(PROMPT_CHECK_DEADLINE_SECONDS))
    if (
        not raw.isascii()
        or not raw.isdecimal()
        or raw.startswith("0")
        or len(raw) > 3
        or not 1 <= int(raw) <= MAX_PROMPT_CHECK_DEADLINE_SECONDS
    ):
        raise ValueError(
            "WORKSHOP_PROMPT_CHECK_TIMEOUT_SECONDS must be an integer from 1 to 900."
        )
    return int(raw)


MAX_HISTORY = 32000
MAX_TURNS = 129


def valid_content(content):
    return (
        isinstance(content, str)
        and bool(content.strip())
        and len(content) <= MAX_HISTORY
        and not any(
            (ord(ch) < 32 and ch not in "\t\n\r")
            or ord(ch) == 127
            or 0xD800 <= ord(ch) <= 0xDFFF
            for ch in content
        )
    )


def validate_messages(messages):
    if (
        not isinstance(messages, list)
        or not 1 <= len(messages) <= MAX_TURNS
        or len(messages) % 2 != 1
        or any(
            not isinstance(item, dict)
            or set(item) != {"role", "content"}
            or item["role"] != ("user" if i % 2 == 0 else "assistant")
            or not valid_content(item["content"])
            for i, item in enumerate(messages)
        )
        or sum(len(item["content"]) for item in messages) > MAX_HISTORY
    ):
        raise HTTPException(422, "Invalid conversation history or history limit exceeded.")
    return messages


def validate_verdict(data):
    if (
        not isinstance(data, dict)
        or set(data) != {"stage", "passed", "feedback"}
        or type(data["passed"]) is not bool
        or data["stage"] not in ("question", "confirm", "passed")
        or data["passed"] != (data["stage"] == "passed")
        or (data["passed"] and data["feedback"] != "")
        or (not data["passed"] and not valid_content(data["feedback"]))
    ):
        raise HTTPException(503, "Description quality check returned an invalid result.")
    return data


class PromptChecker:
    def __init__(
        self,
        origin,
        *,
        api_key=None,
        allow_loopback=False,
        allow_compose_fixture=False,
        ca_file=None,
        client=None,
        deadline_seconds=PROMPT_CHECK_DEADLINE_SECONDS,
    ):
        p = urlsplit(origin)
        if (
            p.scheme not in {"http", "https"}
            or not p.hostname
            or p.port is not None
            and not 1 <= p.port <= 65535
            or p.path not in {"", "/"}
            or p.query
            or p.fragment
            or p.username
            or p.password
            or p.scheme == "http"
            and not (
                (allow_loopback and p.hostname in {"127.0.0.1", "localhost", "::1"})
                or (allow_compose_fixture and p.hostname == "text-fixture" and p.port == 8080)
            )
            or not 0 < deadline_seconds <= MAX_PROMPT_CHECK_DEADLINE_SECONDS
        ):
            raise ValueError("Invalid Text2CAD prompt-check private origin or deadline.")
        self.api_key = configured_key("WORKSHOP_INTERNAL_API_KEY") if api_key is None else validate_key(api_key, name="WORKSHOP_INTERNAL_API_KEY")
        self.url = origin.rstrip("/") + "/api/text2cad/v1/generation/prompt-check"
        self.deadline_seconds = deadline_seconds
        self._owned = client is None
        self.client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(
                deadline_seconds,
                connect=min(5, deadline_seconds),
                pool=min(1, deadline_seconds),
            ),
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=4),
            trust_env=False,
            follow_redirects=False,
            verify=ssl.create_default_context(cafile=ca_file) if ca_file else True,
        )

    async def check(self, request_id, messages, locale=None):
        payload = {"requestId": str(request_id), "messages": validate_messages(messages)}
        if locale is not None:
            payload["locale"] = locale
        try:
            async with asyncio.timeout(self.deadline_seconds):
                request = self.client.build_request(
                    "POST", self.url, json=payload, headers={"Accept-Encoding": "identity"}
                )
                for header in (
                    "Authorization",
                    "Cookie",
                    "X-Workspace-Id",
                    "X-Expected-Workspace-Id",
                    "X-Workshop",
                    "Proxy-Authorization",
                    "X-API-Key",
                    "X-Provider-Source",
                ):
                    request.headers.pop(header, None)
                request.headers["X-API-Key"] = self.api_key
                response = await self.client.send(
                    request, stream=True, auth=None, follow_redirects=False
                )
                try:
                    types = response.headers.get_list("content-type")
                    lengths = response.headers.get_list("content-length")
                    if (
                        response.status_code != 200
                        or len(types) != 1
                        or types[0].split(";", 1)[0].strip().lower() != "application/json"
                        or response.headers.get_list("content-encoding")
                        not in ([], ["identity"])
                        or lengths
                        and (
                            len(lengths) != 1
                            or len(lengths[0]) > 9
                            or not lengths[0].isascii()
                            or not lengths[0].isdigit()
                            or not 0 < int(lengths[0]) <= MAX_RESPONSE
                        )
                    ):
                        raise ValueError("Unexpected upstream response.")
                    body = bytearray()
                    async for part in response.aiter_bytes():
                        if len(part) > MAX_RESPONSE - len(body):
                            raise ValueError("Oversize upstream response.")
                        body.extend(part)
                    if lengths and len(body) != int(lengths[0]):
                        raise ValueError("Truncated upstream response.")
                    result = strict_json(body)
                finally:
                    await response.aclose()
            if (
                not isinstance(result, dict)
                or set(result) != {"code", "message", "data"}
                or type(result["code"]) is not int
                or result["code"] != 0
                or result["message"] != "Success"
            ):
                raise ValueError("Unexpected upstream envelope.")
            return validate_verdict(result["data"])
        except (TimeoutError, httpx.TimeoutException):
            raise HTTPException(504, "Description quality check timed out.") from None
        except (httpx.HTTPError, HTTPException, ValueError, OverflowError, RecursionError):
            raise HTTPException(
                503, "Description quality check is temporarily unavailable."
            ) from None

    async def aclose(self):
        if self._owned:
            await self.client.aclose()
