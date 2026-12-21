"""Microsoft Foundry Agent orchestrator, step-feedback plan adapter, and Blob-backed evolutionary memory.

All persistent agent memories are stored strictly as write-once JSON objects under
``console/agent-memory/`` in ``Archive`` (Azure Storage Blob / LocalArchive) — no database is used.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Protocol

import requests
from azure.identity import get_bearer_token_provider

from armbackup.agent_harness import (
    AGENT_SYSTEM_INSTRUCTIONS,
    HARNESS_VERSION,
    MAX_HARNESS_TURNS,
    instruction_fingerprint,
    normalize_analysis_response,
    normalize_step_diagnosis_response,
    parse_model_json_object,
    run_agent_harness_loop,
    scan_dynamic_arm_characteristics,
    validate_analysis_response,
    validate_step_diagnosis_response,
)
from armbackup.agent_harness import (
    extract_response_text as _harness_extract_text,
)
from armbackup.clone_scenarios import scenario_fingerprint
from armbackup.contracts import (
    ArmHttpError,
    BackupError,
    BrowseArchive,
    JsonObject,
    digest,
    encode_json,
    utc_now,
)
from armbackup.feedback_store import ArmFlightRecorder, FeedbackStore
from armbackup.learn_mcp import (
    DEFAULT_LEARN_MCP_URL,
    MicrosoftLearnMcpClient,
    build_foundry_learn_mcp_tool,
    extract_foundry_mcp_activity,
    extract_pending_learn_approvals,
    validate_learn_mcp_endpoint,
)
from armbackup.plan_store import (
    PlanKnowledgeStore,
    compute_blueprint_key,
    compute_plan_signature,
)
from armbackup.procedure_store import ProcedureEngine, ProcedureStore
from armbackup.resource_profiles import (
    PROFILE_APIS,
    PROFILE_LABELS,
    learned_evolution_scope,
)

AGENT_MEMORY_PREFIX = "console/agent-memory"
FOUNDRY_SCOPE = "https://ai.azure.com/.default"
DATE_API_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2}(?:-preview)?)\b")
PROPERTY_QUOTED_RE = re.compile(
    r"(?:property|parameter|field|member)\s+['\"]([A-Za-z0-9_.\[\]=-]+)['\"]",
    re.IGNORECASE,
)
FORBIDDEN_DROP_ROOTS = {"id", "name", "type"}


class AgentReasoner(Protocol):
    def ensure_agent(self) -> str: ...

    def invoke_json(
        self,
        task: str,
        payload: JsonObject,
        *,
        previous_response_id: str = "",
    ) -> tuple[JsonObject, str]: ...


def _clean(value: str | None) -> str:
    return (value or "").strip()


@dataclass(frozen=True)
class FoundryAgentConfig:
    project_endpoint: str = ""
    model_deployment: str = "gpt-4.1"
    agent_name: str = "armbackup-restore-agent"
    memory_store_name: str = ""
    timeout_seconds: int = 25
    max_loop_turns: int = MAX_HARNESS_TURNS
    learn_mcp_enabled: bool = True
    learn_mcp_url: str = DEFAULT_LEARN_MCP_URL

    @property
    def enabled(self) -> bool:
        return bool(self.project_endpoint)

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> FoundryAgentConfig:
        env = os.environ if environ is None else environ
        endpoint = (
            _clean(env.get("ARMBACKUP_FOUNDRY_PROJECT_ENDPOINT"))
            or _clean(env.get("AZURE_AI_PROJECT_ENDPOINT"))
            or _clean(env.get("PROJECT_ENDPOINT"))
        ).rstrip("/")
        if endpoint and not endpoint.startswith("https://"):
            raise BackupError("ARMBACKUP_FOUNDRY_PROJECT_ENDPOINT must use https://")
        model = (
            _clean(env.get("ARMBACKUP_FOUNDRY_MODEL"))
            or _clean(env.get("MODEL_DEPLOYMENT_NAME"))
            or "gpt-4.1"
        )
        agent_name = _clean(env.get("ARMBACKUP_FOUNDRY_AGENT_NAME")) or "armbackup-restore-agent"
        memory_store = _clean(env.get("ARMBACKUP_FOUNDRY_MEMORY_STORE"))
        raw_timeout = _clean(env.get("ARMBACKUP_FOUNDRY_TIMEOUT_SECONDS")) or "25"
        timeout = int(raw_timeout) if raw_timeout.isdecimal() and 5 <= int(raw_timeout) <= 120 else 25
        raw_turns = _clean(env.get("ARMBACKUP_FOUNDRY_MAX_TURNS")) or str(MAX_HARNESS_TURNS)
        max_turns = int(raw_turns) if raw_turns.isdecimal() and 1 <= int(raw_turns) <= 6 else MAX_HARNESS_TURNS
        raw_learn = _clean(env.get("ARMBACKUP_LEARN_MCP_ENABLED")) or "true"
        learn_enabled = raw_learn.lower() not in {"0", "false", "no", "off"}
        learn_url = validate_learn_mcp_endpoint(
            _clean(env.get("ARMBACKUP_LEARN_MCP_URL")) or DEFAULT_LEARN_MCP_URL
        )
        return cls(
            project_endpoint=endpoint,
            model_deployment=model,
            agent_name=agent_name,
            memory_store_name=memory_store,
            timeout_seconds=timeout,
            max_loop_turns=max_turns,
            learn_mcp_enabled=learn_enabled,
            learn_mcp_url=learn_url,
        )


class FoundryProjectClient:
    """Model-agnostic Microsoft Foundry Agent client (Prompt Agents + MCP Tools + Direct Responses fallback)."""

    def __init__(self, config: FoundryAgentConfig, credential_obj: Any, *, session: Any = None) -> None:
        self.config = config
        self._token_provider = get_bearer_token_provider(credential_obj, FOUNDRY_SCOPE)
        self._session = session or requests.Session()
        self._agent_ready = False
        self._synced_signature = ""
        self._direct_model_only = False
        self._mcp_unsupported = False
        self.last_mcp_activity: list[JsonObject] = []

    def _headers(self) -> dict[str, str]:
        token = self._token_provider()
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

    def _build_tools(self, *, include_mcp: bool = True) -> list[JsonObject]:
        tools: list[JsonObject] = []
        if self.config.memory_store_name:
            tools.append({
                "type": "memory_search_preview",
                "memory_store_name": self.config.memory_store_name,
                "scope": "armbackup-restore-evolution",
            })
        if self.config.learn_mcp_enabled and include_mcp and not self._mcp_unsupported:
            tools.append(build_foundry_learn_mcp_tool(self.config.learn_mcp_url))
        return tools

    def _build_definition(self, *, include_mcp: bool = True) -> JsonObject:
        tools = self._build_tools(include_mcp=include_mcp)
        definition: JsonObject = {
            "kind": "prompt",
            "model": self.config.model_deployment,
            "instructions": AGENT_SYSTEM_INSTRUCTIONS,
        }
        if tools:
            definition["tools"] = tools
        return definition

    def ensure_agent(self) -> str:
        if not self.config.enabled:
            return ""
        mcp_tag = self.config.learn_mcp_url if (self.config.learn_mcp_enabled and not self._mcp_unsupported) else "off"
        sig = f"{self.config.agent_name}::{instruction_fingerprint(self.config.model_deployment)}::{mcp_tag}"
        if self._agent_ready and self._synced_signature == sig:
            return self.config.agent_name
        definition = self._build_definition()
        url = f"{self.config.project_endpoint}/agents?api-version=v1"
        resp = self._session.post(
            url,
            headers=self._headers(),
            json={"name": self.config.agent_name, "definition": definition},
            timeout=self.config.timeout_seconds,
        )
        if resp.status_code in {400, 422} and self.config.learn_mcp_enabled and not self._mcp_unsupported:
            # Endpoint/model rejected type="mcp"; fall back cleanly to agent definition without remote MCP tool
            self._mcp_unsupported = True
            definition = self._build_definition(include_mcp=False)
            resp = self._session.post(
                url,
                headers=self._headers(),
                json={"name": self.config.agent_name, "definition": definition},
                timeout=self.config.timeout_seconds,
            )
        if resp.status_code == 409:
            # Existing agent name: publish a new version so model/instruction/MCP switches take effect
            ver_url = f"{self.config.project_endpoint}/agents/{self.config.agent_name}/versions?api-version=v1"
            try:
                ver_resp = self._session.post(
                    ver_url,
                    headers=self._headers(),
                    json={"definition": definition},
                    timeout=self.config.timeout_seconds,
                )
                if ver_resp.status_code in {400, 422} and self.config.learn_mcp_enabled and not self._mcp_unsupported:
                    self._mcp_unsupported = True
                    self._session.post(
                        ver_url,
                        headers=self._headers(),
                        json={"definition": self._build_definition(include_mcp=False)},
                        timeout=self.config.timeout_seconds,
                    )
            except Exception:
                pass
        elif resp.status_code in {404, 405, 501}:
            # Endpoint supports Responses API directly without Prompt Agent registry
            self._direct_model_only = True
            self._agent_ready = True
            self._synced_signature = sig
            return self.config.agent_name
        elif resp.status_code not in {200, 201}:
            resp.raise_for_status()
        self._agent_ready = True
        final_mcp_tag = self.config.learn_mcp_url if (self.config.learn_mcp_enabled and not self._mcp_unsupported) else "off"
        self._synced_signature = f"{self.config.agent_name}::{instruction_fingerprint(self.config.model_deployment)}::{final_mcp_tag}"
        return self.config.agent_name

    def invoke_json(
        self,
        task: str,
        payload: JsonObject,
        *,
        previous_response_id: str = "",
    ) -> tuple[JsonObject, str]:
        if not self.config.enabled:
            raise BackupError("Foundry project endpoint is not configured")
        self.last_mcp_activity = []
        self.ensure_agent()
        serialized_input: Any = json.dumps({"task": task, **payload}, ensure_ascii=False)
        url = f"{self.config.project_endpoint}/openai/v1/responses"

        def _post_responses(use_direct_model: bool, prev_id: str, req_input: Any, *, include_mcp: bool = True) -> requests.Response:
            if use_direct_model:
                direct_tools = [t for t in self._build_tools(include_mcp=include_mcp) if t.get("type") == "mcp"]
                req_body: JsonObject = {
                    "model": self.config.model_deployment,
                    "instructions": AGENT_SYSTEM_INSTRUCTIONS,
                    "input": req_input,
                }
                if direct_tools:
                    req_body["tools"] = direct_tools
            else:
                req_body = {
                    "agent_reference": {"name": self.config.agent_name, "type": "agent_reference"},
                    "input": req_input,
                }
            if prev_id:
                req_body["previous_response_id"] = prev_id
            return self._session.post(
                url,
                headers=self._headers(),
                json=req_body,
                timeout=self.config.timeout_seconds,
            )

        resp = _post_responses(self._direct_model_only, previous_response_id, serialized_input)
        if resp.status_code in {400, 404, 422} and previous_response_id:
            # Stateless retry if the switched model does not support previous_response_id chaining
            resp = _post_responses(self._direct_model_only, "", serialized_input)
        if resp.status_code in {400, 404, 422} and not self._direct_model_only:
            # Direct model fallback if the switched model cannot be invoked via agent_reference
            fallback_resp = _post_responses(True, "", serialized_input)
            if fallback_resp.status_code in {400, 422} and self.config.learn_mcp_enabled and not self._mcp_unsupported:
                self._mcp_unsupported = True
                fallback_resp = _post_responses(True, "", serialized_input, include_mcp=False)
            if fallback_resp.ok:
                self._direct_model_only = True
                resp = fallback_resp
        elif resp.status_code in {400, 422} and self._direct_model_only and self.config.learn_mcp_enabled and not self._mcp_unsupported:
            self._mcp_unsupported = True
            resp = _post_responses(True, "", serialized_input, include_mcp=False)
        resp.raise_for_status()
        raw_doc = resp.json()
        response_id = str(raw_doc.get("id", "")) if isinstance(raw_doc, dict) else ""
        self.last_mcp_activity.extend(extract_foundry_mcp_activity(raw_doc))

        # Auto-approve read-only Microsoft Learn MCP tool calls if Foundry runtime emits mcp_approval_request
        for _ in range(3):
            approvals = extract_pending_learn_approvals(raw_doc)
            if not approvals or not response_id:
                break
            app_resp = _post_responses(self._direct_model_only, response_id, approvals)
            if not app_resp.ok:
                break
            raw_doc = app_resp.json()
            if isinstance(raw_doc, dict) and raw_doc.get("id"):
                response_id = str(raw_doc["id"])
            self.last_mcp_activity.extend(extract_foundry_mcp_activity(raw_doc))

        text = _extract_response_text(raw_doc)
        parsed = _extract_json_object(text)
        return parsed, response_id


def _extract_response_text(doc: Any) -> str:
    return _harness_extract_text(doc)


def _extract_json_object(text: str) -> JsonObject:
    return parse_model_json_object(text)


class AgentMemoryStore:
    """Write-once evolutionary memory store backed strictly by Blob/Local Archive."""

    def __init__(self, archive: BrowseArchive, *, procedure_store: ProcedureStore | None = None) -> None:
        self.archive = archive
        self.procedure_store = procedure_store
        self._lock = threading.Lock()
        self._entry_cache: dict[str, JsonObject] = {}

    def list_entries(self, *, limit: int = 200) -> list[JsonObject]:
        try:
            names = sorted(self.archive.names(AGENT_MEMORY_PREFIX, limit=max(limit, 50)))
        except Exception:
            return []
        entries: list[JsonObject] = []
        for name in names[-limit:]:
            if not name.endswith(".json"):
                continue
            with self._lock:
                cached = self._entry_cache.get(name)
            if cached is not None:
                entries.append(deepcopy(cached))
                continue
            try:
                raw = json.loads(self.archive.get(name).decode("utf-8"))
            except Exception:
                continue
            if isinstance(raw, dict) and isinstance(raw.get("kind"), str):
                with self._lock:
                    self._entry_cache[name] = deepcopy(raw)
                entries.append(raw)
        return entries

    def compiled_rules(self) -> JsonObject:
        entries = self.list_entries(limit=300)
        api_versions: dict[str, str] = {}
        drop_paths: dict[str, dict[str, str]] = {}
        immutable_paths: dict[str, dict[str, str]] = {}
        insights_by_type: dict[str, list[JsonObject]] = {}
        for entry in entries:
            kind = str(entry.get("kind", ""))
            rtype = str(entry.get("resourceType", "")).lower()
            if not rtype:
                continue
            if kind == "api_version_override":
                ver = str(entry.get("apiVersion", ""))
                if DATE_API_RE.fullmatch(ver):
                    api_versions[rtype] = ver
            elif kind == "drop_field":
                fpath = str(entry.get("fieldPath", ""))
                reason = str(entry.get("reason", "")) or f"이전 복원 경험에서 학습된 제외 속성({fpath})입니다."
                if fpath and _safe_drop_path(fpath):
                    drop_paths.setdefault(rtype, {})[fpath] = reason
            elif kind == "immutable_field":
                fpath = str(entry.get("fieldPath", ""))
                reason = str(entry.get("reason", "")) or f"이전 복원 경험에서 학습된 불변 속성({fpath})입니다."
                if fpath and _safe_mutable_path(fpath):
                    immutable_paths.setdefault(rtype, {})[fpath] = reason
            elif kind == "execution_insight":
                insights_by_type.setdefault(rtype, []).append(entry)
        return {
            "entries": entries,
            "apiVersions": api_versions,
            "dropPaths": drop_paths,
            "immutablePaths": immutable_paths,
            "insightsByType": insights_by_type,
        }

    @contextmanager
    def evolution_scope(self) -> Iterator[JsonObject]:
        with ExitStack() as stack:
            if self.procedure_store is not None:
                stack.enter_context(self.procedure_store.read_scope())
            compiled = self.compiled_rules()
            merged_apis = dict(compiled["apiVersions"])
            merged_drops = {k: dict(v) for k, v in compiled["dropPaths"].items()}
            if self.procedure_store is not None:
                proc_rules = self.procedure_store.compiled_active_rules()
                merged_apis.update(proc_rules["apiVersions"])
                for rt, paths in proc_rules["dropPaths"].items():
                    merged_drops.setdefault(rt, {}).update(paths)
            with learned_evolution_scope(
                api_versions=merged_apis,
                drop_paths=merged_drops,
            ):
                yield {**compiled, "apiVersions": merged_apis, "dropPaths": merged_drops}

    def recall_for_types(self, resource_types: set[str] | list[str]) -> list[JsonObject]:
        targets = {t.lower() for t in resource_types if isinstance(t, str)}
        entries = self.list_entries(limit=250)
        matched = [
            entry for entry in entries
            if str(entry.get("resourceType", "")).lower() in targets or entry.get("resourceType") == "*"
        ]
        # Deduplicate by semantic key keeping most recent entry
        by_key: dict[str, JsonObject] = {}
        for item in matched:
            sig = f"{item.get('kind')}::{str(item.get('resourceType', '')).lower()}::{item.get('fieldPath') or item.get('apiVersion') or item.get('summary', '')[:60]}"
            by_key[sig] = item
        return list(by_key.values())[-25:]

    def record_memories(self, candidates: list[JsonObject]) -> list[JsonObject]:
        if not candidates:
            return []
        existing = self.list_entries(limit=250)
        existing_sigs = {
            f"{e.get('kind')}::{str(e.get('resourceType', '')).lower()}::{e.get('fieldPath') or e.get('apiVersion') or e.get('summary', '')}"
            for e in existing
        }
        saved: list[JsonObject] = []
        now_stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        for candidate in candidates:
            kind = str(candidate.get("kind", ""))
            rtype = str(candidate.get("resourceType", "")).lower()
            if not kind or not rtype:
                continue
            sig = f"{kind}::{rtype}::{candidate.get('fieldPath') or candidate.get('apiVersion') or candidate.get('summary', '')}"
            if sig in existing_sigs:
                continue
            existing_sigs.add(sig)
            memory_id = f"{now_stamp}-{uuid.uuid4().hex[:10]}"
            record: JsonObject = {
                "id": memory_id,
                "createdAt": utc_now(),
                **candidate,
                "resourceType": rtype,
            }
            blob_name = f"{AGENT_MEMORY_PREFIX}/{memory_id}.json"
            self.archive.put(blob_name, encode_json(record))
            saved.append(record)
        return saved


class ProviderApiResolver:
    """Resolves supported ARM API versions dynamically when Azure retires or updates an API version."""

    def __init__(self, arm: Any) -> None:
        self.arm = arm

    def resolve_latest_api_version(
        self,
        subscription_id: str,
        resource_type: str,
        *,
        error_message: str = "",
        supported_from_error: tuple[str, ...] = (),
        current_api: str = "",
    ) -> str:
        candidates = [v for v in supported_from_error if DATE_API_RE.fullmatch(v) and v != current_api]
        if not candidates:
            candidates = _parse_api_versions_from_error(error_message, exclude=current_api)
        if not candidates and "/" in resource_type and subscription_id:
            namespace, sub_type = resource_type.split("/", 1)
            try:
                provider = self.arm.request(
                    "GET",
                    f"/subscriptions/{subscription_id}/providers/{namespace}",
                    "2021-04-01",
                )
                if isinstance(provider, dict) and isinstance(provider.get("resourceTypes"), list):
                    for entry in provider["resourceTypes"]:
                        if not isinstance(entry, dict):
                            continue
                        if str(entry.get("resourceType", "")).lower() == sub_type.lower():
                            raw_vers = entry.get("apiVersions") or []
                            candidates = [
                                str(v) for v in raw_vers
                                if isinstance(v, str) and DATE_API_RE.fullmatch(v) and v != current_api
                            ]
                            break
            except Exception:
                candidates = []
        if not candidates:
            return ""
        stable = sorted((v for v in candidates if not v.endswith("-preview")), reverse=True)
        if stable:
            return stable[0]
        return sorted(candidates, reverse=True)[0]


def _parse_api_versions_from_error(message: str, *, exclude: str = "") -> list[str]:
    if not message:
        return []
    lowered = message.lower()
    if "api-version" not in lowered and "apiversion" not in lowered:
        return []
    found = [match.group(1) for match in DATE_API_RE.finditer(message)]
    return [ver for ver in dict.fromkeys(found) if ver != exclude]


_PROTECTED_STRUCTURAL_PATHS = {
    "properties",
    "properties.networkprofile",
    "properties.networkprofile.networkinterfaces",
    "properties.storageprofile",
    "properties.storageprofile.osdisk",
    "properties.storageprofile.osdisk.manageddisk",
    "properties.storageprofile.osdisk.createoption",
    "properties.osprofile.computername",
    "properties.creationdata",
    "properties.creationdata.createoption",
    "properties.creationdata.sourceresourceid",
    "properties.ipconfigurations",
    "properties.subnets",
}


def _safe_mutable_path(path: str) -> bool:
    clean = path.strip().lstrip("$.")
    if clean.startswith("resource."):
        clean = clean[9:]
    if not clean or len(clean) > 180:
        return False
    first = clean.split(".", 1)[0].split("[", 1)[0]
    if first in FORBIDDEN_DROP_ROOTS:
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9_.\[\]=*-]+", clean))


def _safe_drop_path(path: str) -> bool:
    if not _safe_mutable_path(path):
        return False
    clean = path.strip().lstrip("$.")
    if clean.startswith("resource."):
        clean = clean[9:]
    normalized = re.sub(r"\[[^\]]*\]", "", clean.lower())
    if normalized.endswith(".id") or normalized in _PROTECTED_STRUCTURAL_PATHS:
        return False
    return True


def _normalize_error_field_path(raw_path: str, body: JsonObject) -> str:
    clean = raw_path.strip().lstrip("$.")
    if clean.startswith("resource."):
        clean = clean[9:]
    if not _safe_mutable_path(clean):
        return ""
    if _path_exists(body, clean):
        return clean
    if not clean.startswith("properties.") and isinstance(body.get("properties"), dict):
        prefixed = f"properties.{clean}"
        if _path_exists(body, prefixed):
            return prefixed
    return ""


def _path_exists(node: Any, path: str) -> bool:
    current = node
    for part in path.split("."):
        name = part.split("[", 1)[0]
        if not isinstance(current, dict) or name not in current:
            return False
        current = current[name]
        for sel in re.findall(r"\[([^\]]+)\]", part):
            if not isinstance(current, list):
                return False
            if sel.isdigit() and int(sel) < len(current):
                current = current[int(sel)]
            elif sel.startswith("name="):
                target_name = sel[5:].lower()
                matched = next(
                    (item for item in current if isinstance(item, dict) and str(item.get("name", "")).lower() == target_name),
                    None,
                )
                if matched is None:
                    return False
                current = matched
            elif sel in {"", "*"} and current:
                current = current[0]
            else:
                return False
    return True


def _delete_field_path(node: Any, segments: list[str]) -> bool:
    if not segments or not isinstance(node, dict):
        return False
    head = segments[0]
    rest = segments[1:]
    base = head.split("[", 1)[0]
    selectors = re.findall(r"\[([^\]]*)\]", head)
    if base not in node:
        return False
    if not selectors and not rest:
        node.pop(base, None)
        return True
    target = node.get(base)
    if selectors:
        if not isinstance(target, list):
            return False
        sel = selectors[0]
        changed = False
        if sel in {"", "*"}:
            for item in target:
                if rest and _delete_field_path(item, rest):
                    changed = True
            return changed
        if sel.isdigit() and int(sel) < len(target):
            return _delete_field_path(target[int(sel)], rest) if rest else False
        if sel.startswith("name="):
            tname = sel[5:].lower()
            for item in target:
                if isinstance(item, dict) and str(item.get("name", "")).lower() == tname and rest:
                    if _delete_field_path(item, rest):
                        changed = True
            return changed
        return False
    return _delete_field_path(target, rest)


def _read_field_path(node: Any, path: str) -> tuple[bool, Any]:
    current = node
    for part in path.split("."):
        base = part.split("[", 1)[0]
        if not isinstance(current, dict) or base not in current:
            return False, None
        current = current[base]
        for sel in re.findall(r"\[([^\]]+)\]", part):
            if not isinstance(current, list):
                return False, None
            if sel.isdigit() and int(sel) < len(current):
                current = current[int(sel)]
            elif sel.startswith("name="):
                tname = sel[5:].lower()
                matched = next(
                    (item for item in current if isinstance(item, dict) and str(item.get("name", "")).lower() == tname),
                    None,
                )
                if matched is None:
                    return False, None
                current = matched
            else:
                return False, None
    return True, deepcopy(current)


def _write_field_path(node: JsonObject, path: str, value: Any) -> bool:
    parts = path.split(".")
    current: Any = node
    for part in parts[:-1]:
        base = part.split("[", 1)[0]
        if not isinstance(current, dict):
            return False
        current = current.setdefault(base, {})
        for sel in re.findall(r"\[([^\]]+)\]", part):
            if not isinstance(current, list):
                return False
            if sel.isdigit() and int(sel) < len(current):
                current = current[int(sel)]
            elif sel.startswith("name="):
                tname = sel[5:].lower()
                matched = next(
                    (item for item in current if isinstance(item, dict) and str(item.get("name", "")).lower() == tname),
                    None,
                )
                if matched is None:
                    return False
                current = matched
            else:
                return False
    last = parts[-1]
    if "[" in last or not isinstance(current, dict):
        return False
    current[last] = deepcopy(value)
    return True


def _extract_error_target_candidate(exc: ArmHttpError, body: JsonObject) -> str:
    if getattr(exc, "target", ""):
        resolved_target = _normalize_error_field_path(str(exc.target), body)
        if resolved_target:
            return resolved_target
    raw_msg = str(exc)
    for match in PROPERTY_QUOTED_RE.finditer(raw_msg):
        resolved = _normalize_error_field_path(match.group(1), body)
        if resolved:
            return resolved
    for token in re.findall(r"['\"]([A-Za-z][A-Za-z0-9_.\[\]=-]{2,120})['\"]", raw_msg):
        resolved = _normalize_error_field_path(token, body)
        if resolved:
            return resolved
    return ""


def _merge_learn_refs(existing: list[JsonObject], incoming: list[JsonObject], *, limit: int = 6) -> list[JsonObject]:
    merged: list[JsonObject] = list(existing)
    seen = {str(item.get("url") or "") for item in merged if isinstance(item, dict) and item.get("url")}
    for item in incoming:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        merged.append({
            "title": str(item.get("title") or "Microsoft Learn").strip()[:120],
            "url": url,
            "snippet": str(item.get("snippet") or "").strip()[:260],
        })
        if len(merged) >= limit:
            break
    return merged


class RestoreAgentOrchestrator:
    """Coordinates Foundry Agent planning, Microsoft Learn MCP grounding, step-feedback revisions, and memory."""

    def __init__(
        self,
        *,
        config: FoundryAgentConfig,
        memory_store: AgentMemoryStore,
        api_resolver: ProviderApiResolver,
        reasoner: AgentReasoner | None = None,
        plan_store: PlanKnowledgeStore | None = None,
        learn_mcp: MicrosoftLearnMcpClient | None = None,
        procedure_store: ProcedureStore | None = None,
        feedback_store: FeedbackStore | None = None,
    ) -> None:
        self.config = config
        self.memory_store = memory_store
        self.api_resolver = api_resolver
        self.reasoner = reasoner
        self.plan_store = plan_store or PlanKnowledgeStore(memory_store.archive)
        self.learn_mcp = learn_mcp
        self.procedure_store = procedure_store or ProcedureStore(memory_store.archive)
        self.procedure_engine = ProcedureEngine(self.procedure_store)
        self.feedback_store = feedback_store or FeedbackStore(memory_store.archive)

    def _harvest_reasoner_learn_refs(self) -> list[JsonObject]:
        activity = getattr(self.reasoner, "last_mcp_activity", None)
        if not isinstance(activity, list):
            return []
        refs: list[JsonObject] = []
        for entry in activity:
            if isinstance(entry, dict) and isinstance(entry.get("references"), list):
                refs = _merge_learn_refs(refs, entry["references"])
        return refs

    def status_summary(self) -> JsonObject:
        compiled = self.memory_store.compiled_rules()
        entries: list[JsonObject] = compiled["entries"]
        learn_stats = self.learn_mcp.stats() if self.learn_mcp is not None else {}
        proc_items = self.procedure_store.list_procedures()
        evolved_procs = [p for p in proc_items if p.get("customized")]
        recent_execs = self.feedback_store.list_recent_executions(limit=5)
        proc_apis = self.procedure_store.compiled_active_rules()["apiVersions"]
        merged_learned_apis = {**proc_apis, **compiled["apiVersions"]}
        return {
            "foundryConfigured": self.config.enabled,
            "engineMode": "procedure-runbook",
            "evolutionAgentReady": self.config.enabled,
            "agentName": self.config.agent_name,
            "modelDeployment": self.config.model_deployment if self.config.enabled else "",
            "projectEndpointHost": (
                self.config.project_endpoint.split("//", 1)[-1].split("/", 1)[0]
                if self.config.enabled
                else ""
            ),
            "memoryCount": len(entries),
            "learnedApiVersionCount": len(merged_learned_apis),
            "learnedFieldRuleCount": sum(len(v) for v in compiled["dropPaths"].values())
            + sum(len(v) for v in compiled["immutablePaths"].values()),
            "learnedApiVersions": merged_learned_apis,
            "recentMemories": entries[-15:][::-1],
            "planStore": self.plan_store.summary(),
            "procedures": {
                "totalCount": len(proc_items),
                "customizedCount": len(evolved_procs),
                "aiEvolvedCount": sum(1 for p in proc_items if p.get("source") == "ai-evolved"),
                "operatorEditedCount": sum(1 for p in proc_items if p.get("source") == "operator"),
            },
            "feedback": {
                "recentExecutionCount": len(recent_execs),
                "recentExecutions": recent_execs,
            },
            "learnMcp": {
                "enabled": self.config.learn_mcp_enabled,
                "endpoint": self.config.learn_mcp_url,
                "directClientActive": self.learn_mcp is not None,
                "queryCount": int(learn_stats.get("queryCount") or 0),
                "cacheHits": int(learn_stats.get("cacheHits") or 0),
            },
        }

    def build_plan(
        self,
        *,
        mode: str,
        actions: list[JsonObject],
        warnings: list[str],
        external_references: list[JsonObject],
        task_name: str = "plan_restore_workflow",
        dynamic_scans: list[JsonObject] | None = None,
        bodies_by_source: dict[str, JsonObject] | None = None,
        target_scope: str = "",
        cross_boundary: bool = False,
        failure_context: JsonObject | None = None,
        force_replan: bool = False,
    ) -> JsonObject:
        rtypes = [str(action.get("resourceType", "")).lower() for action in actions]
        recalled = self.memory_store.recall_for_types(rtypes)
        blueprint_key, blueprint_slug = compute_blueprint_key(
            mode=mode,
            resource_types=rtypes,
            cross_boundary=cross_boundary,
            scenario_key=scenario_fingerprint(actions[0].get("cloneScenario")) if actions else "",
        )
        blueprint, _ = self.plan_store.load_blueprint(blueprint_key)
        bp_gen = int(blueprint.get("generation") or 0) if isinstance(blueprint, dict) else 0
        bp_maturity = str(blueprint.get("maturity") or "draft") if isinstance(blueprint, dict) else "draft"

        proc_specs_by_type: dict[str, JsonObject] = {}
        procedures_used: list[JsonObject] = []
        for rt in dict.fromkeys(rtypes):
            if not rt:
                continue
            pspec = self.procedure_store.get_procedure(rt)
            proc_specs_by_type[rt] = pspec
            upd_by = str(pspec.get("updatedBy") or "seed")
            procedures_used.append({
                "resourceType": rt,
                "title": pspec.get("title", rt),
                "revision": int(pspec.get("revision") or 1),
                "source": "seed" if upd_by == "seed" else ("ai-evolved" if upd_by == "ai-agent" else "operator"),
                "preferredApiVersion": pspec.get("apiPolicy", {}).get("preferredApiVersion", ""),
            })

        memory_fp = digest(encode_json({
            "memIds": [str(m.get("id") or "") for m in recalled],
            "bpGen": max(1, bp_gen),
            "procRevs": {rt: ps.get("revision", 1) for rt, ps in proc_specs_by_type.items()},
        }))[:16]
        fail_ctx_id = ""
        if isinstance(failure_context, dict) and failure_context:
            fail_ctx_id = digest(encode_json(failure_context))[:16]

        signature = compute_plan_signature(
            harness_version=HARNESS_VERSION,
            mode=mode,
            actions=actions,
            target_scope=target_scope,
            memory_fingerprint=memory_fp,
            failure_context_id=fail_ctx_id,
        )

        # Fast-reference cache hit from Azure Storage Account when exact context was already reasoned
        if not force_replan and not failure_context and actions:
            cached_plan, cached_blob = self.plan_store.lookup_cached_plan(
                signature,
                expected_blueprint_gen=bp_gen,
            )
            if isinstance(cached_plan, dict) and len(cached_plan.get("steps") or []) == len(actions):
                rehydrated_steps: list[JsonObject] = []
                for idx, (c_step, act) in enumerate(zip(cached_plan["steps"], actions, strict=True), start=1):
                    rehydrated_steps.append({
                        **(c_step if isinstance(c_step, dict) else {}),
                        "step": idx,
                        "resourceId": act["resourceId"],
                        "sourceResourceId": str(act.get("sourceResourceId") or act["resourceId"]),
                        "name": act.get("name", ""),
                        "apiVersion": act.get("apiVersion", (c_step or {}).get("apiVersion", "")),
                        "status": "skipped" if act.get("noChange") else "planned",
                        "attempts": 0,
                        "feedback": [],
                    })
                cached_plan["steps"] = rehydrated_steps
                cached_plan["blueprintKey"] = blueprint_key
                cached_plan["blueprintSlug"] = blueprint_slug
                cached_plan["crossBoundary"] = cross_boundary
                cached_plan["planStore"] = {
                    "stored": True,
                    "cacheHit": True,
                    "referenceKind": "exact-snapshot",
                    "signature": signature[:16],
                    "blueprintKey": blueprint_key,
                    "blueprintSlug": blueprint_slug,
                    "blueprintGeneration": max(1, bp_gen),
                    "blueprintMaturity": bp_maturity,
                    "savedBlob": cached_blob,
                }
                cached_plan.setdefault("timeline", []).append({
                    "at": utc_now(),
                    "phase": "plan-cache-hit",
                    "title": f"Storage Account 저장 계획 빠른 참조 완료 (세대 v{max(1, bp_gen)})",
                    "detail": "동일 형상·대상 조건으로 검증된 기존 계획을 Storage Account에서 즉시 불러왔습니다.",
                })
                return cached_plan

        bp_step_guidance = (
            blueprint.get("stepGuidance")
            if isinstance(blueprint, dict) and isinstance(blueprint.get("stepGuidance"), dict)
            else {}
        )
        steps: list[JsonObject] = []
        step_by_source_key: dict[str, int] = {}
        canonical_sources: dict[str, str] = {}
        effective_bodies: dict[str, JsonObject] = dict(bodies_by_source or {})

        for index, action in enumerate(actions, start=1):
            rtype = str(action.get("resourceType", "")).lower()
            src_id = str(action.get("sourceResourceId") or action["resourceId"])
            src_key = src_id.lower()
            step_by_source_key[src_key] = index
            canonical_sources[src_key] = src_id
            if src_key not in effective_bodies and isinstance(action.get("body"), dict):
                effective_bodies[src_key] = action["body"]
            label = PROFILE_LABELS.get(rtype, (rtype, "box"))[0]
            adj_count = len(action.get("adjustments", []))
            immutable_count = len(action.get("immutableConflicts", []))
            pspec = proc_specs_by_type.get(rtype) or self.procedure_store.get_procedure(rtype)
            raw_pexec = pspec.get("execution")
            p_exec: JsonObject = raw_pexec if isinstance(raw_pexec, dict) else {}
            bp_guide = bp_step_guidance.get(rtype) if isinstance(bp_step_guidance, dict) else None
            raw_pre = p_exec.get("preconditions")
            preconditions = (
                [str(x) for x in raw_pre]
                if isinstance(raw_pre, list) and raw_pre
                else _default_step_preconditions(mode, action, index)
            )
            verification = (
                str(bp_guide.get("verification"))
                if isinstance(bp_guide, dict) and bp_guide.get("verification")
                else (
                    str(p_exec.get("verification"))
                    if p_exec.get("verification")
                    else _default_step_verification(mode, action)
                )
            )
            default_rat = (
                str(bp_guide.get("rationale"))
                if isinstance(bp_guide, dict) and bp_guide.get("rationale")
                else (
                    str(p_exec.get("rationale"))
                    if p_exec.get("rationale")
                    else _default_step_rationale(mode, action, index, len(actions))
                )
            )
            risk = "medium" if (adj_count or immutable_count or action.get("warnings")) else "low"
            if isinstance(bp_guide, dict) and bp_guide.get("risk") in {"medium", "high"}:
                risk = str(bp_guide["risk"])
            steps.append({
                "step": index,
                "resourceId": action["resourceId"],
                "sourceResourceId": src_id,
                "name": action.get("name", ""),
                "resourceType": rtype,
                "label": label,
                "operation": action.get("operation", mode),
                "apiVersion": action.get("apiVersion", PROFILE_APIS.get(rtype, "")),
                "procedureRevision": int(pspec.get("revision") or 1),
                "noChange": bool(action.get("noChange")),
                "risk": risk,
                "preconditions": preconditions,
                "verification": verification,
                "rationale": default_rat,
                "adjustmentCount": adj_count,
                "status": "skipped" if action.get("noChange") else "planned",
                "attempts": 0,
                "feedback": [],
            })

        scans = list(dynamic_scans or [])
        if not scans and effective_bodies:
            known_ext = {str(ext.get("id") or "").lower() for ext in external_references if ext.get("id")} | set(canonical_sources.keys())
            for st in steps:
                skey = str(st["sourceResourceId"]).lower()
                if skey in effective_bodies:
                    scans.append(
                        scan_dynamic_arm_characteristics(
                            resource_id=str(st["sourceResourceId"]),
                            resource_type=str(st["resourceType"]),
                            body=effective_bodies[skey],
                            capture_api_version=str(st["apiVersion"]),
                            effective_api_version=str(st["apiVersion"]),
                            known_edge_targets=known_ext,
                        )
                    )

        # 1. Collect declarative options from Markdown Runbooks (zero LLM)
        discovered_options: list[JsonObject] = []
        seen_opt_keys: set[tuple[str, str]] = set()
        for st in steps:
            s_rid = str(st["sourceResourceId"])
            s_key = s_rid.lower()
            s_body = effective_bodies.get(s_key)
            if isinstance(s_body, dict):
                rb_opts = self.procedure_engine.collect_runbook_options(
                    resource_id=s_rid,
                    resource_type=str(st["resourceType"]),
                    step=int(st["step"]),
                    body=s_body,
                    mode=mode,
                )
                for rb_opt in rb_opts:
                    pair = (s_key, str(rb_opt["path"]).lower())
                    if pair not in seen_opt_keys:
                        seen_opt_keys.add(pair)
                        discovered_options.append(rb_opt)

        # 2. Deterministic dynamic schema scan for novel Azure API fields not yet in Runbook
        novel_schema_detected = False
        if mode in {"clone", "create"}:
            for scan in scans:
                s_rid = str(scan.get("resourceId") or "")
                s_key = s_rid.lower()
                s_rtype = str(scan.get("resourceType") or "").lower()
                pspec = proc_specs_by_type.get(s_rtype) or self.procedure_store.get_procedure(s_rtype)
                known_strips = {p.lower() for p in (pspec.get("projection", {}).get("stripPaths") or [])}
                step_no = step_by_source_key.get(s_key, 1)
                for cand in scan.get("dynamicCollisionCandidates") or []:
                    if not isinstance(cand, dict):
                        continue
                    cpath = str(cand.get("path") or "").strip()
                    if not cpath or cpath.lower() in known_strips or (s_key, cpath.lower()) in seen_opt_keys:
                        continue
                    novel_schema_detected = True
                    seen_opt_keys.add((s_key, cpath.lower()))
                    leaf = cpath.rsplit(".", 1)[-1]
                    discovered_options.append({
                        "id": f"dyn:{s_key}::{cpath.lower()}",
                        "resourceId": s_rid,
                        "step": step_no,
                        "path": cpath,
                        "title": f"스키마 감지 속성 ({leaf})",
                        "currentValue": str(cand.get("currentValue") or ""),
                        "suggestedValue": "",
                        "reason": str(cand.get("reason") or ""),
                        "deferredHint": "체크 해제 시 백업 원본(또는 Azure 기본값)으로 먼저 진행하고 완료 후 포털에서 확인합니다.",
                        "defaultMode": "deferred-portal",
                        "source": "dynamic-arm-scan",
                    })

        # Determine whether LLM (AI Evolver Agent) needs to be invoked!
        # Core Principle: Normal restore/clone runs with ZERO LLM calls using Markdown Runbooks.
        # LLM is ONLY invoked when procedure evolution / failure diagnosis / novel schema handling is needed.
        evolution_triggers: list[str] = []
        if failure_context:
            evolution_triggers.append("failure-recovery-replan")
        if force_replan:
            evolution_triggers.append("explicit-evolution-request")
        if any(rt and not self.procedure_store.has_explicit_procedure(rt) for rt in rtypes):
            evolution_triggers.append("unregistered-resource-type")
        if novel_schema_detected:
            evolution_triggers.append("novel-schema-property")

        engine_mode = "procedure-runbook"
        response_id = ""
        fallback_reason = ""
        proc_rev_text = ", ".join(f"{p['title'].split()[0]} v{p['revision']}" for p in procedures_used[:3])
        strategy = (
            str(blueprint.get("strategy"))
            if isinstance(blueprint, dict) and blueprint.get("strategy") and bp_maturity in {"verified", "battle-hardened"} and not failure_context
            else (
                f"코드 분리 절차 Runbook({proc_rev_text}) 규칙에 따라 총 {len(steps)}단계 복원·복제 절차를 결정론적으로 구성했습니다."
                if procedures_used
                else _default_plan_strategy(mode, steps, recalled, external_references)
            )
        )
        if failure_context and isinstance(failure_context, dict):
            err_summary = str(failure_context.get("errorMessage") or failure_context.get("errorCode") or "이전 실행 오류")
            live_sum = str(failure_context.get("liveSummary") or "")
            strategy = f"[오류·현재 상태 반영 재수립] {err_summary[:120]}{f' · {live_sum[:120]}' if live_sum else ''} → {strategy}"
        loop_turns = 0
        turn_log: list[JsonObject] = []
        option_insights: list[JsonObject] = []
        learn_references: list[JsonObject] = []
        learn_client = self.learn_mcp if (self.config.learn_mcp_enabled and evolution_triggers) else None

        # On-demand pre-grounding from Microsoft Learn MCP ONLY when an evolution trigger fired
        if learn_client is not None:
            if isinstance(failure_context, dict) and failure_context.get("errorCode") and rtypes:
                issue_lookup = learn_client.search_for_azure_issue(
                    resource_type=rtypes[0],
                    error_code=str(failure_context.get("errorCode") or ""),
                    extra_terms="ARM template deployment troubleshoot",
                )
                learn_references = _merge_learn_refs(learn_references, list(issue_lookup.get("references") or []))
            else:
                changed_scan = next(
                    (s for s in scans if s.get("apiChanged") or s.get("dynamicCollisionCandidates")),
                    None,
                )
                if isinstance(changed_scan, dict):
                    first_cand = (changed_scan.get("dynamicCollisionCandidates") or [{}])[0]
                    c_path = str(first_cand.get("path") or "") if isinstance(first_cand, dict) else ""
                    issue_lookup = learn_client.search_for_azure_issue(
                        resource_type=str(changed_scan.get("resourceType") or ""),
                        field_path=c_path,
                        extra_terms=str(changed_scan.get("effectiveApiVersion") or ""),
                    )
                    learn_references = _merge_learn_refs(learn_references, list(issue_lookup.get("references") or []))

        # Also inherit validated discoveredOptionsTemplate from stored blueprint when path exists in current body
        if isinstance(blueprint, dict):
            for tpl_opt in blueprint.get("discoveredOptionsTemplate") or []:
                if not isinstance(tpl_opt, dict) or not tpl_opt.get("path"):
                    continue
                tpl_path = str(tpl_opt["path"])
                tpl_rt = str(tpl_opt.get("resourceType") or "").lower()
                for st in steps:
                    if tpl_rt and str(st.get("resourceType") or "").lower() != tpl_rt:
                        continue
                    s_rid = str(st["sourceResourceId"])
                    s_key = s_rid.lower()
                    if (s_key, tpl_path.lower()) in seen_opt_keys:
                        continue
                    s_body = effective_bodies.get(s_key)
                    if isinstance(s_body, dict) and _path_exists(s_body, tpl_path):
                        seen_opt_keys.add((s_key, tpl_path.lower()))
                        discovered_options.append({
                            "id": f"bpopt:{s_key}::{tpl_path.lower()}",
                            "resourceId": s_rid,
                            "step": int(st["step"]),
                            "path": tpl_path,
                            "title": str(tpl_opt.get("title") or tpl_path),
                            "currentValue": "",
                            "suggestedValue": "",
                            "reason": str(tpl_opt.get("reason") or ""),
                            "deferredHint": str(tpl_opt.get("deferredHint") or ""),
                            "defaultMode": str(tpl_opt.get("defaultMode") or "immediate"),
                            "source": "ai-agent",
                        })

        llm_invoked = False
        if evolution_triggers and self.reasoner is not None and self.config.enabled and steps:
            llm_invoked = True
            expected_step_nums = {int(s["step"]) for s in steps}
            reasoner_ref = self.reasoner
            prior_blueprint_ctx: JsonObject | None = None
            if isinstance(blueprint, dict):
                prior_blueprint_ctx = {
                    "generation": bp_gen,
                    "maturity": bp_maturity,
                    "previousStrategy": str(blueprint.get("strategy") or "")[:300],
                    "failureLessons": list(blueprint.get("failureLessons") or [])[-6:],
                }
            feedback_ctx: JsonObject | None = None
            if isinstance(failure_context, dict) and failure_context.get("failedJobId"):
                try:
                    exec_det = self.feedback_store.get_execution_detail(str(failure_context["failedJobId"]))
                    feedback_ctx = {
                        "failedJobApiCalls": exec_det.get("apiCalls", [])[-10:],
                        "failedJobStepEvents": exec_det.get("manifest", {}).get("stepEvents", [])[-10:],
                    }
                except Exception:
                    feedback_ctx = None
            loop_payload: JsonObject = {
                "mode": mode,
                "evolutionTriggers": evolution_triggers,
                "activeProcedures": procedures_used,
                "stepCount": len(steps),
                "steps": [
                    {
                        "step": s["step"],
                        "name": s["name"],
                        "sourceResourceId": s["sourceResourceId"],
                        "resourceType": s["resourceType"],
                        "operation": s["operation"],
                        "apiVersion": s["apiVersion"],
                        "adjustmentCount": s["adjustmentCount"],
                        "noChange": s["noChange"],
                    }
                    for s in steps
                ],
                "warnings": warnings[:10],
                "externalReferenceCount": len(external_references),
                "dynamicSchemaFindings": scans[:12],
                "recalledMemories": [
                    {
                        "kind": m.get("kind"),
                        "resourceType": m.get("resourceType"),
                        "apiVersion": m.get("apiVersion"),
                        "fieldPath": m.get("fieldPath"),
                        "summary": m.get("summary") or m.get("reason"),
                    }
                    for m in recalled[-10:]
                ],
                **({"priorPlanBlueprint": prior_blueprint_ctx} if prior_blueprint_ctx else {}),
                **({"executionFailureContext": failure_context} if failure_context else {}),
                **({"flightRecorderFeedback": feedback_ctx} if feedback_ctx else {}),
                **({"microsoftLearnDocs": learn_references} if learn_references else {}),
                "responseSchema": {
                    "strategy": "Korean concise analysis & execution strategy summary",
                    "stepNotes": [{"step": 1, "rationale": "Korean rationale", "risk": "low|medium|high", "verification": "optional Korean verification"}],
                    "optionInsights": [{"optionKey": "dns|ip|subnet|pool|cert", "guidance": "Korean guidance", "recommendedMode": "immediate|deferred-portal"}],
                    "additionalOptions": [
                        {
                            "resourceId": "exact sourceResourceId from steps",
                            "path": "existing mutable dot path in resource body",
                            "title": "Korean option title",
                            "reason": "Korean reason why user may want to customize this field",
                            "suggestedValue": "optional suggested value",
                            "deferredHint": "Korean explanation when deferred to Azure Portal",
                            "defaultMode": "immediate|deferred-portal",
                        }
                    ],
                },
            }
            loop_outcome = run_agent_harness_loop(
                task=task_name,
                payload=loop_payload,
                invoke_fn=lambda t_name, env, prev_id: reasoner_ref.invoke_json(
                    t_name, env, previous_response_id=prev_id,
                ),
                normalize_fn=normalize_analysis_response,
                validate_fn=lambda norm_doc: validate_analysis_response(
                    norm_doc,
                    expected_steps=expected_step_nums,
                    bodies_by_resource_key=effective_bodies,
                    canonical_resources_by_key=canonical_sources,
                ),
                max_turns=self.config.max_loop_turns,
                learn_lookup_fn=(lambda q: learn_client.search_docs(q)) if learn_client is not None else None,
            )
            loop_turns = int(loop_outcome["turnsUsed"])
            turn_log = list(loop_outcome["turnLog"])
            response_id = str(loop_outcome.get("responseId") or "")
            learn_references = _merge_learn_refs(
                learn_references,
                list(loop_outcome.get("learnReferences") or []) + self._harvest_reasoner_learn_refs(),
            )
            if loop_outcome["ok"]:
                engine_mode = "foundry-agent"
                agent_doc = loop_outcome["data"]
                if isinstance(agent_doc.get("strategy"), str) and agent_doc["strategy"].strip():
                    strategy = agent_doc["strategy"].strip()
                notes_by_step = {
                    int(item["step"]): item
                    for item in (agent_doc.get("stepNotes") or [])
                    if isinstance(item, dict) and isinstance(item.get("step"), int)
                }
                for s in steps:
                    note = notes_by_step.get(int(s["step"]))
                    if note:
                        if isinstance(note.get("rationale"), str) and note["rationale"].strip():
                            s["rationale"] = note["rationale"].strip()
                        if note.get("risk") in {"low", "medium", "high"}:
                            s["risk"] = note["risk"]
                        if isinstance(note.get("verification"), str) and note["verification"].strip():
                            s["verification"] = note["verification"].strip()
                option_insights = list(agent_doc.get("optionInsights") or [])
                for ai_opt in agent_doc.get("additionalOptions") or []:
                    if not isinstance(ai_opt, dict):
                        continue
                    o_rid = str(ai_opt["resourceId"])
                    o_key = o_rid.lower()
                    o_path = str(ai_opt["path"])
                    dedupe_pair = (o_key, o_path.lower())
                    existing_entry = next(
                        (
                            item for item in discovered_options
                            if str(item.get("resourceId") or "").lower() == o_key
                            and str(item.get("path") or "").lower() == o_path.lower()
                        ),
                        None,
                    )
                    if existing_entry is not None:
                        existing_entry["id"] = f"aiopt:{o_key}::{o_path.lower()}"
                        existing_entry["title"] = str(ai_opt["title"])
                        existing_entry["suggestedValue"] = str(ai_opt.get("suggestedValue") or "")
                        existing_entry["reason"] = str(ai_opt.get("reason") or existing_entry.get("reason") or "")
                        existing_entry["deferredHint"] = str(ai_opt.get("deferredHint") or existing_entry.get("deferredHint") or "")
                        existing_entry["defaultMode"] = str(ai_opt.get("defaultMode") or "immediate")
                        existing_entry["source"] = "ai-agent"
                        continue
                    seen_opt_keys.add(dedupe_pair)
                    discovered_options.append({
                        "id": f"aiopt:{o_key}::{o_path.lower()}",
                        "resourceId": o_rid,
                        "step": step_by_source_key.get(o_key, 1),
                        "path": o_path,
                        "title": str(ai_opt["title"]),
                        "currentValue": "",
                        "suggestedValue": str(ai_opt.get("suggestedValue") or ""),
                        "reason": str(ai_opt.get("reason") or ""),
                        "deferredHint": str(ai_opt.get("deferredHint") or ""),
                        "defaultMode": str(ai_opt.get("defaultMode") or "immediate"),
                        "source": "ai-agent",
                    })
            else:
                fallback_reason = str(loop_outcome.get("fallbackReason") or "")[:240]

        timeline: list[JsonObject] = [
            {
                "at": utc_now(),
                "phase": "plan-created",
                "title": (
                    f"AI 절차 진화 에이전트({self.config.model_deployment}) 분석 완료 ({', '.join(evolution_triggers)} · 검증 {loop_turns}회)"
                    if engine_mode == "foundry-agent"
                    else f"절차 Runbook 인터프리터({proc_rev_text or '기본'}) 결정론적 계획 구성 완료 (LLM 미사용)"
                ),
                "detail": strategy,
                "memoryCount": len(recalled),
            }
        ]
        if learn_references:
            timeline.append({
                "at": utc_now(),
                "phase": "learn-mcp-grounded",
                "title": f"Microsoft Learn 공식 문서 MCP 참조 완료 ({len(learn_references)}건)",
                "detail": " · ".join(str(r.get("title") or "") for r in learn_references[:2]),
            })
        plan_version = (bp_gen + 1) if failure_context and bp_gen >= 1 else max(1, bp_gen)
        result_doc: JsonObject = {
            "planVersion": plan_version,
            "harnessVersion": HARNESS_VERSION,
            "engineMode": engine_mode,
            "llmInvoked": llm_invoked,
            "llmTriggerReasons": list(evolution_triggers),
            "proceduresUsed": procedures_used,
            "promotedProcedures": [],
            "foundryConfigured": self.config.enabled,
            "learnMcpEnabled": self.config.learn_mcp_enabled,
            "learnReferences": learn_references,
            "agentName": self.config.agent_name,
            "model": self.config.model_deployment if engine_mode == "foundry-agent" else "procedure-runbook",
            "responseId": response_id,
            "loopTurns": loop_turns,
            "maxLoopTurns": self.config.max_loop_turns,
            "turnLog": turn_log,
            "fallbackReason": fallback_reason,
            "strategy": strategy,
            "recalledMemories": recalled,
            "optionInsights": option_insights,
            "discoveredOptions": discovered_options,
            "dynamicSchemaScanCount": len(scans),
            "blueprintKey": blueprint_key,
            "blueprintSlug": blueprint_slug,
            "crossBoundary": cross_boundary,
            "replannedFromFailure": bool(failure_context),
            "steps": steps,
            "revisions": [],
            "timeline": timeline,
            "newMemories": [],
        }
        store_meta = self.plan_store.save_formulated_plan(
            signature=signature,
            blueprint_key=blueprint_key,
            slug=blueprint_slug,
            mode=mode,
            resource_types=rtypes,
            cross_boundary=cross_boundary,
            agent_plan=result_doc,
        )
        result_doc["planStore"] = store_meta
        return result_doc

    def adapt_step_on_error(
        self,
        *,
        agent_state: JsonObject,
        step_index: int,
        action: JsonObject,
        remaining_actions: list[JsonObject],
        exc: ArmHttpError,
        attempt: int,
        subscription_id: str,
        mode: str,
        live_body_fn: Callable[[str, str], JsonObject | None] | None = None,
        live_situation: JsonObject | None = None,
        omitted_or_kept: list[JsonObject] | None = None,
        pending_memories: list[JsonObject] | None = None,
        pending_procedure_patches: list[JsonObject] | None = None,
        flight_recorder: ArmFlightRecorder | None = None,
        job_id: str = "",
    ) -> bool:
        """Tier 1: Try deterministic Markdown Runbook remediations (0 LLM).
        Tier 2: Escalate unhandled errors to AI Procedure Evolver with Flight Recorder telemetry.
        """
        if attempt >= 4:
            return False
        rtype = str(action.get("resourceType", "")).lower()
        err_code = str(exc.code or "")
        err_target = str(getattr(exc, "target", "") or "")
        err_msg = str(getattr(exc, "error_message", "") or str(exc))
        live_summary = str((live_situation or {}).get("summary") or "")
        step_entry = _find_step(agent_state, step_index)
        if step_entry is not None:
            step_entry.setdefault("feedback", []).append({
                "at": utc_now(),
                "attempt": attempt,
                "httpStatus": exc.status,
                "code": err_code,
                "message": err_msg[:300],
                **({"liveSummary": live_summary[:200]} if live_summary else {}),
            })
        if live_summary:
            agent_state.setdefault("timeline", []).append({
                "at": utc_now(),
                "phase": "live-situation-probed",
                "step": step_index,
                "title": f"오류 발생 후 현재 Azure 상태 추가 확인 · {action.get('name', rtype)}",
                "detail": live_summary,
            })

        # If a previous retry on this step queued a candidate patch for the SAME error code and it recurred, mark failed-retry
        if pending_procedure_patches is not None and attempt > 0:
            still_pending: list[JsonObject] = []
            for cand_p in pending_procedure_patches:
                if (
                    cand_p.get("_step") == step_index
                    and str(cand_p.get("errorCode") or "").lower() == err_code.lower()
                ):
                    self.feedback_store.record_incident_event(
                        resource_type=rtype,
                        mode=mode,
                        api_version=str(action.get("apiVersion") or ""),
                        error_code=str(cand_p.get("errorCode") or err_code),
                        error_target=str(cand_p.get("errorTarget") or err_target),
                        error_message=err_msg,
                        job_id=job_id,
                        patch_attempted=cand_p.get("patch"),
                        patch_source=str(cand_p.get("source") or "ai-agent"),
                        outcome="failed-retry",
                        recent_api_calls=flight_recorder.recent_calls_for_step(step_index, limit=6) if flight_recorder else None,
                    )
                else:
                    still_pending.append(cand_p)
            pending_procedure_patches[:] = still_pending

        # -------------------------------------------------------------------
        # Tier 1: Deterministic Markdown Runbook Remediation (Zero LLM Calls)
        # -------------------------------------------------------------------
        tried_rules: set[str] = set()
        if step_entry is not None:
            tried_rules = set(step_entry.get("_triedRunbookRules") or [])
        rem_result = self.procedure_engine.try_known_remediation(
            action=action,
            exc=exc,
            mode=mode,
            subscription_id=subscription_id,
            api_resolver=self.api_resolver,
            live_body_fn=live_body_fn,
            live_situation=live_situation,
            tried_rule_ids=tried_rules,
        )
        if rem_result is not None:
            if step_entry is not None:
                step_entry["_triedRunbookRules"] = sorted(tried_rules)
            r_kind = str(rem_result.get("kind") or "runbook-remediation")
            r_reason = str(rem_result.get("reason") or "")
            if r_kind == "api-version-upgrade":
                new_ver = str(rem_result["apiVersion"])
                old_ver = str(rem_result.get("previousApiVersion") or "")
                affected = [step_index]
                for rem_offset, rem_action in enumerate(remaining_actions, start=step_index + 1):
                    if str(rem_action.get("resourceType", "")).lower() == rtype:
                        rem_action["apiVersion"] = new_ver
                        affected.append(rem_offset)
                for idx_s in affected:
                    st = _find_step(agent_state, idx_s)
                    if st is not None:
                        st["apiVersion"] = new_ver
                if pending_memories is not None:
                    pending_memories.append({
                        "_step": step_index,
                        "kind": "api_version_override",
                        "resourceType": rtype,
                        "apiVersion": new_ver,
                        "previousApiVersion": old_ver,
                        "reason": r_reason,
                        "summary": f"{rtype} 복원/복제 시 API 버전 {new_ver} 사용 (기존 {old_ver} 지원 종료 대응)",
                    })
            elif r_kind == "wait-and-retry":
                time.sleep(min(float(rem_result.get("waitSeconds") or 0.2), 1.0))
            elif rem_result.get("fieldPath") and omitted_or_kept is not None:
                omitted_or_kept.append({
                    "resourceId": action["resourceId"],
                    "name": action.get("name", ""),
                    "path": str(rem_result["fieldPath"]),
                    "change": "kept-current" if r_kind == "keep-immutable-field" else ("dropped" if r_kind == "drop-readonly-field" else "overridden"),
                    "reason": r_reason,
                })

            if isinstance(rem_result.get("procedurePatch"), dict) and pending_procedure_patches is not None:
                pending_procedure_patches.append({
                    "_step": step_index,
                    "resourceType": rtype,
                    "errorCode": err_code,
                    "errorTarget": err_target,
                    "source": "runbook-remediation",
                    "reason": r_reason,
                    "patch": rem_result["procedurePatch"],
                })
            if flight_recorder is not None:
                flight_recorder.record_step_event(
                    "runbook_remediation_applied",
                    ruleId=rem_result.get("ruleId"),
                    kind=r_kind,
                    errorCode=err_code,
                )
            _record_revision(
                agent_state,
                step_index=step_index,
                kind=r_kind,
                summary=f"{action.get('name', rtype)}: 절차 Runbook 규칙({rem_result.get('ruleId')}) 즉시 복구",
                reason=r_reason,
                details={"ruleId": rem_result.get("ruleId"), "errorCode": err_code, "liveSummary": live_summary},
            )
            return True

        # -------------------------------------------------------------------
        # Tier 2: Unhandled Failure -> Invoke AI Procedure Evolver + Flight Recorder Logs
        # -------------------------------------------------------------------
        compact_live: JsonObject = {}
        if isinstance(live_situation, dict):
            compact_live = {
                k: v
                for k, v in live_situation.items()
                if k != "targetLiveBody"
            }

        learn_client = self.learn_mcp if self.config.learn_mcp_enabled else None
        step_learn_refs: list[JsonObject] = []
        if learn_client is not None and err_code:
            issue_lookup = learn_client.search_for_azure_issue(
                resource_type=rtype,
                error_code=err_code,
                field_path=err_target,
            )
            step_learn_refs = list(issue_lookup.get("references") or [])

        feedback_telemetry = self.feedback_store.build_agent_feedback_context(
            resource_type=rtype,
            mode=mode,
            error_code=err_code,
            error_target=err_target,
            recorder=flight_recorder,
            step_index=step_index,
        )
        active_proc = self.procedure_store.get_procedure(rtype)

        agent_suggestion: JsonObject = {}
        if self.reasoner is not None and self.config.enabled:
            agent_state["llmInvoked"] = True
            agent_state["engineMode"] = "foundry-agent"
            triggers = agent_state.setdefault("llmTriggerReasons", [])
            trig_tag = f"unhandled-error:{err_code}"
            if trig_tag not in triggers:
                triggers.append(trig_tag)
            if flight_recorder is not None:
                flight_recorder.record_step_event(
                    "ai_evolver_invoked",
                    errorCode=err_code,
                    errorTarget=err_target,
                    attempt=attempt + 1,
                )
            reasoner_ref = self.reasoner
            diag_payload: JsonObject = {
                "step": step_index,
                "attempt": attempt + 1,
                "mode": mode,
                "resourceType": rtype,
                "resourceName": action.get("name", ""),
                "apiVersion": action.get("apiVersion", ""),
                "httpStatus": exc.status,
                "errorCode": err_code,
                "errorTarget": err_target,
                "supportedApiVersions": list(getattr(exc, "supported_api_versions", ()) or ()),
                "errorMessage": err_msg[:500],
                "liveSituation": compact_live,
                "activeProcedureSummary": {
                    "revision": active_proc.get("revision", 1),
                    "preferredApiVersion": active_proc.get("apiPolicy", {}).get("preferredApiVersion", ""),
                    "stripPaths": active_proc.get("projection", {}).get("stripPaths", []),
                    "immutablePaths": [p.get("path") for p in active_proc.get("projection", {}).get("immutablePaths", [])],
                    "knownRemediationIds": [r.get("id") for r in active_proc.get("knownRemediations", [])],
                },
                "flightRecorderTelemetry": feedback_telemetry,
                **({"microsoftLearnDocs": step_learn_refs} if step_learn_refs else {}),
                "remainingSteps": [
                    {
                        "step": step_index + offset,
                        "name": rem.get("name", ""),
                        "resourceType": rem.get("resourceType", ""),
                        "apiVersion": rem.get("apiVersion", ""),
                    }
                    for offset, rem in enumerate(remaining_actions[:8], start=1)
                ],
                "bodyTopKeys": list(action.get("body", {}).keys()) if isinstance(action.get("body"), dict) else [],
                "propertyKeys": (
                    list(action["body"]["properties"].keys())
                    if isinstance(action.get("body"), dict) and isinstance(action["body"].get("properties"), dict)
                    else []
                ),
                "responseSchema": {
                    "action": "upgrade_api_version | drop_field | keep_live_field | patch_conflict_value | reapply_present_target | retry_transient | abort",
                    "fieldPath": "optional primary dot path in body",
                    "fieldPaths": ["optional list of dot paths to drop or keep"],
                    "patchValue": "optional replacement string/value for IP or DNS collision",
                    "apiVersion": "optional YYYY-MM-DD GA version",
                    "waitSeconds": 0.5,
                    "reason": "Korean explanation of replan decision",
                    "operatorGuidance": "Korean guidance if action is abort and operator replan is needed",
                    "suggestedClonePrefix": "optional collision-free prefix if clone name collided",
                    "remainingStepNotes": [{"step": 2, "rationale": "updated rationale for remaining step"}],
                },
            }
            diag_loop = run_agent_harness_loop(
                task="diagnose_step_failure_and_revise_plan",
                payload=diag_payload,
                invoke_fn=lambda t_name, env, prev_id: reasoner_ref.invoke_json(
                    t_name, env, previous_response_id=prev_id,
                ),
                normalize_fn=normalize_step_diagnosis_response,
                validate_fn=lambda norm_doc: validate_step_diagnosis_response(norm_doc, allow_preview=False),
                initial_previous_response_id=str(agent_state.get("responseId") or ""),
                max_turns=min(2, self.config.max_loop_turns),
                learn_lookup_fn=(lambda q: learn_client.search_docs(q)) if learn_client is not None else None,
            )
            if diag_loop.get("responseId"):
                agent_state["responseId"] = diag_loop["responseId"]
            step_learn_refs = _merge_learn_refs(
                step_learn_refs,
                list(diag_loop.get("learnReferences") or []) + self._harvest_reasoner_learn_refs(),
            )
            if diag_loop["ok"]:
                agent_suggestion = diag_loop["data"]
                agent_state["lastDiagnosis"] = agent_suggestion
                for rnote in agent_suggestion.get("remainingStepNotes") or []:
                    if isinstance(rnote, dict) and isinstance(rnote.get("step"), int):
                        rst = _find_step(agent_state, int(rnote["step"]))
                        if rst is not None and rnote.get("rationale"):
                            rst["rationale"] = str(rnote["rationale"])

        if step_learn_refs:
            agent_state["learnReferences"] = _merge_learn_refs(
                list(agent_state.get("learnReferences") or []),
                step_learn_refs,
            )
            agent_state.setdefault("timeline", []).append({
                "at": utc_now(),
                "phase": "learn-mcp-grounded",
                "step": step_index,
                "title": f"Microsoft Learn 공식 문서 MCP 조회 ({len(step_learn_refs)}건)",
                "detail": " · ".join(str(r.get("title") or "") for r in step_learn_refs[:2]),
            })

        # 1. API version retirement / update adaptation across current + remaining steps
        low_code = err_code.lower()
        low_msg = err_msg.lower()
        supported_from_err = tuple(getattr(exc, "supported_api_versions", ()) or ())
        if (
            bool(supported_from_err)
            or "apiversion" in low_code
            or "api-version" in low_msg
            or ("noregisteredproviderfound" in low_code and "api-versions" in low_msg)
            or agent_suggestion.get("action") == "upgrade_api_version"
        ):
            suggested_ver = str(agent_suggestion.get("apiVersion") or "")
            valid_suggested = (
                bool(DATE_API_RE.fullmatch(suggested_ver))
                and not suggested_ver.endswith("-preview")
                and suggested_ver != action.get("apiVersion")
                and (not supported_from_err or suggested_ver in supported_from_err)
            )
            resolved_ver = (
                suggested_ver
                if valid_suggested
                else self.api_resolver.resolve_latest_api_version(
                    subscription_id,
                    rtype,
                    error_message=err_msg,
                    supported_from_error=supported_from_err,
                    current_api=str(action.get("apiVersion", "")),
                )
            )
            if resolved_ver and resolved_ver != action.get("apiVersion"):
                old_ver = str(action.get("apiVersion", ""))
                action["apiVersion"] = resolved_ver
                affected_steps = [step_index]
                for rem_offset, rem_action in enumerate(remaining_actions, start=step_index + 1):
                    if str(rem_action.get("resourceType", "")).lower() == rtype:
                        rem_action["apiVersion"] = resolved_ver
                        affected_steps.append(rem_offset)
                reason = (
                    str(agent_suggestion.get("reason") or "").strip()
                    or f"Azure API 버전 변경 감지({old_ver} → {resolved_ver}): 지원되는 최신 안정 API 버전으로 현재 및 후속 단계 계획을 재수립했습니다."
                )
                _record_revision(
                    agent_state,
                    step_index=step_index,
                    kind="api-version-upgrade",
                    summary=f"{action.get('name', rtype)}: API 버전 {old_ver} → {resolved_ver} 전환",
                    reason=reason,
                    details={
                        "fromApiVersion": old_ver,
                        "toApiVersion": resolved_ver,
                        "affectedSteps": affected_steps,
                        "errorCode": err_code,
                        "liveSummary": live_summary,
                    },
                )
                for idx in affected_steps:
                    st = _find_step(agent_state, idx)
                    if st is not None:
                        st["apiVersion"] = resolved_ver
                if pending_memories is not None:
                    pending_memories.append({
                        "_step": step_index,
                        "kind": "api_version_override",
                        "resourceType": rtype,
                        "apiVersion": resolved_ver,
                        "previousApiVersion": old_ver,
                        "reason": reason,
                        "summary": f"{rtype} 복원/복제 시 API 버전 {resolved_ver} 사용 (기존 {old_ver} 지원 종료/변경 대응)",
                    })
                if pending_procedure_patches is not None:
                    pending_procedure_patches.append({
                        "_step": step_index,
                        "resourceType": rtype,
                        "errorCode": err_code,
                        "errorTarget": err_target,
                        "source": "ai-agent" if agent_suggestion else "api-resolver",
                        "reason": reason,
                        "patch": {
                            "preferredApiVersion": resolved_ver,
                            "deprecatedApiVersions": [old_ver] if old_ver else [],
                        },
                    })
                return True

        # 2. Newly introduced read-only / unrecognized field or create-only immutable field
        body = action.get("body")
        if isinstance(body, dict):
            candidate_paths: list[str] = []
            for raw_p in agent_suggestion.get("fieldPaths") or []:
                if isinstance(raw_p, str) and raw_p:
                    norm_p = _normalize_error_field_path(raw_p, body)
                    if norm_p and norm_p not in candidate_paths:
                        candidate_paths.append(norm_p)
            if isinstance(agent_suggestion.get("fieldPath"), str) and agent_suggestion["fieldPath"]:
                norm_single = _normalize_error_field_path(agent_suggestion["fieldPath"], body)
                if norm_single and norm_single not in candidate_paths:
                    candidate_paths.insert(0, norm_single)
            extracted = _extract_error_target_candidate(exc, body)
            if extracted and extracted not in candidate_paths:
                candidate_paths.append(extracted)
            for sub_err in (live_situation or {}).get("subresourceErrors") or []:
                if isinstance(sub_err, dict) and sub_err.get("target"):
                    norm_sub = _normalize_error_field_path(str(sub_err["target"]), body)
                    if norm_sub and norm_sub not in candidate_paths:
                        candidate_paths.append(norm_sub)
            candidate_path = candidate_paths[0] if candidate_paths else ""

            target_live_doc: JsonObject | None = None
            if isinstance(live_situation, dict) and isinstance(live_situation.get("targetLiveBody"), dict):
                target_live_doc = live_situation["targetLiveBody"]
            elif live_body_fn is not None and (
                mode == "update" or (live_situation or {}).get("targetStatus") == "present"
            ):
                target_live_doc = live_body_fn(str(action["resourceId"]), str(action["apiVersion"]))

            is_immutable_err = (
                any(tok in low_code for tok in ("propertychangenotallowed", "cannotchange", "immutable"))
                or "cannot be changed" in low_msg
                or "is immutable" in low_msg
                or agent_suggestion.get("action") == "keep_live_field"
            )
            if is_immutable_err and candidate_paths and isinstance(target_live_doc, dict):
                kept_any: list[str] = []
                for cpath in candidate_paths:
                    found_live, live_val = _read_field_path(target_live_doc, cpath)
                    if found_live and _write_field_path(body, cpath, live_val):
                        kept_any.append(cpath)
                if kept_any:
                    joined_kept = ", ".join(kept_any)
                    reason = (
                        str(agent_suggestion.get("reason") or "").strip()
                        or f"현재 Azure 리소스 상태 확인 결과 변경 불가 속성({joined_kept})이 감지되어 라이브 값을 유지하도록 계획을 재수립했습니다."
                    )
                    for kpath in kept_any:
                        if omitted_or_kept is not None:
                            omitted_or_kept.append({
                                "resourceId": action["resourceId"],
                                "name": action.get("name", ""),
                                "path": kpath,
                                "change": "kept-current",
                                "reason": reason,
                            })
                        if pending_memories is not None and mode == "update":
                            pending_memories.append({
                                "_step": step_index,
                                "kind": "immutable_field",
                                "resourceType": rtype,
                                "fieldPath": kpath,
                                "errorCode": err_code,
                                "reason": reason,
                                "summary": f"{rtype} 업데이트 시 불변 속성 {kpath} 현재 값 유지 필요",
                            })
                    if pending_procedure_patches is not None and mode == "update":
                        pending_procedure_patches.append({
                            "_step": step_index,
                            "resourceType": rtype,
                            "errorCode": err_code,
                            "errorTarget": err_target,
                            "source": "ai-agent" if agent_suggestion else "live-probe",
                            "reason": reason,
                            "patch": {
                                "addImmutablePaths": [{"path": kp, "reason": reason} for kp in kept_any],
                            },
                        })
                    _record_revision(
                        agent_state,
                        step_index=step_index,
                        kind="keep-immutable-field",
                        summary=f"{action.get('name', rtype)}: 불변 속성 '{joined_kept}' 현재 값 유지",
                        reason=reason,
                        details={"fieldPath": candidate_path, "fieldPaths": kept_any, "errorCode": err_code, "liveSummary": live_summary},
                    )
                    return True

            # 2b. Static Private IP or Public IP DNS Label conflict resolution in clone/create
            is_ip_conflict = (
                any(tok in low_code for tok in ("ipaddressalreadyallocated", "privateipaddressinuse", "invalidprivateipaddress", "staticip"))
                or "ip address" in low_msg and ("already allocated" in low_msg or "in use" in low_msg)
            )
            is_dns_conflict = (
                mode == "clone"
                and (
                    any(tok in low_code for tok in ("dnsrecordinuse", "domainnamelabelnotavailable", "invalidparameter"))
                    and ("dns" in low_code or "domainnamelabel" in low_msg or "dns record" in low_msg)
                )
            )
            if (is_ip_conflict or (agent_suggestion.get("action") == "patch_conflict_value" and "privateipaddress" in candidate_path.lower())) and mode in {"clone", "create"}:
                from armbackup.azure_semantics import suggest_placeholder_ip

                subnet_cidrs = [str(c) for c in ((live_situation or {}).get("subnetCidrs") or []) if isinstance(c, str)]
                occupied_ips = {str(ip) for ip in ((live_situation or {}).get("occupiedIps") or []) if isinstance(ip, str)}
                ip_target_path = candidate_path if "privateipaddress" in candidate_path.lower() else ""
                cur_ip = ""
                if ip_target_path:
                    ok_r, val_r = _read_field_path(body, ip_target_path)
                    if ok_r and isinstance(val_r, str):
                        cur_ip = val_r
                else:
                    for col_name in ("frontendIPConfigurations", "ipConfigurations"):
                        for item_cfg in (body.get("properties", {}).get(col_name) or []):
                            if isinstance(item_cfg, dict) and isinstance(item_cfg.get("properties"), dict):
                                pip_v = item_cfg["properties"].get("privateIPAddress")
                                if isinstance(pip_v, str) and pip_v:
                                    cur_ip = pip_v
                                    ip_target_path = f"properties.{col_name}[name={item_cfg.get('name', '')}].properties.privateIPAddress"
                                    break
                        if ip_target_path:
                            break
                if ip_target_path:
                    avoid_set = occupied_ips | ({cur_ip} if cur_ip else set())
                    patched_ip = ""
                    raw_patch = agent_suggestion.get("patchValue")
                    if isinstance(raw_patch, str) and re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", raw_patch.strip()) and raw_patch.strip() not in avoid_set:
                        patched_ip = raw_patch.strip()
                    if not patched_ip:
                        patched_ip = suggest_placeholder_ip(subnet_cidrs, [cur_ip] if cur_ip else (), avoid_ips=avoid_set) or ""
                    if patched_ip and patched_ip != cur_ip and _write_field_path(body, ip_target_path, patched_ip):
                        if isinstance(live_situation, dict):
                            live_situation.setdefault("occupiedIps", []).append(patched_ip)
                        reason = (
                            str(agent_suggestion.get("reason") or "").strip()
                            or f"서브넷 내 사설 IP 충돌({cur_ip}) 감지 · 실시간 서브넷 대역 조회를 바탕으로 미사용 사설 IP({patched_ip})로 계획을 수정해 재시도합니다."
                        )
                        if omitted_or_kept is not None:
                            omitted_or_kept.append({
                                "resourceId": action["resourceId"],
                                "name": action.get("name", ""),
                                "path": ip_target_path,
                                "change": "overridden",
                                "reason": reason,
                            })
                        _record_revision(
                            agent_state,
                            step_index=step_index,
                            kind="resolve-ip-conflict",
                            summary=f"{action.get('name', rtype)}: 사설 IP 충돌 해소 ({cur_ip or '기존'} → {patched_ip})",
                            reason=reason,
                            details={"fieldPath": ip_target_path, "fromIp": cur_ip, "toIp": patched_ip, "errorCode": err_code, "liveSummary": live_summary},
                        )
                        return True

            if (is_dns_conflict or (agent_suggestion.get("action") == "patch_conflict_value" and "domainnamelabel" in candidate_path.lower())) and mode == "clone":
                dns_path = "properties.dnsSettings.domainNameLabel"
                ok_d, cur_dns = _read_field_path(body, dns_path)
                if ok_d and isinstance(cur_dns, str) and cur_dns:
                    raw_patch_dns = str(agent_suggestion.get("patchValue") or "").strip().lower()
                    if re.fullmatch(r"[a-z][a-z0-9-]{1,61}[a-z0-9]", raw_patch_dns) and raw_patch_dns != cur_dns:
                        next_dns = raw_patch_dns
                    else:
                        suffix = f"-r{attempt + 2}"
                        base_trimmed = cur_dns[: max(2, 63 - len(suffix))].rstrip("-")
                        next_dns = f"{base_trimmed}{suffix}"
                    if next_dns != cur_dns and _write_field_path(body, dns_path, next_dns):
                        reason = (
                            str(agent_suggestion.get("reason") or "").strip()
                            or f"공용 IP DNS 도메인 레이블 중복({cur_dns}) 감지 · 고유 레이블('{next_dns}')로 계획을 자동 수정해 재시도합니다."
                        )
                        if omitted_or_kept is not None:
                            omitted_or_kept.append({
                                "resourceId": action["resourceId"],
                                "name": action.get("name", ""),
                                "path": dns_path,
                                "change": "overridden",
                                "reason": reason,
                            })
                        _record_revision(
                            agent_state,
                            step_index=step_index,
                            kind="resolve-dns-conflict",
                            summary=f"{action.get('name', rtype)}: DNS 레이블 중복 해소 ({cur_dns} → {next_dns})",
                            reason=reason,
                            details={"fieldPath": dns_path, "fromDns": cur_dns, "toDns": next_dns, "errorCode": err_code},
                        )
                        return True

            is_readonly_or_unsupported = (
                any(
                    tok in low_code
                    for tok in (
                        "readonly",
                        "unrecognized",
                        "invalidparameter",
                        "invalidproperty",
                        "cannotspecify",
                        "notallowed",
                        "provisioningfailed",
                        "rejected",
                        "unsupported",
                    )
                )
                or "read-only" in low_msg
                or "readonly" in low_msg
                or "is not recognized" in low_msg
                or agent_suggestion.get("action") == "drop_field"
            )
            if is_readonly_or_unsupported and candidate_paths:
                dropped_any: list[str] = []
                for cpath in candidate_paths:
                    if not _safe_drop_path(cpath):
                        continue
                    if _delete_field_path(body, cpath.split(".")):
                        dropped_any.append(cpath)
                        for rem_action in remaining_actions:
                            if str(rem_action.get("resourceType", "")).lower() == rtype and isinstance(rem_action.get("body"), dict):
                                _delete_field_path(rem_action["body"], cpath.split("."))
                if dropped_any:
                    joined_dropped = ", ".join(dropped_any)
                    reason = (
                        str(agent_suggestion.get("reason") or "").strip()
                        or f"Azure 제어 평면에서 거부된 속성({joined_dropped})을 제외하도록 현재 및 후속 단계 계획을 재수립하고 재시도합니다."
                    )
                    for dpath in dropped_any:
                        if omitted_or_kept is not None:
                            omitted_or_kept.append({
                                "resourceId": action["resourceId"],
                                "name": action.get("name", ""),
                                "path": dpath,
                                "change": "dropped",
                                "reason": reason,
                            })
                        if pending_memories is not None:
                            pending_memories.append({
                                "_step": step_index,
                                "kind": "drop_field",
                                "resourceType": rtype,
                                "fieldPath": dpath,
                                "errorCode": err_code,
                                "reason": reason,
                                "summary": f"{rtype} 복원/복제 투영 시 {dpath} 자동 제외",
                            })
                    if pending_procedure_patches is not None:
                        pending_procedure_patches.append({
                            "_step": step_index,
                            "resourceType": rtype,
                            "errorCode": err_code,
                            "errorTarget": err_target,
                            "source": "ai-agent" if agent_suggestion else "live-probe",
                            "reason": reason,
                            "patch": {
                                "addStripPaths": list(dropped_any),
                            },
                        })
                    _record_revision(
                        agent_state,
                        step_index=step_index,
                        kind="drop-readonly-field",
                        summary=f"{action.get('name', rtype)}: 미지원·읽기전용 속성 '{joined_dropped}' 제외",
                        reason=reason,
                        details={"fieldPath": candidate_path, "fieldPaths": dropped_any, "errorCode": err_code, "liveSummary": live_summary},
                    )
                    return True

        # 3. Transient conflict / dependency stabilization / parent propagation
        dep_in_progress = bool((live_situation or {}).get("dependencyInProgress"))
        is_transient = (
            (
                exc.status in {404, 409, 429, 503}
                and (
                    any(
                        tok in low_code
                        for tok in (
                            "anotheroperationinprogress",
                            "resourceinuse",
                            "retryableerror",
                            "conflict",
                            "parentresourcenotfound",
                            "referencedresourcenotprovisioning",
                        )
                    )
                    or "another operation" in low_msg
                    or "in progress" in low_msg
                    or dep_in_progress
                )
            )
            or agent_suggestion.get("action") in {"retry_transient", "reapply_present_target"}
        )
        if is_transient and attempt < 3:
            wait_sec = float(agent_suggestion.get("waitSeconds") or 0.15)
            wait_sec = max(0.1, min(wait_sec, 1.0))
            reason = (
                str(agent_suggestion.get("reason") or "").strip()
                or "실시간 Azure 의존 리소스 상태 확인 결과 선행 프로비저닝 전이 중이어서 안정화 대기 후 단계를 반복 수행합니다."
            )
            _record_revision(
                agent_state,
                step_index=step_index,
                kind="stabilize-retry",
                summary=f"{action.get('name', rtype)}: 실시간 상태 확인 및 안정화 후 재시도",
                reason=reason,
                details={"httpStatus": exc.status, "errorCode": err_code, "liveSummary": live_summary},
            )
            time.sleep(wait_sec)
            return True

        return False

    def build_failure_recovery_proposal(
        self,
        *,
        agent_state: JsonObject,
        plan: JsonObject,
        failed_step_index: int,
        failed_action: JsonObject | None,
        exc: BaseException,
        live_situation: JsonObject | None,
        applied_resources: list[str],
        write_attempted: bool,
    ) -> JsonObject:
        """Build an actionable operator-facing replan proposal combining failure & live Azure probes."""
        mode = str(plan.get("operationMode") or plan.get("mode") or "restore")
        err_code = str(getattr(exc, "code", "") or type(exc).__name__)
        http_status = int(getattr(exc, "status", 0) or 0)
        err_msg = str(exc)[:400]
        raw_last_diag = agent_state.get("lastDiagnosis")
        last_diag: JsonObject = raw_last_diag if isinstance(raw_last_diag, dict) else {}
        live_summary = str((live_situation or {}).get("summary") or "실시간 Azure 리소스 상태 확인 완료")
        target_status = str((live_situation or {}).get("targetStatus") or "unknown")
        target_prov = str((live_situation or {}).get("provisioningState") or "")

        low_err = f"{err_code} {err_msg}".lower()
        suggested_prefix = str(last_diag.get("suggestedClonePrefix") or "").strip().lower()
        if mode == "clone" and not suggested_prefix and (
            any(tok in low_err for tok in ("alreadyexists", "alreadytaken", "vaultalreadyexists", "accountnameinvalid", "create-only target exists"))
        ):
            cur_name = str((failed_action or {}).get("name") or "")
            cur_prefix = cur_name.split("-", 1)[0] if "-" in cur_name else "copy"
            m_num = re.match(r"^([a-z][a-z0-9-]*?)(\d+)$", cur_prefix)
            if m_num:
                suggested_prefix = f"{m_num.group(1)}{int(m_num.group(2)) + 1}"[:20]
            else:
                suggested_prefix = f"{cur_prefix[:17]}2"

        guidance = str(last_diag.get("operatorGuidance") or last_diag.get("reason") or "").strip()
        if not guidance:
            if suggested_prefix:
                guidance = f"대상 이름 중복 또는 기존 리소스 충돌이 확인되었습니다. 추천 접두사('{suggested_prefix}') 또는 새 이름을 적용해 계획을 다시 수립하세요."
            elif "authorizationfailed" in low_err or http_status == 403:
                guidance = "관리 ID(Managed Identity)의 대상 범위 쓰기 권한(RBAC)을 확인한 뒤 오류·현재 상태를 반영해 계획을 다시 수립하세요."
            elif "policy" in low_err or "disallowedby" in low_err:
                guidance = "Azure Policy 제약(필수 태그·허용 리전·SKU)이 감지되었습니다. 고급 설정 또는 맞춤 옵션을 조정해 계획을 다시 수립하세요."
            elif applied_resources:
                guidance = f"선행 {len(applied_resources)}개 리소스는 이미 정상 적용되었습니다. 현재 Azure 상태를 반영해 이미 생성된 리소스를 재사용하고 실패 단계부터 이어서 계획을 다시 수립합니다."
            else:
                guidance = "실행 오류와 실시간 Azure 리소스 상태를 반영해 보정된 복원·복제 계획을 다시 수립하고 필요한 단계를 반복 수행할 수 있습니다."

        failed_target_id = str((failed_action or {}).get("resourceId") or "")
        failed_target_created = bool(write_attempted and failed_target_id and target_status == "present")

        learn_refs = list(agent_state.get("learnReferences") or [])
        learn_client = self.learn_mcp if self.config.learn_mcp_enabled else None
        if not learn_refs and learn_client is not None and (failed_action or err_code):
            issue_lookup = learn_client.search_for_azure_issue(
                resource_type=str((failed_action or {}).get("resourceType") or ""),
                error_code=err_code,
                extra_terms="troubleshoot",
            )
            learn_refs = list(issue_lookup.get("references") or [])
            if learn_refs:
                agent_state["learnReferences"] = _merge_learn_refs(
                    list(agent_state.get("learnReferences") or []),
                    learn_refs,
                )

        return {
            "generatedAt": utc_now(),
            "planId": str(plan.get("id") or ""),
            "sourceRunId": str(plan.get("sourceRunId") or ""),
            "mode": mode,
            "failedStep": {
                "step": failed_step_index,
                "name": str((failed_action or {}).get("name") or ""),
                "resourceId": failed_target_id,
                "sourceResourceId": str((failed_action or {}).get("sourceResourceId") or failed_target_id),
                "resourceType": str((failed_action or {}).get("resourceType") or ""),
                "apiVersion": str((failed_action or {}).get("apiVersion") or ""),
            },
            "errorCode": err_code,
            "httpStatus": http_status,
            "errorMessage": err_msg,
            "liveSummary": live_summary,
            "targetStatus": target_status,
            "targetProvisioningState": target_prov,
            "alreadyAppliedResourceIds": list(applied_resources),
            "failedTargetCreatedInAzure": failed_target_created,
            "suggestedClonePrefix": suggested_prefix,
            "operatorGuidance": guidance,
            "learnReferences": learn_refs[:4],
            "canReplan": True,
        }

    def finalize_execution(
        self,
        *,
        agent_state: JsonObject,
        mode: str,
        run_id: str,
        succeeded: bool,
        pending_memories: list[JsonObject],
        pending_procedure_patches: list[JsonObject] | None = None,
        job_id: str = "",
        failure_lesson: JsonObject | None = None,
    ) -> list[JsonObject]:
        steps = agent_state.get("steps") or []
        verified_steps = {
            int(s["step"])
            for s in steps
            if isinstance(s, dict) and s.get("status") in {"applied", "succeeded"} and isinstance(s.get("step"), int)
        }
        fully_verified_steps = {
            int(s["step"])
            for s in steps
            if isinstance(s, dict) and s.get("status") == "succeeded" and isinstance(s.get("step"), int)
        }
        executed_types = sorted({
            str(s.get("resourceType", "")).lower()
            for s in steps
            if isinstance(s, dict) and s.get("status") == "succeeded" and s.get("resourceType")
        })
        revisions = agent_state.get("revisions") or []
        candidates = [
            {**{k: v for k, v in item.items() if k != "_step"}, "runId": run_id}
            for item in pending_memories
            if succeeded and (item.get("_step") is None or int(item["_step"]) in verified_steps)
        ]
        if succeeded and revisions and executed_types:
            rev_summaries = "; ".join(str(r.get("summary", "")) for r in revisions[:3] if isinstance(r, dict))
            candidates.append({
                "kind": "execution_insight",
                "resourceType": executed_types[0],
                "mode": mode,
                "runId": run_id,
                "outcome": "succeeded_after_adaptation",
                "summary": f"{mode} 수행 중 {len(revisions)}건의 계획 보정({rev_summaries})을 통해 성공적으로 완료됨",
            })
        saved = self.memory_store.record_memories(candidates) if candidates else []
        agent_state["newMemories"] = saved

        # Promote procedure patches ONLY when post-write verification succeeded!
        promoted_procedures: list[JsonObject] = []
        for p_entry in pending_procedure_patches or []:
            p_step = int(p_entry.get("_step") or 0)
            p_rtype = str(p_entry.get("resourceType") or "").lower()
            p_code = str(p_entry.get("errorCode") or "")
            p_target = str(p_entry.get("errorTarget") or "")
            p_patch = p_entry.get("patch") if isinstance(p_entry.get("patch"), dict) else None
            if not p_rtype or not p_patch:
                continue
            if succeeded and (p_step == 0 or p_step in fully_verified_steps):
                promoted = self.procedure_store.promote_evolved_patch(
                    p_rtype,
                    p_patch,
                    job_id=job_id,
                    error_code=p_code,
                    reason=str(p_entry.get("reason") or ""),
                )
                if promoted is not None:
                    promoted_procedures.append(promoted)
                    self.feedback_store.record_incident_event(
                        resource_type=p_rtype,
                        mode=mode,
                        api_version=str(p_patch.get("preferredApiVersion") or ""),
                        error_code=p_code,
                        error_target=p_target,
                        job_id=job_id,
                        patch_attempted=p_patch,
                        patch_source=str(p_entry.get("source") or "ai-agent"),
                        outcome="verified-promoted",
                        promoted_revision=int(promoted["toRevision"]),
                    )
            else:
                self.feedback_store.record_incident_event(
                    resource_type=p_rtype,
                    mode=mode,
                    api_version="",
                    error_code=p_code,
                    error_target=p_target,
                    error_message=str((failure_lesson or {}).get("liveSummary") or ""),
                    job_id=job_id,
                    patch_attempted=p_patch,
                    patch_source=str(p_entry.get("source") or "ai-agent"),
                    outcome="failed-retry",
                )
        if not succeeded and failure_lesson and failure_lesson.get("resourceType") and failure_lesson.get("errorCode"):
            self.feedback_store.record_incident_event(
                resource_type=str(failure_lesson["resourceType"]),
                mode=mode,
                api_version="",
                error_code=str(failure_lesson["errorCode"]),
                error_message=str(failure_lesson.get("liveSummary") or ""),
                job_id=job_id,
                outcome="unresolved",
            )
        agent_state["promotedProcedures"] = promoted_procedures
        bp_key = str(agent_state.get("blueprintKey") or "")
        bp_slug = str(agent_state.get("blueprintSlug") or "")
        all_step_types = [str(s.get("resourceType") or "").lower() for s in steps if isinstance(s, dict) and s.get("resourceType")]
        if not bp_key and all_step_types:
            bp_key, bp_slug = compute_blueprint_key(
                mode=mode,
                resource_types=all_step_types,
                cross_boundary=bool(agent_state.get("crossBoundary")),
                scenario_key=scenario_fingerprint(agent_state.get("cloneScenario")),
            )
        bp_evolution = self.plan_store.evolve_from_execution(
            blueprint_key=bp_key,
            slug=bp_slug,
            mode=mode,
            resource_types=all_step_types,
            cross_boundary=bool(agent_state.get("crossBoundary")),
            agent_state=agent_state,
            succeeded=succeeded,
            pending_memories=pending_memories,
            failure_lesson=failure_lesson,
        )
        if bp_evolution is not None:
            agent_state["evolvedBlueprint"] = bp_evolution
        agent_state.setdefault("timeline", []).append({
            "at": utc_now(),
            "phase": "completed" if succeeded else "failed",
            "title": (
                f"작업 완료 · 계획 세대 v{bp_evolution['generation']} 저장 및 진화 메모리 {len(saved)}건 축적"
                if succeeded and bp_evolution and saved
                else (
                    f"모든 계획 단계 검증 완료 · Storage Account 계획 세대 v{bp_evolution['generation']} 갱신"
                    if succeeded and bp_evolution
                    else ("모든 계획 단계 검증 및 수행 완료" if succeeded else "작업 중단 · 실시간 오류 진단 및 계획 진화 교훈 저장 완료")
                )
            ),
            "detail": (
                f"총 {len(steps)}단계 중 계획 수정 {len(revisions)}건 반영"
                if revisions
                else f"총 {len(steps)}단계 초기 계획대로 완료"
            ),
            "savedMemoryCount": len(saved),
        })
        return saved


def _find_step(agent_state: JsonObject, step_index: int) -> JsonObject | None:
    for item in agent_state.get("steps") or []:
        if isinstance(item, dict) and item.get("step") == step_index:
            return item
    return None


def _record_revision(
    agent_state: JsonObject,
    *,
    step_index: int,
    kind: str,
    summary: str,
    reason: str,
    details: JsonObject,
) -> None:
    next_ver = int(agent_state.get("planVersion", 1)) + 1
    agent_state["planVersion"] = next_ver
    revision: JsonObject = {
        "version": next_ver,
        "at": utc_now(),
        "step": step_index,
        "kind": kind,
        "summary": summary,
        "reason": reason,
        **details,
    }
    agent_state.setdefault("revisions", []).append(revision)
    agent_state.setdefault("timeline", []).append({
        "at": revision["at"],
        "phase": "plan-revised",
        "step": step_index,
        "title": f"계획 v{next_ver} 자동 수정 · {summary}",
        "detail": reason,
    })
    step_entry = _find_step(agent_state, step_index)
    if step_entry is not None:
        step_entry["revised"] = True
        step_entry["revisionSummary"] = summary


def _default_step_preconditions(mode: str, action: JsonObject, index: int) -> list[str]:
    checks: list[str] = []
    if index > 1:
        checks.append("선행 위상(공유/전용 의존성 또는 부모 리소스) 프로비저닝 완료 확인")
    if mode == "update":
        checks.append("안전 백업(Safety Snapshot) 검증 및 불변 속성 충돌 정책 적용")
    elif mode == "clone":
        checks.append("복제 대상 이름·서브넷/IP 충돌 해소 및 참조 리소스 ID 재매핑 확인")
    else:
        checks.append("대상 리소스 부재 확인 및 제어 평면 허용 스키마 투영 검증")
    return checks


def _default_step_verification(mode: str, action: JsonObject) -> str:
    rtype = str(action.get("resourceType", "")).lower()
    if mode == "clone":
        return f"신규 복제 리소스 PUT 응답 및 provisioningState=Succeeded 확인 ({rtype})"
    return "ARM 비동기 작업 완료 대기 후 백업 형상 대비 실시간 드리프트 재비교"


def _default_step_rationale(mode: str, action: JsonObject, step: int, total: int) -> str:
    label = PROFILE_LABELS.get(str(action.get("resourceType", "")).lower(), (action.get("resourceType", ""), "box"))[0]
    adj = len(action.get("adjustments", []))
    if action.get("noChange"):
        return f"{label} 현재 상태가 이미 목표 형상과 일치하여 쓰기 호출을 생략합니다."
    suffix = f" (속성 보정 {adj}건 반영)" if adj else ""
    mode_ko = "복제 생성" if mode == "clone" else ("재생성" if mode == "create" else "제자리 복원")
    return f"[{step}/{total}] 의존성 위상 순서에 따라 {label} '{action.get('name', '')}' {mode_ko} 수행{suffix}"


def _default_plan_strategy(
    mode: str,
    steps: list[JsonObject],
    recalled: list[JsonObject],
    external_refs: list[JsonObject],
) -> str:
    active_count = sum(1 for s in steps if not s.get("noChange"))
    skipped_count = len(steps) - active_count
    mode_ko = "복제" if mode == "clone" else ("재생성" if mode == "create" else "복원")
    parts = [f"총 {len(steps)}개 리소스를 위상 정렬 순서로 {mode_ko}합니다(실행 {active_count}건"]
    if skipped_count:
        parts[0] += f", 변경 없음 생략 {skipped_count}건"
    parts[0] += ")."
    if external_refs:
        parts.append(f"외부 공유 인프라 참조 {len(external_refs)}건의 존재 여부를 사전 검증했습니다.")
    if recalled:
        parts.append(f"이전 실행에서 축적된 진화 메모리 {len(recalled)}건을 계획에 반영했습니다.")
    parts.append("각 단계 실행 직후 ARM 응답 피드백을 수집해 API 버전·읽기 전용/불변 속성 변화가 감지되면 계획을 실시간 보정합니다.")
    return " ".join(parts)
