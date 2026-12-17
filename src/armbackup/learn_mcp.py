"""Microsoft Learn MCP integration for Foundry Agents and on-demand Python harness grounding.

Provides two complementary integration paths so AI Agent operations can consult official,
up-to-date Microsoft/Azure documentation whenever needed:
1. Foundry Native Remote MCP Tool (``type: "mcp"``, ``https://learn.microsoft.com/api/mcp``)
   attached to Foundry Prompt Agents and OpenAI Responses API requests, with automatic
   read-only approval handling (``mcp_approval_request``) and ``mcp_call`` trace extraction.
2. Direct Python Streamable HTTP MCP Client (``MicrosoftLearnMcpClient``) speaking JSON-RPC 2.0
   over Streamable HTTP (``application/json`` and ``text/event-stream`` SSE) for models/endpoints
   without native ``type: "mcp"`` support, local adaptive mode, or harness-triggered lookups.

All outbound search queries are strictly sanitized to strip subscription/tenant UUIDs,
resource names, IP addresses, and secrets — sending only public Azure resource types,
ARM property names, API versions, and error codes.
"""
from __future__ import annotations

import json
import re
import threading
from collections import OrderedDict
from typing import Any
from urllib.parse import urlsplit

import requests

from armbackup.contracts import BackupError, JsonObject

DEFAULT_LEARN_MCP_URL = "https://learn.microsoft.com/api/mcp"
LEARN_MCP_SERVER_LABEL = "microsoft_learn"
LEARN_MCP_ALLOWED_TOOLS: tuple[str, ...] = (
    "microsoft_docs_search",
    "microsoft_docs_fetch",
    "microsoft_code_sample_search",
)
MCP_PROTOCOL_VERSION = "2025-03-26"

_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?\b")
_ARM_FULL_ID_RE = re.compile(
    r"/subscriptions/[^/\s]+/resourceGroups/[^/\s]+/providers/(Microsoft\.[A-Za-z0-9_.]+/[A-Za-z0-9_.-]+)/[^\s\"']+",
    re.IGNORECASE,
)
_ARM_SUB_PREFIX_RE = re.compile(
    r"/subscriptions/[^/\s]+(?:/resourceGroups/[^/\s]+)?(?:/providers/)?",
    re.IGNORECASE,
)
_SECRET_LIKE_RE = re.compile(
    r"(?:[A-Za-z0-9_.-]*(?:secret|password|token|apikey|sas)[A-Za-z0-9_.-]*|sig|sv|se|sp|sr|skoid|Bearer)\s*[=:]\s*\S+",
    re.IGNORECASE,
)
_LEARN_URL_IN_TEXT_RE = re.compile(r"https://learn\.microsoft\.com/[^\s)\]>\"']+")


def validate_learn_mcp_endpoint(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    if not cleaned:
        return DEFAULT_LEARN_MCP_URL
    parsed = urlsplit(cleaned)
    if parsed.scheme != "https" or not parsed.netloc:
        raise BackupError("ARMBACKUP_LEARN_MCP_URL must be an https:// endpoint")
    return cleaned


def validate_learn_doc_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urlsplit(cleaned)
    host = parsed.netloc.lower()
    if parsed.scheme != "https" or (host != "learn.microsoft.com" and not host.endswith(".learn.microsoft.com")):
        return ""
    # Strip query/fragment to avoid leaking parameters
    return f"https://{host}{parsed.path}"


def sanitize_learn_query(raw_query: str) -> str:
    """Strip tenant/subscription IDs, resource names, IPs, and secrets before querying Microsoft Learn."""
    text = str(raw_query or "").strip()
    if not text:
        return ""
    text = _SECRET_LIKE_RE.sub(" ", text)
    text = _ARM_FULL_ID_RE.sub(r" \1 ", text)
    text = _ARM_SUB_PREFIX_RE.sub(" ", text)
    text = _UUID_RE.sub(" ", text)
    text = _IPV4_RE.sub(" ", text)
    # Remove array name selectors like [name=my-prod-secret] -> []
    text = re.sub(r"\[name=[^\]]+\]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:200]


def build_foundry_learn_mcp_tool(server_url: str = DEFAULT_LEARN_MCP_URL) -> JsonObject:
    """Build the official Foundry Agent / Responses API MCP tool definition for Microsoft Learn."""
    return {
        "type": "mcp",
        "server_label": LEARN_MCP_SERVER_LABEL,
        "server_url": validate_learn_mcp_endpoint(server_url),
        "allowed_tools": list(LEARN_MCP_ALLOWED_TOOLS),
        "require_approval": "never",
    }


def extract_pending_learn_approvals(response_doc: Any) -> list[JsonObject]:
    """Extract safe auto-approvals if Foundry emits mcp_approval_request for read-only Microsoft Learn tools."""
    if not isinstance(response_doc, dict):
        return []
    output_items = response_doc.get("output")
    if not isinstance(output_items, list):
        return []
    approvals: list[JsonObject] = []
    for item in output_items:
        if not isinstance(item, dict) or item.get("type") != "mcp_approval_request":
            continue
        req_id = str(item.get("id") or "").strip()
        label = str(item.get("server_label") or "").strip()
        tool_name = str(item.get("name") or "").strip()
        if req_id and label == LEARN_MCP_SERVER_LABEL and tool_name in LEARN_MCP_ALLOWED_TOOLS:
            approvals.append({
                "type": "mcp_approval_response",
                "approval_request_id": req_id,
                "approve": True,
            })
    return approvals


def parse_learn_tool_output(raw_output: Any, *, max_refs: int = 4) -> list[JsonObject]:
    """Normalize Microsoft Learn MCP tool output (JSON results or markdown) into {title, url, snippet}."""
    texts: list[str] = []
    if isinstance(raw_output, str) and raw_output.strip():
        texts.append(raw_output.strip())
    elif isinstance(raw_output, dict):
        content_list = raw_output.get("content")
        if isinstance(content_list, list):
            for c_item in content_list:
                if isinstance(c_item, dict) and isinstance(c_item.get("text"), str):
                    texts.append(c_item["text"])
        elif isinstance(raw_output.get("results"), list):
            texts.append(json.dumps(raw_output, ensure_ascii=False))
    elif isinstance(raw_output, list):
        for item in raw_output:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                texts.append(item["text"])

    refs: list[JsonObject] = []
    seen_urls: set[str] = set()
    for text in texts:
        parsed_json: Any = None
        if text.lstrip().startswith("{") or text.lstrip().startswith("["):
            try:
                parsed_json = json.loads(text)
            except ValueError:
                parsed_json = None
        candidates: list[Any] = []
        if isinstance(parsed_json, dict) and isinstance(parsed_json.get("results"), list):
            candidates = parsed_json["results"]
        elif isinstance(parsed_json, list):
            candidates = parsed_json

        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            raw_url = str(cand.get("contentUrl") or cand.get("url") or "").strip()
            safe_url = validate_learn_doc_url(raw_url)
            if not safe_url or safe_url in seen_urls:
                continue
            seen_urls.add(safe_url)
            title = str(cand.get("title") or "Microsoft Learn 공식 문서").strip()[:120]
            body = re.sub(r"\s+", " ", str(cand.get("content") or cand.get("description") or "")).strip()[:280]
            refs.append({"title": title, "url": safe_url, "snippet": body})
            if len(refs) >= max_refs:
                return refs

        if len(refs) < max_refs:
            for url_match in _LEARN_URL_IN_TEXT_RE.findall(text):
                safe_url = validate_learn_doc_url(url_match)
                if not safe_url or safe_url in seen_urls:
                    continue
                seen_urls.add(safe_url)
                slug = safe_url.rstrip("/").rsplit("/", 1)[-1].replace("-", " ").title() or "Microsoft Learn"
                refs.append({
                    "title": f"Microsoft Learn · {slug[:80]}",
                    "url": safe_url,
                    "snippet": re.sub(r"\s+", " ", text)[:220],
                })
                if len(refs) >= max_refs:
                    return refs
    return refs


def extract_foundry_mcp_activity(response_doc: Any) -> list[JsonObject]:
    """Extract executed mcp_call traces and Learn documentation references from a Foundry Response."""
    if not isinstance(response_doc, dict):
        return []
    output_items = response_doc.get("output")
    if not isinstance(output_items, list):
        return []
    calls: list[JsonObject] = []
    for item in output_items:
        if not isinstance(item, dict) or item.get("type") != "mcp_call":
            continue
        label = str(item.get("server_label") or "")
        if label and label != LEARN_MCP_SERVER_LABEL:
            continue
        tool_name = str(item.get("name") or "")
        raw_args = item.get("arguments")
        query_str = ""
        if isinstance(raw_args, str) and raw_args.strip().startswith("{"):
            try:
                arg_obj = json.loads(raw_args)
                if isinstance(arg_obj, dict):
                    query_str = str(arg_obj.get("query") or arg_obj.get("url") or "")[:160]
            except ValueError:
                query_str = raw_args[:160]
        elif isinstance(raw_args, dict):
            query_str = str(raw_args.get("query") or raw_args.get("url") or "")[:160]
        refs = parse_learn_tool_output(item.get("output"), max_refs=4)
        calls.append({
            "source": "foundry-mcp",
            "tool": tool_name,
            "query": query_str,
            "references": refs,
        })
    return calls


def _parse_streamable_http_jsonrpc(resp: requests.Response) -> JsonObject:
    """Parse JSON-RPC response from either application/json or text/event-stream (SSE)."""
    ctype = str(resp.headers.get("Content-Type") or "").lower()
    raw_text = resp.text or ""
    if "text/event-stream" in ctype or raw_text.lstrip().startswith(("event:", "data:")):
        last_rpc: JsonObject | None = None
        data_lines: list[str] = []
        for line in (*raw_text.splitlines(), ""):
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            elif not line.strip() and data_lines:
                joined = "\n".join(data_lines).strip()
                data_lines.clear()
                if joined.startswith("{"):
                    try:
                        parsed = json.loads(joined)
                        if isinstance(parsed, dict):
                            last_rpc = parsed
                    except ValueError:
                        continue
        if last_rpc is not None:
            return last_rpc
    parsed_body = resp.json()
    return parsed_body if isinstance(parsed_body, dict) else {}


class MicrosoftLearnMcpClient:
    """Streamable HTTP MCP client for on-demand official Microsoft Learn lookups."""

    def __init__(
        self,
        endpoint: str = DEFAULT_LEARN_MCP_URL,
        *,
        timeout_seconds: int = 8,
        session: requests.Session | None = None,
    ) -> None:
        self.endpoint = validate_learn_mcp_endpoint(endpoint)
        self.timeout_seconds = max(2, min(timeout_seconds, 30))
        self._session = session or requests.Session()
        self._lock = threading.Lock()
        self._mcp_session_id = ""
        self._initialized = False
        self._rpc_id = 0
        self._cache: OrderedDict[str, list[JsonObject]] = OrderedDict()
        self.query_count = 0
        self.cache_hits = 0

    def _next_id(self) -> int:
        self._rpc_id += 1
        return self._rpc_id

    def _headers(self) -> dict[str, str]:
        hdrs = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._mcp_session_id:
            hdrs["Mcp-Session-Id"] = self._mcp_session_id
        return hdrs

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        init_payload: JsonObject = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "armbackup-agent-harness", "version": "2.1"},
            },
        }
        resp = self._session.post(
            self.endpoint,
            headers=self._headers(),
            json=init_payload,
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id") or ""
        if sid:
            self._mcp_session_id = str(sid).strip()
        _parse_streamable_http_jsonrpc(resp)
        try:
            self._session.post(
                self.endpoint,
                headers=self._headers(),
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                timeout=self.timeout_seconds,
            )
        except Exception:
            pass
        self._initialized = True

    def call_tool(self, tool_name: str, arguments: JsonObject) -> JsonObject:
        if tool_name not in LEARN_MCP_ALLOWED_TOOLS:
            raise BackupError(f"Unsupported Microsoft Learn MCP tool: {tool_name}")
        with self._lock:
            for attempt in range(2):
                self._ensure_initialized()
                rpc_req: JsonObject = {
                    "jsonrpc": "2.0",
                    "id": self._next_id(),
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments},
                }
                resp = self._session.post(
                    self.endpoint,
                    headers=self._headers(),
                    json=rpc_req,
                    timeout=self.timeout_seconds,
                )
                if resp.status_code in {400, 404} and self._mcp_session_id and attempt == 0:
                    # Session expired on remote MCP server; re-initialize once
                    self._mcp_session_id = ""
                    self._initialized = False
                    continue
                resp.raise_for_status()
                rpc_doc = _parse_streamable_http_jsonrpc(resp)
                if isinstance(rpc_doc.get("error"), dict):
                    msg = str(rpc_doc["error"].get("message") or "MCP error")
                    raise BackupError(f"Microsoft Learn MCP error: {msg[:160]}")
                result = rpc_doc.get("result")
                return result if isinstance(result, dict) else {}
        return {}

    def search_docs(self, query: str, *, max_results: int = 3) -> list[JsonObject]:
        sanitized = sanitize_learn_query(query)
        if not sanitized:
            return []
        cache_key = f"search::{max_results}::{sanitized.lower()}"
        with self._lock:
            if cache_key in self._cache:
                self.cache_hits += 1
                self._cache.move_to_end(cache_key)
                return [ dict(item) for item in self._cache[cache_key] ]
        try:
            raw_res = self.call_tool("microsoft_docs_search", {"query": sanitized})
        except Exception:
            return []
        refs = parse_learn_tool_output(raw_res, max_refs=max_results)
        with self._lock:
            self.query_count += 1
            self._cache[cache_key] = refs
            if len(self._cache) > 128:
                self._cache.popitem(last=False)
        return [dict(item) for item in refs]

    def fetch_doc(self, url: str, *, max_chars: int = 2400) -> JsonObject | None:
        safe_url = validate_learn_doc_url(url)
        if not safe_url:
            return None
        try:
            raw_res = self.call_tool("microsoft_docs_fetch", {"url": safe_url})
        except Exception:
            return None
        texts: list[str] = []
        for item in raw_res.get("content") or []:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                texts.append(item["text"])
        markdown = "\n".join(texts).strip()[:max_chars]
        if not markdown:
            return None
        with self._lock:
            self.query_count += 1
        return {"url": safe_url, "markdown": markdown}

    def search_for_azure_issue(
        self,
        *,
        resource_type: str,
        error_code: str = "",
        field_path: str = "",
        extra_terms: str = "",
    ) -> JsonObject:
        clean_field = re.sub(r"\[[^\]]*\]", "", field_path).strip()
        parts = ["Azure", resource_type, error_code, clean_field, extra_terms]
        raw_query = " ".join(p for p in parts if p and p.strip())
        sanitized = sanitize_learn_query(raw_query)
        refs = self.search_docs(sanitized, max_results=3)
        return {
            "query": sanitized,
            "source": "learn-mcp",
            "references": refs,
        }

    def stats(self) -> JsonObject:
        with self._lock:
            return {
                "endpoint": self.endpoint,
                "queryCount": self.query_count,
                "cacheHits": self.cache_hits,
                "cachedQueries": len(self._cache),
            }
