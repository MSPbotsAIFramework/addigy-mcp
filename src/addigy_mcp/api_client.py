import asyncio
import base64
import json
import re
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpx

from ._json import error_envelope

_TIMEOUT = httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0)
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_MAX_RETRIES = 3
_MAX_BACKOFF_SECONDS = 20.0

# One shared connection pool for the process lifetime. No credentials are
# ever stored on it — api_key is passed per-request via headers, so this is
# safe to share across tenants/requests (see server.py's contextvar-based
# credential isolation, which is what actually keeps tenants apart).
_http_client: httpx.AsyncClient | None = None


def _get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None:
        _http_client = httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=True)
    return _http_client


class _RejectAllCookies(DefaultCookiePolicy):
    """No cookie is stored or sent: the pool is shared by every tenant."""

    def set_ok(self, cookie, request) -> bool:  # noqa: ANN001 - stdlib signature
        return False

    def return_ok(self, cookie, request) -> bool:  # noqa: ANN001 - stdlib signature
        return False


# Changes go through a client that never follows a redirect: a 3xx is not a confirmation.
_write_client: httpx.AsyncClient | None = None


def _get_write_client() -> httpx.AsyncClient:
    global _write_client
    if _write_client is None:
        _write_client = httpx.AsyncClient(
            timeout=_TIMEOUT, follow_redirects=False, cookies=CookieJar(policy=_RejectAllCookies())
        )
    return _write_client


# A write that failed this way never reached the vendor; any other failure without an answer may have.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
_RATE_LIMITED = "Not carried out: Addigy is rate limiting. Wait a moment, then send it again."
_READ_POSTS: list[re.Pattern] | None = None


def _is_read_post(path: str) -> bool:
    """POST operations that only query (the spec-generated read and restricted_read tools)."""
    global _READ_POSTS
    if _READ_POSTS is None:
        from .tools.generated_ops import OPS

        _READ_POSTS = [
            re.compile("^" + re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(o["path"])) + "$")
            for o in OPS
            if o["method"] == "POST" and o["cls"] in ("read", "restricted_read")
        ]
    return any(r.match(path) for r in _READ_POSTS)


# status_code -> (error code, retryable). status_code 0 means a network/
# connection-level failure (no response at all).
_STATUS_TO_CODE: dict[int, tuple[str, bool]] = {
    0: ("upstream_error", True),
    400: ("invalid_argument", False),
    401: ("unauthorized", False),
    403: ("unauthorized", False),
    404: ("not_found", False),
    422: ("invalid_argument", False),
    429: ("rate_limited", True),
}


def _classify(status_code: int) -> tuple[str, bool]:
    if status_code in _STATUS_TO_CODE:
        return _STATUS_TO_CODE[status_code]
    if status_code >= 500:
        return "upstream_error", True
    return "invalid_argument", False


class AddigyError(Exception):
    """``write`` marks a failed change: it is never reported as retryable (except a 429)."""

    def __init__(self, status_code: int, message: str, *, write: bool = False, refused: bool | None = None):
        self.status_code = status_code
        self.message = message
        self.write = write
        # True when Addigy is known not to have changed anything (a refusal or a request never sent)
        self.refused = refused
        super().__init__(f"Addigy API error {status_code}: {message}")

    @property
    def retryable(self) -> bool:
        return _classify(self.status_code)[1] and (not self.write or self.status_code == 429)

    def to_envelope(self) -> str:
        code, _ = _classify(self.status_code)
        if self.write and self.refused is False:
            code = "upstream_error"  # outcome unknown: not a bad-input error
        return error_envelope(code, self.message, self.retryable)


class AddigyClient:
    """Async httpx client wrapping the Addigy V2 REST API.

    Reuses the module-level connection pool (see _get_http_client) across
    every call made through this instance, rather than opening a new
    connection per request.
    """

    def __init__(self, api_key: str, base_url: str):
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self._api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _clean_params(self, params: dict | None) -> dict:
        if not params:
            return {}
        return {k: v for k, v in params.items() if v is not None}

    async def get(self, path: str, params: dict | None = None) -> Any:
        return await self._request("GET", path, params=params)

    async def post(self, path: str, json_body: Any = None, params: dict | None = None) -> Any:
        return await self._request("POST", path, params=params, json_body=json_body)

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: Any = None,
        form_body: dict | None = None,
        multipart_body: dict | None = None,
        content: Any = None,
        content_type: str | None = None,
        headers: dict[str, str] | None = None,
        side_effect: bool = False,
        **_unused: Any,
    ) -> Any:
        """Call used by the spec-generated tools. Reads are retried; a change is sent once, redirects are not followed."""
        method = method.upper()
        read = not side_effect and (method == "GET" or (method == "POST" and _is_read_post(path)))
        if read and form_body is None and multipart_body is None and content is None:
            result = await self._request(method, path, params=params, json_body=json_body, extra_headers=headers)
            return result
        return await self._send_once(
            method, path, params, json_body, form_body, multipart_body, content, content_type, headers
        )

    async def _send_once(
        self, method, path, params, json_body, form_body, multipart_body, content, content_type, extra_headers
    ) -> Any:
        url = f"{self._base_url}{path}"
        headers = {**(extra_headers or {}), **self._headers()}
        kwargs: dict[str, Any] = {}
        if form_body is not None:
            headers.pop("Content-Type", None)
            kwargs["data"] = {k: v if isinstance(v, str) else json.dumps(v) for k, v in form_body.items()}
        elif multipart_body is not None:
            headers.pop("Content-Type", None)  # httpx sets the multipart boundary
            files, data = {}, {}
            for key, val in multipart_body.items():
                if isinstance(val, dict) and "filename" in val and ("content" in val or "content_base64" in val):
                    raw = base64.b64decode(val["content_base64"]) if "content_base64" in val else str(val["content"]).encode()
                    files[key] = (val["filename"], raw, val.get("content_type") or "application/octet-stream")
                else:
                    data[key] = val if isinstance(val, str) else json.dumps(val)
            kwargs["data"], kwargs["files"] = data, files or None
            if not files:  # httpx only sends multipart when a file is present
                kwargs["files"] = {k: (None, v) for k, v in data.items()}
                kwargs.pop("data")
        elif content is not None:
            headers["Content-Type"] = content_type or "text/plain"
            kwargs["content"] = content if isinstance(content, (bytes, str)) else json.dumps(content)
        elif json_body is not None:
            kwargs["json"] = json_body
        query = self._clean_params(params)
        try:
            resp = await _get_write_client().request(method, url, headers=headers, params=query, **kwargs)
        except httpx.RequestError as e:
            if isinstance(e, _NOT_SENT):
                raise AddigyError(0, "Could not connect to Addigy. The request was not sent.", write=True, refused=True) from e
            raise self._unknown(0) from e
        if resp.status_code == 429:
            raise AddigyError(429, _RATE_LIMITED, write=True, refused=True)
        if resp.status_code >= 500 or resp.status_code == 408 or resp.status_code < 200 or 300 <= resp.status_code < 400:
            raise self._unknown(resp.status_code)
        if resp.status_code >= 400:
            raise AddigyError(resp.status_code, self._error_text(resp), write=True, refused=True)
        if resp.status_code == 204:
            return {"no_content": True}
        if not resp.content:
            raise self._unknown(resp.status_code)  # an empty 200 confirms nothing
        try:
            return resp.json()
        except ValueError:
            raise self._unknown(resp.status_code) from None

    @staticmethod
    def _unknown(status: int) -> AddigyError:
        what = f"Addigy answered HTTP {status}" if status else "Addigy did not answer"
        return AddigyError(
            status,
            f"Result unknown: {what}. The change may already have been carried out. "
            "Check in Addigy first; do not run it again before that.",
            write=True,
            refused=False,
        )

    @staticmethod
    def _error_text(resp: httpx.Response) -> str:
        try:
            detail = resp.json()
        except ValueError:
            return (resp.text or f"Addigy returned HTTP {resp.status_code}")[:500]
        if isinstance(detail, dict):
            return str(detail.get("message") or detail.get("error") or detail)[:500]
        return str(detail)[:500]

    async def _request(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        json_body: Any = None,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        client = _get_http_client()
        url = f"{self._base_url}{path}"
        headers = {**(extra_headers or {}), **self._headers()}
        params = self._clean_params(params)

        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES + 1):
            try:
                resp = await client.request(
                    method, url, headers=headers, params=params, json=json_body
                )
            except httpx.RequestError as e:
                last_exc = e
                if attempt < _MAX_RETRIES:
                    await asyncio.sleep(min(2**attempt, _MAX_BACKOFF_SECONDS))
                    continue
                raise AddigyError(0, f"{e or type(e).__name__} (url={url})") from e

            if resp.status_code in _RETRYABLE_STATUS and attempt < _MAX_RETRIES:
                delay = self._retry_delay(resp, attempt)
                await asyncio.sleep(delay)
                continue

            self._raise_for_status(resp)
            return self._parse_body(resp)

        # Unreachable in practice (loop always returns or raises above), but
        # keeps type checkers happy and guards against future edits.
        if last_exc:
            raise AddigyError(0, f"{last_exc}") from last_exc
        raise AddigyError(0, "request failed with no response")

    def _retry_delay(self, resp: httpx.Response, attempt: int) -> float:
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                return min(float(retry_after), _MAX_BACKOFF_SECONDS)
            except ValueError:
                pass
        return min(2**attempt, _MAX_BACKOFF_SECONDS)

    def _parse_body(self, resp: httpx.Response) -> Any:
        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            return {"raw_response": resp.text}

    def _raise_for_status(self, resp: httpx.Response) -> None:
        if resp.status_code >= 400:
            try:
                detail = resp.json()
                if isinstance(detail, dict):
                    msg = detail.get("message") or detail.get("error") or str(detail)
                else:
                    msg = str(detail)
            except ValueError:
                msg = resp.text
            raise AddigyError(resp.status_code, msg)
