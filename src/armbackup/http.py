from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

import requests
from azure.core.credentials import TokenCredential
from azure.identity import get_bearer_token_provider

from armbackup.contracts import ArmHttpError, BackupError, JsonObject, object_value

ARM_ORIGIN = "https://management.azure.com"
ARM_SCOPE = ARM_ORIGIN + "/.default"
ACTIVE_ARM_WIRE_HOOK: ContextVar[Callable[[JsonObject], None] | None] = ContextVar(
    "ACTIVE_ARM_WIRE_HOOK", default=None
)


def arm_url(path: str, api_version: str | None) -> str:
    url = urlsplit(urljoin(ARM_ORIGIN + "/", path))
    decoded_path = unquote(url.path)
    if (url.scheme != "https" or url.netloc.lower() != "management.azure.com"
            or url.fragment or not decoded_path.startswith("/")
            or "\\" in decoded_path
            or any(p in {".", ".."} for p in decoded_path.split("/"))):
        raise BackupError("Refusing untrusted ARM URL")
    if "api-version" not in parse_qs(url.query):
        if api_version is None:
            raise BackupError("Missing API version")
        return url.geturl() + ("&" if url.query else "?") + "api-version=" + api_version
    return url.geturl()


_DATE_VER_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2}(?:-preview)?)\b")
_SAFE_TARGET_RE = re.compile(r"^[A-Za-z0-9_.\[\]$-]{1,120}$")
_PROP_NAME_RE = re.compile(r"(?:property|parameter|field)\s+['\"]([A-Za-z0-9_.\[\]$-]{1,120})['\"]", re.IGNORECASE)


def error_meta(response: requests.Response) -> tuple[str, str, tuple[str, ...]]:
    try:
        data = response.json()
    except ValueError:
        return "InvalidErrorResponse", "", ()
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict):
        return "ArmError", "", ()
    raw_code = err.get("code", "ArmError")
    code = raw_code if isinstance(raw_code, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", raw_code) else "ArmError"
    raw_target = err.get("target", "")
    target = raw_target if isinstance(raw_target, str) and _SAFE_TARGET_RE.fullmatch(raw_target) else ""
    msg = err.get("message", "")
    api_vers: tuple[str, ...] = ()
    if isinstance(msg, str):
        if "api-version" in msg.lower() or "apiversion" in code.lower():
            api_vers = tuple(dict.fromkeys(m.group(1) for m in _DATE_VER_RE.finditer(msg)))
        if not target:
            prop_match = _PROP_NAME_RE.search(msg)
            if prop_match and _SAFE_TARGET_RE.fullmatch(prop_match.group(1)):
                target = prop_match.group(1)
    return code, target, api_vers


def error_code(response: requests.Response) -> str:
    return error_meta(response)[0]


def error_sub_codes(response: requests.Response) -> tuple[str, ...]:
    try:
        data = response.json()
    except ValueError:
        return ()
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict):
        return ()
    collected: list[str] = []
    details = err.get("details")
    if isinstance(details, list):
        for item in details[:8]:
            if not isinstance(item, dict):
                continue
            sub_code = item.get("code")
            if not (isinstance(sub_code, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", sub_code)):
                continue
            sub_target = item.get("target")
            clean_target = ""
            if isinstance(sub_target, str) and sub_target:
                candidate = sub_target.rstrip("/").rsplit("/", 1)[-1] if "/" in sub_target else sub_target
                if _SAFE_TARGET_RE.fullmatch(candidate):
                    clean_target = candidate
            entry = f"{sub_code} ({clean_target})" if clean_target else sub_code
            if entry not in collected:
                collected.append(entry)
    inner = err.get("innererror")
    if isinstance(inner, dict):
        inner_code = inner.get("code")
        if (
            isinstance(inner_code, str)
            and re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", inner_code)
            and inner_code not in collected
        ):
            collected.append(inner_code)
    return tuple(collected[:5])


_REDACT_VALUE_RE = re.compile(
    r"(?:Bearer\s+[A-Za-z0-9._~+/-]+|(?:sig|sv|password|secret|key|token)=[^\s&'\";]+)",
    re.IGNORECASE,
)


def _sanitize_arm_message(raw_msg: object) -> str:
    if not isinstance(raw_msg, str) or not raw_msg.strip():
        return ""
    cleaned = _REDACT_VALUE_RE.sub("[REDACTED]", raw_msg.strip())
    return re.sub(r"\s+", " ", cleaned)[:500]


def error_structured_details(response: requests.Response) -> tuple[str, tuple[JsonObject, ...]]:
    try:
        data = response.json()
    except ValueError:
        return "", ()
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict):
        return "", ()
    top_msg = _sanitize_arm_message(err.get("message"))
    items: list[JsonObject] = []
    raw_details = err.get("details")
    if isinstance(raw_details, list):
        for item in raw_details[:6]:
            if not isinstance(item, dict):
                continue
            items.append({
                "code": str(item.get("code") or "")[:100],
                "target": str(item.get("target") or "")[:160],
                "message": _sanitize_arm_message(item.get("message")),
            })
    return top_msg, tuple(items)


def retry_delay(value: str | None, attempt: int) -> float:
    if value:
        try:
            return min(60.0, max(0.0, float(value)))
        except ValueError:
            try:
                moment = parsedate_to_datetime(value)
                return min(60.0, max(0.0, (moment - datetime.now(UTC)).total_seconds()))
            except (ValueError, TypeError):
                pass
    return min(30.0, float(2 ** attempt))


class ArmClient:
    def __init__(
        self, credential: TokenCredential, *, retries: int = 4, timeout: int = 60,
        sleep: Callable[[float], None] = time.sleep, allow_delete: bool = False,
    ) -> None:
        self.credential = credential
        # The product never deletes Azure resources; only the lab cleanup scripts opt in.
        self.allow_delete = allow_delete
        self.token_provider = get_bearer_token_provider(credential, ARM_SCOPE)
        self.retries = retries
        self.timeout = timeout
        self.sleep = sleep
        self.local = threading.local()

    def _session(self) -> requests.Session:
        session: requests.Session | None = getattr(self.local, "session", None)
        if session is None:
            session = requests.Session()
            self.local.session = session
        return session

    def _send(
        self, method: str, path: str, api_version: str | None = None,
        body: JsonObject | None = None,
    ) -> requests.Response:
        url = arm_url(path, api_version)
        if method == "DELETE" and not self.allow_delete:
            raise BackupError("Azure resource deletion is not supported")
        if method not in {"GET", "POST", "PUT", "DELETE"}:
            raise BackupError("Unsupported ARM method")
        wire_hook = ACTIVE_ARM_WIRE_HOOK.get()
        started = time.monotonic()
        for attempt in range(self.retries + 1):
            token = self.token_provider()
            try:
                response = self._session().request(
                    method, url, headers={"Authorization": f"Bearer {token}"},
                    json=body, timeout=(10, self.timeout), allow_redirects=False,
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                if attempt == self.retries:
                    if wire_hook is not None:
                        wire_hook({
                            "method": method,
                            "path": path,
                            "apiVersion": api_version or "",
                            "httpStatus": 0,
                            "durationMs": int((time.monotonic() - started) * 1000),
                            "retries": attempt,
                            "transportError": type(exc).__name__,
                        })
                    raise BackupError(f"ARM transport exhausted: {type(exc).__name__}") from exc
                self.sleep(retry_delay(None, attempt))
                continue
            if response.status_code in {408, 429, 500, 502, 503, 504} and attempt < self.retries:
                self.sleep(retry_delay(response.headers.get("Retry-After"), attempt))
                continue
            corr_id = (
                response.headers.get("x-ms-correlation-request-id")
                or response.headers.get("x-ms-request-id")
                or ""
            )
            dur_ms = int((time.monotonic() - started) * 1000)
            if not 200 <= response.status_code < 300:
                code, target, supported_vers = error_meta(response)
                sub_codes = error_sub_codes(response)
                err_msg, err_details = error_structured_details(response)
                if wire_hook is not None:
                    wire_hook({
                        "method": method,
                        "path": path,
                        "apiVersion": api_version or "",
                        "httpStatus": response.status_code,
                        "durationMs": dur_ms,
                        "retries": attempt,
                        "correlationId": corr_id[:128],
                        "errorCode": code,
                        "errorTarget": target,
                        "errorMessage": err_msg,
                        "subCodes": list(sub_codes),
                        "details": list(err_details),
                        "supportedApiVersions": list(supported_vers),
                    })
                raise ArmHttpError(
                    response.status_code,
                    code,
                    target=target,
                    supported_api_versions=supported_vers,
                    sub_codes=sub_codes,
                    method=method,
                    error_message=err_msg,
                    details=err_details,
                    correlation_id=corr_id,
                    api_version=api_version or "",
                    request_path=path,
                )
            if wire_hook is not None:
                wire_hook({
                    "method": method,
                    "path": path,
                    "apiVersion": api_version or "",
                    "httpStatus": response.status_code,
                    "durationMs": dur_ms,
                    "retries": attempt,
                    "correlationId": corr_id[:128],
                })
            return response
        raise BackupError("ARM retry loop exhausted")

    @staticmethod
    def _object(response: requests.Response) -> JsonObject:
        if not response.content:
            return {}
        try:
            return object_value(response.json(), "ARM response")
        except ValueError as exc:
            raise BackupError("ARM returned invalid JSON") from exc

    def request(
        self, method: str, path: str, api_version: str | None = None,
        body: JsonObject | None = None,
    ) -> JsonObject:
        return self._object(self._send(method, path, api_version, body))

    def request_operation(
        self, method: str, path: str, api_version: str, body: JsonObject | None = None,
        *, max_polls: int = 120,
    ) -> JsonObject:
        if type(max_polls) is not int or not 1 <= max_polls <= 480:
            raise BackupError("ARM operation polling bound must be 1..480")
        response = self._send(method, path, api_version, body)
        location = response.headers.get("Location")
        asynchronous = response.headers.get("Azure-AsyncOperation")
        if response.status_code != 202 and not asynchronous:
            return self._object(response)
        if not location and not asynchronous:
            raise BackupError("ARM accepted operation without a trusted polling URL")
        result_url = arm_url(location, api_version) if location else None
        status_url = arm_url(asynchronous, api_version) if asynchronous else None
        for _ in range(max_polls):
            self.sleep(retry_delay(response.headers.get("Retry-After") or "5", 0))
            response = self._send("GET", status_url or result_url or "", api_version)
            if status_url:
                data = self._object(response)
                status = data.get("status")
                if status in {"Failed", "Canceled", "Cancelled"}:
                    raw_err = data.get("error")
                    err_obj = raw_err if isinstance(raw_err, dict) else {}
                    raw_code = err_obj.get("code", "")
                    safe_code = (
                        raw_code
                        if isinstance(raw_code, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", raw_code)
                        else ""
                    )
                    suffix = f" ({safe_code})" if safe_code else ""
                    raise BackupError(f"ARM operation ended with status: {status}{suffix}")
                if status == "Succeeded":
                    if not result_url:
                        return data
                    status_url = None
                    continue
                if status not in {"InProgress", "Running", "Accepted"}:
                    raise BackupError("ARM operation returned an unrecognized status")
            elif response.status_code != 202:
                return self._object(response)
            else:
                link = response.headers.get("Location")
                if link:
                    result_url = arm_url(link, api_version)
        raise BackupError("ARM operation polling exceeded its bound; inspect current state")

    def pages(self, path: str, api_version: str) -> Iterator[JsonObject]:
        seen: set[str] = set()
        next_path: str | None = path
        for _ in range(10000):
            if next_path is None:
                return
            normalized = arm_url(next_path, api_version)
            if normalized in seen:
                raise BackupError("Repeated ARM nextLink")
            seen.add(normalized)
            data = self.request("GET", normalized)
            values = data.get("value")
            if not isinstance(values, list):
                raise BackupError("ARM list response missing value array")
            for value in values:
                yield object_value(value, "ARM list item")
            link = data.get("nextLink")
            if link is not None and (not isinstance(link, str) or not link):
                raise BackupError("Invalid ARM nextLink")
            next_path = link
        raise BackupError("ARM pagination limit exceeded")
