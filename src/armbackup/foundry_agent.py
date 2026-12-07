"""Microsoft Foundry Agent orchestrator, step-feedback plan adapter, and Blob-backed evolutionary memory.

All persistent agent memories are stored strictly as write-once JSON objects under
``console/agent-memory/`` in ``Archive`` (Azure Storage Blob / LocalArchive) — no database is used.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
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
from armbackup.contracts import (
    ArmHttpError,
    BackupError,
    BrowseArchive,
    JsonObject,
    encode_json,
    utc_now,
)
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
        return cls(
            project_endpoint=endpoint,
            model_deployment=model,
            agent_name=agent_name,
            memory_store_name=memory_store,
            timeout_seconds=timeout,
            max_loop_turns=max_turns,
        )


class FoundryProjectClient:
    """Model-agnostic Microsoft Foundry Agent client (Prompt Agents + Direct Responses fallback)."""

    def __init__(self, config: FoundryAgentConfig, credential_obj: Any) -> None:
        self.config = config
        self._token_provider = get_bearer_token_provider(credential_obj, FOUNDRY_SCOPE)
        self._session = requests.Session()
        self._agent_ready = False
        self._synced_signature = ""
        self._direct_model_only = False

    def _headers(self) -> dict[str, str]:
        token = self._token_provider()
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

    def _build_definition(self) -> JsonObject:
        tools: list[JsonObject] = []
        if self.config.memory_store_name:
            tools.append({
                "type": "memory_search_preview",
                "memory_store_name": self.config.memory_store_name,
                "scope": "armbackup-restore-evolution",
            })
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
        sig = f"{self.config.agent_name}::{instruction_fingerprint(self.config.model_deployment)}"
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
        if resp.status_code == 409:
            # Existing agent name: publish a new version so model/instruction switches take effect
            ver_url = f"{self.config.project_endpoint}/agents/{self.config.agent_name}/versions?api-version=v1"
            try:
                self._session.post(
                    ver_url,
                    headers=self._headers(),
                    json={"definition": definition},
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
        self._synced_signature = sig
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
        self.ensure_agent()
        serialized_input = json.dumps({"task": task, **payload}, ensure_ascii=False)
        url = f"{self.config.project_endpoint}/openai/v1/responses"

        def _post_responses(use_direct_model: bool, prev_id: str) -> requests.Response:
            req_body: JsonObject = (
                {
                    "model": self.config.model_deployment,
                    "instructions": AGENT_SYSTEM_INSTRUCTIONS,
                    "input": serialized_input,
                }
                if use_direct_model
                else {
                    "agent_reference": {"name": self.config.agent_name, "type": "agent_reference"},
                    "input": serialized_input,
                }
            )
            if prev_id:
                req_body["previous_response_id"] = prev_id
            return self._session.post(
                url,
                headers=self._headers(),
                json=req_body,
                timeout=self.config.timeout_seconds,
            )

        resp = _post_responses(self._direct_model_only, previous_response_id)
        if resp.status_code in {400, 404, 422} and previous_response_id:
            # Stateless retry if the switched model does not support previous_response_id chaining
            resp = _post_responses(self._direct_model_only, "")
        if resp.status_code in {400, 404, 422} and not self._direct_model_only:
            # Direct model fallback if the switched model cannot be invoked via agent_reference
            fallback_resp = _post_responses(True, "")
            if fallback_resp.ok:
                self._direct_model_only = True
                resp = fallback_resp
        resp.raise_for_status()
        raw_doc = resp.json()
        response_id = str(raw_doc.get("id", "")) if isinstance(raw_doc, dict) else ""
        text = _extract_response_text(raw_doc)
        parsed = _extract_json_object(text)
        return parsed, response_id


def _extract_response_text(doc: Any) -> str:
    return _harness_extract_text(doc)


def _extract_json_object(text: str) -> JsonObject:
    return parse_model_json_object(text)


class AgentMemoryStore:
    """Write-once evolutionary memory store backed strictly by Blob/Local Archive."""

    def __init__(self, archive: BrowseArchive) -> None:
        self.archive = archive

    def list_entries(self, *, limit: int = 200) -> list[JsonObject]:
        try:
            names = sorted(self.archive.names(AGENT_MEMORY_PREFIX, limit=max(limit, 50)))
        except Exception:
            return []
        entries: list[JsonObject] = []
        for name in names[-limit:]:
            if not name.endswith(".json"):
                continue
            try:
                raw = json.loads(self.archive.get(name).decode("utf-8"))
            except Exception:
                continue
            if isinstance(raw, dict) and isinstance(raw.get("kind"), str):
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
        compiled = self.compiled_rules()
        with learned_evolution_scope(
            api_versions=compiled["apiVersions"],
            drop_paths=compiled["dropPaths"],
        ):
            yield compiled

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


class RestoreAgentOrchestrator:
    """Coordinates Foundry Agent planning, step-by-step feedback revisions, and self-evolving memory."""

    def __init__(
        self,
        *,
        config: FoundryAgentConfig,
        memory_store: AgentMemoryStore,
        api_resolver: ProviderApiResolver,
        reasoner: AgentReasoner | None = None,
    ) -> None:
        self.config = config
        self.memory_store = memory_store
        self.api_resolver = api_resolver
        self.reasoner = reasoner

    def status_summary(self) -> JsonObject:
        compiled = self.memory_store.compiled_rules()
        entries: list[JsonObject] = compiled["entries"]
        return {
            "foundryConfigured": self.config.enabled,
            "engineMode": "foundry-agent" if self.config.enabled else "adaptive-local",
            "agentName": self.config.agent_name,
            "modelDeployment": self.config.model_deployment if self.config.enabled else "",
            "projectEndpointHost": (
                self.config.project_endpoint.split("//", 1)[-1].split("/", 1)[0]
                if self.config.enabled
                else ""
            ),
            "memoryCount": len(entries),
            "learnedApiVersionCount": len(compiled["apiVersions"]),
            "learnedFieldRuleCount": sum(len(v) for v in compiled["dropPaths"].values())
            + sum(len(v) for v in compiled["immutablePaths"].values()),
            "learnedApiVersions": compiled["apiVersions"],
            "recentMemories": entries[-15:][::-1],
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
    ) -> JsonObject:
        rtypes = [str(action.get("resourceType", "")).lower() for action in actions]
        recalled = self.memory_store.recall_for_types(rtypes)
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
            preconditions = _default_step_preconditions(mode, action, index)
            verification = _default_step_verification(mode, action)
            risk = "medium" if (adj_count or immutable_count or action.get("warnings")) else "low"
            steps.append({
                "step": index,
                "resourceId": action["resourceId"],
                "sourceResourceId": src_id,
                "name": action.get("name", ""),
                "resourceType": rtype,
                "label": label,
                "operation": action.get("operation", mode),
                "apiVersion": action.get("apiVersion", PROFILE_APIS.get(rtype, "")),
                "noChange": bool(action.get("noChange")),
                "risk": risk,
                "preconditions": preconditions,
                "verification": verification,
                "rationale": _default_step_rationale(mode, action, index, len(actions)),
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

        # Deterministic baseline dynamic options surfaced when Azure APIs introduce new unique/secret fields
        discovered_options: list[JsonObject] = []
        seen_opt_keys: set[tuple[str, str]] = set()
        if mode in {"clone", "create"}:
            for scan in scans:
                s_rid = str(scan.get("resourceId") or "")
                s_key = s_rid.lower()
                step_no = step_by_source_key.get(s_key, 1)
                for cand in scan.get("dynamicCollisionCandidates") or []:
                    if not isinstance(cand, dict):
                        continue
                    cpath = str(cand.get("path") or "").strip()
                    if not cpath or (s_key, cpath.lower()) in seen_opt_keys:
                        continue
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

        engine_mode = "adaptive-local"
        response_id = ""
        fallback_reason = ""
        strategy = _default_plan_strategy(mode, steps, recalled, external_references)
        loop_turns = 0
        turn_log: list[JsonObject] = []
        option_insights: list[JsonObject] = []

        if self.reasoner is not None and self.config.enabled and steps:
            expected_step_nums = {int(s["step"]) for s in steps}
            reasoner_ref = self.reasoner
            loop_payload: JsonObject = {
                "mode": mode,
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
            )
            loop_turns = int(loop_outcome["turnsUsed"])
            turn_log = list(loop_outcome["turnLog"])
            response_id = str(loop_outcome.get("responseId") or "")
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
                    f"Foundry Agent({self.config.model_deployment}) 리소스 분석 및 계획 수립 완료 (검증 루프 {loop_turns}회)"
                    if engine_mode == "foundry-agent"
                    else "적응형 제어 평면 에이전트 리소스 분석 및 계획 수립 완료"
                ),
                "detail": strategy,
                "memoryCount": len(recalled),
            }
        ]
        return {
            "planVersion": 1,
            "harnessVersion": HARNESS_VERSION,
            "engineMode": engine_mode,
            "foundryConfigured": self.config.enabled,
            "agentName": self.config.agent_name,
            "model": self.config.model_deployment if engine_mode == "foundry-agent" else "built-in-adaptive",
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
            "steps": steps,
            "revisions": [],
            "timeline": timeline,
            "newMemories": [],
        }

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
        omitted_or_kept: list[JsonObject] | None = None,
        pending_memories: list[JsonObject] | None = None,
    ) -> bool:
        """Inspect step failure feedback, optionally consult Foundry Agent, and revise the live plan if safe."""
        if attempt >= 3:
            return False
        rtype = str(action.get("resourceType", "")).lower()
        err_code = str(exc.code or "")
        err_msg = str(exc)
        step_entry = _find_step(agent_state, step_index)
        if step_entry is not None:
            step_entry.setdefault("feedback", []).append({
                "at": utc_now(),
                "attempt": attempt,
                "httpStatus": exc.status,
                "code": err_code,
                "message": err_msg[:300],
            })

        agent_suggestion: JsonObject = {}
        if self.reasoner is not None and self.config.enabled:
            reasoner_ref = self.reasoner
            diag_payload: JsonObject = {
                "step": step_index,
                "mode": mode,
                "resourceType": rtype,
                "resourceName": action.get("name", ""),
                "apiVersion": action.get("apiVersion", ""),
                "httpStatus": exc.status,
                "errorCode": err_code,
                "errorTarget": str(getattr(exc, "target", "") or ""),
                "supportedApiVersions": list(getattr(exc, "supported_api_versions", ()) or ()),
                "errorMessage": err_msg[:500],
                "bodyTopKeys": list(action.get("body", {}).keys()) if isinstance(action.get("body"), dict) else [],
                "propertyKeys": (
                    list(action["body"]["properties"].keys())
                    if isinstance(action.get("body"), dict) and isinstance(action["body"].get("properties"), dict)
                    else []
                ),
                "responseSchema": {
                    "action": "upgrade_api_version | drop_field | keep_live_field | retry_transient | abort",
                    "fieldPath": "optional dot path in body",
                    "apiVersion": "optional YYYY-MM-DD GA version",
                    "reason": "Korean explanation",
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
            )
            if diag_loop.get("responseId"):
                agent_state["responseId"] = diag_loop["responseId"]
            if diag_loop["ok"]:
                agent_suggestion = diag_loop["data"]

        # 1. API version retirement / update adaptation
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
                    or f"Azure API 버전 변경 감지({old_ver} → {resolved_ver}): 지원되는 최신 안정 API 버전으로 작업 계획을 자동 수정했습니다."
                )
                _record_revision(
                    agent_state,
                    step_index=step_index,
                    kind="api-version-upgrade",
                    summary=f"{action.get('name', rtype)}: API 버전 {old_ver} → {resolved_ver} 전환",
                    reason=reason,
                    details={"fromApiVersion": old_ver, "toApiVersion": resolved_ver, "affectedSteps": affected_steps},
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
                return True

        # 2. Newly introduced read-only / unrecognized field or create-only immutable field
        body = action.get("body")
        if isinstance(body, dict):
            candidate_path = ""
            if isinstance(agent_suggestion.get("fieldPath"), str) and agent_suggestion["fieldPath"]:
                candidate_path = _normalize_error_field_path(agent_suggestion["fieldPath"], body)
            if not candidate_path:
                candidate_path = _extract_error_target_candidate(exc, body)

            is_immutable_err = (
                any(tok in low_code for tok in ("propertychangenotallowed", "cannotchange", "immutable"))
                or "cannot be changed" in low_msg
                or "is immutable" in low_msg
                or agent_suggestion.get("action") == "keep_live_field"
            )
            if is_immutable_err and mode == "update" and candidate_path and live_body_fn is not None:
                live_doc = live_body_fn(str(action["resourceId"]), str(action["apiVersion"]))
                if isinstance(live_doc, dict):
                    found_live, live_val = _read_field_path(live_doc, candidate_path)
                    if found_live and _write_field_path(body, candidate_path, live_val):
                        reason = (
                            str(agent_suggestion.get("reason") or "").strip()
                            or f"생성 후 변경 불가 속성({candidate_path})이 감지되어 현재 라이브 값을 유지하고 나머지 형상 복원을 계속합니다."
                        )
                        if omitted_or_kept is not None:
                            omitted_or_kept.append({
                                "resourceId": action["resourceId"],
                                "name": action.get("name", ""),
                                "path": candidate_path,
                                "change": "kept-current",
                                "reason": reason,
                            })
                        _record_revision(
                            agent_state,
                            step_index=step_index,
                            kind="keep-immutable-field",
                            summary=f"{action.get('name', rtype)}: 불변 속성 '{candidate_path}' 현재 값 유지",
                            reason=reason,
                            details={"fieldPath": candidate_path},
                        )
                        if pending_memories is not None:
                            pending_memories.append({
                                "_step": step_index,
                                "kind": "immutable_field",
                                "resourceType": rtype,
                                "fieldPath": candidate_path,
                                "errorCode": err_code,
                                "reason": reason,
                                "summary": f"{rtype} 업데이트 시 불변 속성 {candidate_path} 현재 값 유지 필요",
                            })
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
                    )
                )
                or "read-only" in low_msg
                or "readonly" in low_msg
                or "is not recognized" in low_msg
                or agent_suggestion.get("action") == "drop_field"
            )
            if is_readonly_or_unsupported and candidate_path and _safe_drop_path(candidate_path):
                if _delete_field_path(body, candidate_path.split(".")):
                    for rem_action in remaining_actions:
                        if str(rem_action.get("resourceType", "")).lower() == rtype and isinstance(rem_action.get("body"), dict):
                            _delete_field_path(rem_action["body"], candidate_path.split("."))
                    reason = (
                        str(agent_suggestion.get("reason") or "").strip()
                        or f"Azure 제어 평면에서 거부된 읽기 전용·미지원 속성({candidate_path})을 제외하도록 작업 계획을 보정하고 재시도합니다."
                    )
                    if omitted_or_kept is not None:
                        omitted_or_kept.append({
                            "resourceId": action["resourceId"],
                            "name": action.get("name", ""),
                            "path": candidate_path,
                            "change": "dropped",
                            "reason": reason,
                        })
                    _record_revision(
                        agent_state,
                        step_index=step_index,
                        kind="drop-readonly-field",
                        summary=f"{action.get('name', rtype)}: 미지원·읽기전용 속성 '{candidate_path}' 제외",
                        reason=reason,
                        details={"fieldPath": candidate_path},
                    )
                    if pending_memories is not None:
                        pending_memories.append({
                            "_step": step_index,
                            "kind": "drop_field",
                            "resourceType": rtype,
                            "fieldPath": candidate_path,
                            "errorCode": err_code,
                            "reason": reason,
                            "summary": f"{rtype} 복원/복제 투영 시 {candidate_path} 자동 제외",
                        })
                    return True

        # 3. Transient conflict / dependency stabilization
        is_transient = (
            exc.status in {409, 429, 503}
            and (
                any(
                    tok in low_code
                    for tok in ("anotheroperationinprogress", "resourceinuse", "retryableerror", "conflict")
                )
                or "another operation" in low_msg
                or "in progress" in low_msg
                or agent_suggestion.get("action") == "retry_transient"
            )
        )
        if is_transient and attempt < 2:
            reason = (
                str(agent_suggestion.get("reason") or "").strip()
                or "선행 리소스 상태 전이(Operation In Progress) 대기를 위해 안정화 지연을 추가하고 단계를 재시도합니다."
            )
            _record_revision(
                agent_state,
                step_index=step_index,
                kind="stabilize-retry",
                summary=f"{action.get('name', rtype)}: 선행 작업 전이 안정화 후 재시도",
                reason=reason,
                details={"httpStatus": exc.status, "errorCode": err_code},
            )
            time.sleep(0.15)
            return True

        return False

    def finalize_execution(
        self,
        *,
        agent_state: JsonObject,
        mode: str,
        run_id: str,
        succeeded: bool,
        pending_memories: list[JsonObject],
    ) -> list[JsonObject]:
        steps = agent_state.get("steps") or []
        verified_steps = {
            int(s["step"])
            for s in steps
            if isinstance(s, dict) and s.get("status") in {"applied", "succeeded"} and isinstance(s.get("step"), int)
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
            if item.get("_step") is None or int(item["_step"]) in verified_steps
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
        saved = self.memory_store.record_memories(candidates)
        agent_state["newMemories"] = saved
        agent_state.setdefault("timeline", []).append({
            "at": utc_now(),
            "phase": "completed" if succeeded else "failed",
            "title": (
                f"작업 완료 · 신규 진화 메모리 {len(saved)}건 저장"
                if succeeded and saved
                else ("모든 계획 단계 검증 및 수행 완료" if succeeded else "작업 중단 및 피드백 기록 완료")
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
