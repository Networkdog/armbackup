"""Model-agnostic AI Agent Harness, Bounded Verification Loop, and Dynamic ARM Schema Scanner.

Designed so that pre-restore/clone target analysis, user-option synthesis, plan generation,
and runtime error adaptation remain reliable even when:
1. The underlying LLM model changes (GPT-4.x, GPT-5.x, o-series reasoning models with ``<think>``
   blocks, DeepSeek, Llama, Phi, Claude, etc.); or
2. Azure ARM updates or retires API versions, introduces new resource properties, or marks fields
   read-only/immutable.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from typing import Any

from armbackup.contracts import BackupError, JsonObject, utc_now

HARNESS_VERSION = "2.0"
MAX_HARNESS_TURNS = 3

DATE_GA_API_RE = re.compile(r"^20\d{2}-\d{2}-\d{2}$")
DATE_ANY_API_RE = re.compile(r"^20\d{2}-\d{2}-\d{2}(?:-preview)?$")
THINK_BLOCK_RE = re.compile(r"<(?:think|thinking|reasoning)>.*?</(?:think|thinking|reasoning)>", re.DOTALL | re.IGNORECASE)
FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
ARM_ID_VALUE_RE = re.compile(
    r"^/subscriptions/[0-9a-fA-F-]{36}/resourceGroups/[^/?#\\]+/providers/[^/?#\\]+/.+$",
    re.IGNORECASE,
)

FORBIDDEN_OVERRIDE_ROOTS = frozenset({"id", "name", "type", "etag", "systemData"})

# Dynamic property heuristics for Azure API evolution: detects newly added environment-unique,
# endpoint, or secret-bearing fields not yet covered by static clone_hints.
_DYNAMIC_UNIQUE_KEY_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(r"(?:domainnamelabel|dnslabel|dnsprefix|customdomain|hostname|fqdn)", re.IGNORECASE),
        "dns-hostname",
        "고유 도메인·호스트명 충돌을 피하기 위해 복제 환경에 맞는 값 확인이 필요합니다.",
    ),
    (
        re.compile(r"(?:noderesourcegroup|managedresourcegroup)", re.IGNORECASE),
        "managed-rg",
        "관리형 보조 리소스 그룹 이름이 원본 리소스와 충돌하지 않도록 조정이 필요합니다.",
    ),
    (
        re.compile(r"(?:keyvaultsecret|secreturi|secreturl|keyurl|certificateurl)", re.IGNORECASE),
        "secret-uri",
        "외부 Key Vault 비밀·인증서 참조 URI에 대한 대상 환경 접근 권한 또는 새 URI 확인이 필요합니다.",
    ),
    (
        re.compile(r"(?:privateipaddress|staticip)", re.IGNORECASE),
        "private-ip",
        "동일 서브넷 내 정적 사설 IP 중복 여부를 확인하거나 새 사설 IP 지정이 필요합니다.",
    ),
)

_ALREADY_COVERED_HINT_PREFIXES = (
    "properties.dnssettings.domainnamelabel",
    "properties.frontendipconfigurations",
    "properties.ipconfigurations",
    "properties.backendaddresspools",
    "properties.sslcertificates",
    "properties.gatewayipconfigurations",
    "properties.noderesourcegroup",
    "properties.hostname",
    "properties.hostnamesslstates",
    "properties.defaultdomain",
    "properties.vaulturi",
    "properties.primaryendpoints",
    "properties.secondaryendpoints",
)


AGENT_SYSTEM_INSTRUCTIONS = """You are the Configuration Vault Restore & Clone Architect Agent.
Your mission is to analyze backed-up Azure ARM resources and live Azure state BEFORE the UI renders
the configuration workbench, determine every option the operator should review or input, formulate a
safe topological execution plan, and adapt plans when Azure APIs evolve.

## Core Invariants (Mandatory across all LLM models and Azure API versions)
1. Grounded Identity Only:
   - Never invent subscription IDs, resource groups, resource IDs, or API versions outside the supplied context.
   - Every step reference and option resourceId MUST match an existing resource in the input payload.
2. Azure Dependency & Topology Rules (6 Relation Classes):
   - shared-infra (VNet, Subnet, Container Apps Environment): read-only verify or rebind; never overwrite.
   - exclusive (1:1 Public IP, NIC, OS/Data Managed Disk): must be created/restored BEFORE its consumer; mandatory copy in clone mode.
   - shareable (WAF Policy, Firewall Policy, NSG, Route Table, NAT Gateway, App Service Plan, UAMI): branchable between 'clone' and 'share' within the same boundary; mandatory 'clone' across subscription/region boundaries.
   - root parent: applied after exclusive/shareable dependencies succeed.
   - contained children (LB backendAddressPools, Firewall ruleCollectionGroups, Private DNS virtualNetworkLinks, Storage blobServices/fileServices/queueServices/tableServices/managementPolicies, App Service config/web, VM/VMSS extensions, Front Door endpoints/origins/routes/rules/securityPolicies): applied immediately AFTER their parent.
   - excluded (NIC backreferences, VNet peerings): never written back.
3. Mutability & Azure API Evolution Rules:
   - Use only non-preview GA API versions (YYYY-MM-DD) unless allowPreview is explicitly true and no GA exists.
   - Strip M0 read-only/computed fields; respect M1 family-immutable blocks and M2 create-only immutable fields (keep-current on update, editable on clone/create); warn on M3 state side effects (such as Stopped Application Gateway starting on PUT).
   - Inspect dynamicSchemaFindings for newly added Azure API fields (new subnet/environment references, static IPs, DNS prefixes, managed resource groups, or secret URIs) and surface actionable operator options only when grounded in the resource body.
4. Dual-Mode User Option Design:
   - Every user-facing option supports two modes: immediate input during setup ('immediate') OR safe deferral to post-deployment Azure Portal configuration ('deferred-portal').
5. Execution Failure Replanning & Live Azure Inspection:
   - When an execution error occurs, inspect BOTH error details AND freshly probed liveSituation (target existence, provisioningState, operationalState, subresource errors, parent/dependency state, subnet CIDRs, already-completed steps).
   - Replan both the failing step and affected remaining steps so safe remediations (API upgrade, dropping read-only/unsupported fields, keeping immutable live fields, resolving IP/DNS conflicts, or waiting for dependency stabilization) repeat automatically, while operator-required collisions return explicit operatorGuidance.
6. Microsoft Learn MCP Grounding (On-Demand):
   - You may use Microsoft Learn MCP tools (`microsoft_docs_search`, `microsoft_docs_fetch`, `microsoft_code_sample_search`) whenever official, up-to-date Microsoft/Azure documentation is needed to verify unfamiliar ARM resource schemas, newly added API properties, mutability/SKU rules, or ARM deployment error codes.
   - Never include subscription/tenant GUIDs, customer resource names, IP addresses, or secrets in documentation queries — search only generic Azure resource types, property names, API versions, and error codes.
   - If native MCP tool-calling is unavailable on the current model and official Azure documentation is needed before answering, you may return `{"learnDocsQuery": "<concise Azure query>"}` once to receive `microsoftLearnDocs` in the next turn.
7. Strict JSON Output Contract:
   - Output ONLY a single valid JSON object matching the requested responseSchema. Do not wrap JSON in prose."""


def instruction_fingerprint(model_deployment: str, instructions: str = AGENT_SYSTEM_INSTRUCTIONS) -> str:
    payload = f"{HARNESS_VERSION}::{model_deployment.strip()}::{instructions.strip()}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def build_task_envelope(
    task: str,
    payload: JsonObject,
    *,
    turn: int = 1,
    validation_errors: list[str] | None = None,
) -> JsonObject:
    envelope: JsonObject = {
        "harnessVersion": HARNESS_VERSION,
        "task": task,
        "turn": turn,
        **payload,
    }
    if validation_errors:
        envelope["previousTurnValidationErrors"] = validation_errors
        envelope["repairInstruction"] = (
            "Your previous response failed deterministic validation. Fix every listed error "
            "and return ONLY the corrected JSON object matching responseSchema."
        )
    return envelope


def extract_response_text(doc: Any) -> str:
    """Model-agnostic text extractor supporting Foundry Responses, reasoning items, and Chat Completions."""
    if not isinstance(doc, dict):
        return ""
    if isinstance(doc.get("output_text"), str) and doc["output_text"].strip():
        return str(doc["output_text"]).strip()

    chunks: list[str] = []
    output_items = doc.get("output")
    if isinstance(output_items, list):
        for item in output_items:
            if not isinstance(item, dict):
                continue
            # Skip internal reasoning trace items when message items follow
            item_type = str(item.get("type", "")).lower()
            if item_type == "reasoning":
                continue
            if isinstance(item.get("text"), str) and item["text"].strip():
                chunks.append(item["text"])
            content_list = item.get("content")
            if isinstance(content_list, list):
                for content in content_list:
                    if not isinstance(content, dict):
                        continue
                    ctype = str(content.get("type", "")).lower()
                    if ctype in {"reasoning", "thinking"}:
                        continue
                    if isinstance(content.get("json"), dict):
                        chunks.append(json.dumps(content["json"], ensure_ascii=False))
                    elif isinstance(content.get("text"), str) and content["text"].strip():
                        chunks.append(content["text"])
    if chunks:
        return "\n".join(chunks).strip()

    # Fallback for OpenAI Chat Completions envelope shape if a proxy/model returns choices[]
    choices = doc.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            msg = first.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                return str(msg["content"]).strip()
    return ""


def _iter_balanced_json_objects(text: str) -> list[str]:
    """Scan balanced {...} JSON object candidates while respecting string literals and escapes."""
    results: list[str] = []
    depth = 0
    start_idx = -1
    in_str = False
    escape = False
    for idx, ch in enumerate(text):
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start_idx = idx
            depth += 1
        elif ch == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start_idx >= 0:
                results.append(text[start_idx : idx + 1])
                start_idx = -1
    return results


def parse_model_json_object(raw_text: str) -> JsonObject:
    """Extract the final valid JSON object from arbitrary LLM output (including <think> or markdown)."""
    cleaned = THINK_BLOCK_RE.sub("", raw_text or "").strip()
    if not cleaned:
        raise ValueError("Model returned empty text")

    # 1. Try fenced ```json ... ``` blocks from last to first
    fenced_matches = [m.group(1).strip() for m in FENCED_JSON_RE.finditer(cleaned)]
    for candidate in reversed(fenced_matches):
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            continue

    # 2. Try whole string if it is already pure JSON
    if cleaned.startswith("{") and cleaned.endswith("}"):
        try:
            parsed_direct = json.loads(cleaned)
            if isinstance(parsed_direct, dict):
                return parsed_direct
        except ValueError:
            pass

    # 3. Scan balanced {...} blocks from last to first (so prose/CoT braces never break parsing)
    for candidate in reversed(_iter_balanced_json_objects(cleaned)):
        try:
            parsed_obj = json.loads(candidate)
            if isinstance(parsed_obj, dict):
                return parsed_obj
        except ValueError:
            continue

    raise ValueError("Model response did not contain a valid JSON object")


def _to_camel_key(key: str) -> str:
    if "_" not in key and "-" not in key:
        return key
    parts = re.split(r"[_-]+", key.strip())
    if not parts:
        return key
    return parts[0].lower() + "".join(p[:1].upper() + p[1:] for p in parts[1:] if p)


def normalize_keys_recursive(value: Any) -> Any:
    if isinstance(value, dict):
        return {_to_camel_key(str(k)): normalize_keys_recursive(v) for k, v in value.items()}
    if isinstance(value, list):
        return [normalize_keys_recursive(item) for item in value]
    return value


def coerce_step_int(val: Any) -> int | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        stripped = val.strip()
        if stripped.isdigit():
            return int(stripped)
        m = re.search(r"\d+", stripped)
        if m:
            return int(m.group(0))
    return None


def safe_override_path(path: str) -> bool:
    clean = path.strip().lstrip("$.")
    if clean.startswith("resource."):
        clean = clean[9:]
    if not clean or len(clean) > 180:
        return False
    first = clean.split(".", 1)[0].split("[", 1)[0]
    if first in FORBIDDEN_OVERRIDE_ROOTS:
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9_.\[\]=*-]+", clean))


def path_exists_in_body(node: Any, path: str) -> bool:
    clean = path.strip().lstrip("$.")
    if clean.startswith("resource."):
        clean = clean[9:]
    current = node
    for part in clean.split("."):
        base = part.split("[", 1)[0]
        if not isinstance(current, dict) or base not in current:
            return False
        current = current[base]
        for sel in re.findall(r"\[([^\]]*)\]", part):
            if not isinstance(current, list):
                return False
            if sel.isdigit() and int(sel) < len(current):
                current = current[int(sel)]
            elif sel.startswith("name="):
                tname = sel[5:].lower()
                matched = next(
                    (
                        item
                        for item in current
                        if isinstance(item, dict) and str(item.get("name", "")).lower() == tname
                    ),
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


def scan_dynamic_arm_characteristics(
    *,
    resource_id: str,
    resource_type: str,
    body: JsonObject | None,
    capture_api_version: str,
    effective_api_version: str,
    known_edge_targets: set[str],
) -> JsonObject:
    """Inspect projected ARM body dynamically so newly added Azure API fields still surface safely."""
    unhandled_refs: list[JsonObject] = []
    collision_candidates: list[JsonObject] = []
    own_low = resource_id.lower()

    def _walk(value: Any, path: str) -> None:
        if len(unhandled_refs) + len(collision_candidates) >= 20:
            return
        low_path = re.sub(r"\[[^\]]*\]", "", path.lower())
        if isinstance(value, dict):
            for k, child in value.items():
                if path == "" and k in {"id", "name", "type", "etag", "systemData", "tags"}:
                    continue
                next_path = f"{path}.{k}" if path else str(k)
                _walk(child, next_path)
            return
        if isinstance(value, list):
            for idx, item in enumerate(value[:25]):
                if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]:
                    item_path = f"{path}[name={item['name']}]"
                else:
                    item_path = f"{path}[{idx}]"
                _walk(item, item_path)
            return
        if not isinstance(value, str) or not value.strip():
            return
        sval = value.strip()
        if ARM_ID_VALUE_RE.fullmatch(sval):
            ref_low = sval.lower()
            if ref_low == own_low or ref_low.startswith(own_low + "/"):
                return
            if any(ref_low == kt or ref_low.startswith(kt + "/") for kt in known_edge_targets):
                return
            unhandled_refs.append({
                "path": path,
                "referenceId": sval,
                "targetName": sval.rsplit("/", 1)[-1],
            })
            return
        if any(low_path.startswith(prefix) for prefix in _ALREADY_COVERED_HINT_PREFIXES):
            return
        segments = [seg.split("[", 1)[0] for seg in path.split(".") if seg]
        tail_key = ".".join(segments[-2:]) if len(segments) >= 2 else (segments[-1] if segments else "")
        for pattern, category, reason in _DYNAMIC_UNIQUE_KEY_PATTERNS:
            if pattern.search(tail_key):
                collision_candidates.append({
                    "path": path,
                    "category": category,
                    "currentValue": sval[:120],
                    "reason": reason,
                })
                break

    if isinstance(body, dict):
        _walk(body, "")

    return {
        "resourceId": resource_id,
        "resourceType": resource_type.lower(),
        "captureApiVersion": capture_api_version,
        "effectiveApiVersion": effective_api_version,
        "apiChanged": bool(
            capture_api_version
            and effective_api_version
            and capture_api_version != effective_api_version
        ),
        "unhandledExternalRefs": unhandled_refs[:8],
        "dynamicCollisionCandidates": collision_candidates[:8],
    }


def normalize_analysis_response(raw_doc: JsonObject) -> JsonObject:
    """Normalize aliases/casing/types across heterogeneous LLM families."""
    norm = normalize_keys_recursive(raw_doc)
    if not isinstance(norm, dict):
        return {}
    strategy = str(norm.get("strategy") or norm.get("summary") or norm.get("analysisSummary") or "").strip()
    raw_steps = norm.get("stepNotes") or norm.get("steps") or []
    step_notes: list[JsonObject] = []
    if isinstance(raw_steps, list):
        for item in raw_steps:
            if not isinstance(item, dict):
                continue
            step_no = coerce_step_int(item.get("step") if "step" in item else item.get("stepNumber"))
            if step_no is None:
                continue
            risk_raw = str(item.get("risk") or "low").strip().lower()
            risk = risk_raw if risk_raw in {"low", "medium", "high"} else "low"
            entry: JsonObject = {"step": step_no, "risk": risk}
            if isinstance(item.get("rationale"), str) and item["rationale"].strip():
                entry["rationale"] = item["rationale"].strip()
            if isinstance(item.get("verification"), str) and item["verification"].strip():
                entry["verification"] = item["verification"].strip()
            step_notes.append(entry)

    raw_opt_insights = norm.get("optionInsights") or norm.get("requiredOptionNotes") or []
    option_insights: list[JsonObject] = []
    if isinstance(raw_opt_insights, list):
        for item in raw_opt_insights:
            if not isinstance(item, dict):
                continue
            opt_key = str(item.get("optionKey") or item.get("id") or item.get("key") or "").strip()
            guidance = str(item.get("guidance") or item.get("reason") or "").strip()
            rec_mode = str(item.get("recommendedMode") or item.get("defaultMode") or "").strip().lower()
            if opt_key and guidance:
                option_insights.append({
                    "optionKey": opt_key,
                    "guidance": guidance[:240],
                    "recommendedMode": "deferred-portal" if "defer" in rec_mode or "portal" in rec_mode else "immediate",
                })

    raw_additional = norm.get("additionalOptions") or norm.get("dynamicOptions") or []
    additional_options: list[JsonObject] = []
    if isinstance(raw_additional, list):
        for item in raw_additional[:10]:
            if not isinstance(item, dict):
                continue
            rid = str(item.get("resourceId") or "").strip()
            fpath = str(item.get("path") or item.get("fieldPath") or "").strip()
            title = str(item.get("title") or item.get("label") or "").strip()
            reason = str(item.get("reason") or item.get("description") or "").strip()
            suggested = str(item.get("suggestedValue") or item.get("placeholder") or "").strip()
            deferred_hint = str(
                item.get("deferredHint")
                or "백업 시점 값(또는 기본값)으로 먼저 적용하고 완료 후 Azure 포털에서 확인·변경합니다."
            ).strip()
            rec_mode = str(item.get("defaultMode") or "immediate").strip().lower()
            if rid and fpath and title:
                additional_options.append({
                    "resourceId": rid,
                    "path": fpath,
                    "title": title[:80],
                    "reason": (reason or "AI 에이전트가 리소스 스키마 분석을 통해 도출한 맞춤 설정 항목입니다.")[:240],
                    "suggestedValue": suggested[:160],
                    "deferredHint": deferred_hint[:200],
                    "defaultMode": "deferred-portal" if ("defer" in rec_mode or "portal" in rec_mode) else "immediate",
                })

    return {
        "strategy": strategy,
        "stepNotes": step_notes,
        "optionInsights": option_insights,
        "additionalOptions": additional_options,
    }


def validate_analysis_response(
    normalized: JsonObject,
    *,
    expected_steps: set[int],
    bodies_by_resource_key: dict[str, JsonObject],
    canonical_resources_by_key: dict[str, str],
) -> tuple[JsonObject, list[str]]:
    """Deterministic critic: validates groundedness and strips/flags unsafe hallucinations."""
    errors: list[str] = []
    strategy = str(normalized.get("strategy") or "").strip()
    if not strategy:
        errors.append("Missing non-empty 'strategy' string in response JSON.")

    valid_step_notes: list[JsonObject] = []
    for note in normalized.get("stepNotes") or []:
        if not isinstance(note, dict):
            continue
        step_no = note.get("step")
        if not isinstance(step_no, int) or step_no not in expected_steps:
            errors.append(f"stepNotes references invalid step={step_no!r}; valid steps are {sorted(expected_steps)}.")
            continue
        valid_step_notes.append(note)

    valid_additional: list[JsonObject] = []
    seen_paths: set[tuple[str, str]] = set()
    for opt in normalized.get("additionalOptions") or []:
        if not isinstance(opt, dict):
            continue
        rkey = str(opt.get("resourceId") or "").strip().lower()
        fpath = str(opt.get("path") or "").strip().lstrip("$.")
        if fpath.startswith("resource."):
            fpath = fpath[9:]
        if rkey not in canonical_resources_by_key:
            errors.append(
                f"additionalOptions resourceId '{opt.get('resourceId')}' is not in the target bundle."
            )
            continue
        if not safe_override_path(fpath):
            errors.append(
                f"additionalOptions path '{fpath}' is forbidden or syntactically unsafe."
            )
            continue
        target_body = bodies_by_resource_key.get(rkey)
        if isinstance(target_body, dict) and not path_exists_in_body(target_body, fpath):
            errors.append(
                f"additionalOptions path '{fpath}' does not exist in projected body of '{canonical_resources_by_key[rkey]}'."
            )
            continue
        dedupe = (rkey, fpath.lower())
        if dedupe in seen_paths:
            continue
        seen_paths.add(dedupe)
        valid_additional.append({
            **opt,
            "resourceId": canonical_resources_by_key[rkey],
            "path": fpath,
        })

    cleaned: JsonObject = {
        "strategy": strategy,
        "stepNotes": valid_step_notes,
        "optionInsights": list(normalized.get("optionInsights") or []),
        "additionalOptions": valid_additional,
    }
    return cleaned, errors


def normalize_step_diagnosis_response(raw_doc: JsonObject) -> JsonObject:
    norm = normalize_keys_recursive(raw_doc)
    if not isinstance(norm, dict):
        return {}
    raw_action = str(norm.get("action") or norm.get("replanAction") or "").strip().lower().replace("-", "_")
    action_aliases = {
        "upgrade_api": "upgrade_api_version",
        "update_api_version": "upgrade_api_version",
        "remove_field": "drop_field",
        "omit_field": "drop_field",
        "drop_fields": "drop_field",
        "keep_current": "keep_live_field",
        "keep_field": "keep_live_field",
        "keep_live_fields": "keep_live_field",
        "patch_conflict": "patch_conflict_value",
        "resolve_conflict": "patch_conflict_value",
        "retry": "retry_transient",
        "stabilize_and_retry": "retry_transient",
        "wait_and_retry": "retry_transient",
        "switch_to_update": "reapply_present_target",
    }
    action = action_aliases.get(raw_action, raw_action)
    primary_path = str(norm.get("fieldPath") or norm.get("path") or "").strip()
    raw_paths = norm.get("fieldPaths") or norm.get("paths") or []
    field_paths: list[str] = []
    if primary_path:
        field_paths.append(primary_path)
    if isinstance(raw_paths, list):
        for item in raw_paths[:8]:
            if isinstance(item, str) and item.strip() and item.strip() not in field_paths:
                field_paths.append(item.strip())
    if not primary_path and field_paths:
        primary_path = field_paths[0]

    raw_wait = norm.get("waitSeconds")
    wait_seconds = 0.0
    if isinstance(raw_wait, (int, float)) and not isinstance(raw_wait, bool):
        wait_seconds = max(0.0, min(float(raw_wait), 5.0))

    rem_notes: list[JsonObject] = []
    raw_rem = norm.get("remainingStepNotes") or norm.get("remainingPlanUpdates") or []
    if isinstance(raw_rem, list):
        for item in raw_rem[:10]:
            if not isinstance(item, dict):
                continue
            st_no = coerce_step_int(item.get("step"))
            rat = str(item.get("rationale") or "").strip()
            if st_no is not None and rat:
                rem_notes.append({"step": st_no, "rationale": rat[:240]})

    return {
        "action": action,
        "fieldPath": primary_path,
        "fieldPaths": field_paths,
        "patchValue": norm.get("patchValue"),
        "apiVersion": str(norm.get("apiVersion") or "").strip(),
        "waitSeconds": wait_seconds,
        "reason": str(norm.get("reason") or norm.get("explanation") or norm.get("replanSummary") or "").strip(),
        "operatorGuidance": str(norm.get("operatorGuidance") or norm.get("recoveryGuidance") or "").strip()[:320],
        "suggestedClonePrefix": str(norm.get("suggestedClonePrefix") or "").strip()[:20],
        "remainingStepNotes": rem_notes,
    }


def validate_step_diagnosis_response(
    normalized: JsonObject,
    *,
    allow_preview: bool = False,
) -> tuple[JsonObject, list[str]]:
    errors: list[str] = []
    allowed_actions = {
        "upgrade_api_version",
        "drop_field",
        "keep_live_field",
        "patch_conflict_value",
        "reapply_present_target",
        "retry_transient",
        "abort",
    }
    action = str(normalized.get("action") or "")
    if action not in allowed_actions:
        errors.append(f"Invalid action '{action}'; must be one of {sorted(allowed_actions)}.")
    api_ver = str(normalized.get("apiVersion") or "")
    if action == "upgrade_api_version" and api_ver:
        re_pat = DATE_ANY_API_RE if allow_preview else DATE_GA_API_RE
        if not re_pat.fullmatch(api_ver):
            errors.append(
                f"apiVersion '{api_ver}' must be a non-preview YYYY-MM-DD GA version."
            )
    fpath = str(normalized.get("fieldPath") or "")
    if action in {"drop_field", "keep_live_field", "patch_conflict_value"} and fpath and not safe_override_path(fpath):
        errors.append(f"fieldPath '{fpath}' is not a safe mutable ARM property path.")
    valid_paths = [
        p for p in (normalized.get("fieldPaths") or [])
        if isinstance(p, str) and safe_override_path(p)
    ]
    cleaned = {**normalized, "fieldPaths": valid_paths}
    return cleaned, errors


def run_agent_harness_loop(
    *,
    task: str,
    payload: JsonObject,
    invoke_fn: Callable[[str, JsonObject, str], tuple[JsonObject, str]],
    normalize_fn: Callable[[JsonObject], JsonObject],
    validate_fn: Callable[[JsonObject], tuple[JsonObject, list[str]]],
    initial_previous_response_id: str = "",
    max_turns: int = MAX_HARNESS_TURNS,
    learn_lookup_fn: Callable[[str], list[JsonObject]] | None = None,
) -> JsonObject:
    """Bounded Observe -> Reason -> (Optional Learn MCP Grounding) -> Validate -> Self-Repair loop."""
    prev_resp_id = initial_previous_response_id
    validation_errors: list[str] = []
    turn_log: list[JsonObject] = []
    last_error = ""
    active_payload: JsonObject = dict(payload)
    learn_refs: list[JsonObject] = []
    learn_used = False

    turn = 0
    budget = max(1, max_turns)
    while turn < budget:
        turn += 1
        envelope = build_task_envelope(
            task,
            active_payload,
            turn=turn,
            validation_errors=validation_errors if validation_errors else None,
        )
        try:
            raw_doc, next_resp_id = invoke_fn(task, envelope, prev_resp_id)
            if next_resp_id:
                prev_resp_id = next_resp_id
        except Exception as exc:
            err_text = str(exc)[:240]
            last_error = err_text
            turn_log.append({
                "turn": turn,
                "at": utc_now(),
                "status": "transport_or_parse_error",
                "error": err_text,
            })
            validation_errors = [f"Turn {turn} failed to produce valid JSON: {err_text}"]
            # Clear prev_resp_id on error in case the model/endpoint rejected stateful chaining
            prev_resp_id = ""
            continue

        if isinstance(raw_doc, dict) and not learn_used and learn_lookup_fn is not None:
            probe_doc = normalize_keys_recursive(raw_doc)
            req_query = str(
                probe_doc.get("learnDocsQuery") or probe_doc.get("docSearchQuery") or ""
            ).strip()
            has_final_keys = bool(
                probe_doc.get("strategy")
                or probe_doc.get("summary")
                or probe_doc.get("action")
                or probe_doc.get("replanAction")
            )
            if req_query and not has_final_keys:
                learn_used = True
                budget += 1
                fetched_refs = learn_lookup_fn(req_query)
                learn_refs.extend(fetched_refs)
                active_payload["microsoftLearnDocs"] = fetched_refs
                validation_errors = []
                turn_log.append({
                    "turn": turn,
                    "at": utc_now(),
                    "status": "learn_mcp_lookup",
                    "query": req_query[:120],
                    "referenceCount": len(fetched_refs),
                })
                continue

        normalized = normalize_fn(raw_doc)
        cleaned, critiques = validate_fn(normalized)
        if not critiques:
            turn_log.append({
                "turn": turn,
                "at": utc_now(),
                "status": "validated",
                "errorCount": 0,
            })
            return {
                "ok": True,
                "turnsUsed": turn,
                "maxTurns": max_turns,
                "responseId": prev_resp_id,
                "data": cleaned,
                "turnLog": turn_log,
                "learnReferences": learn_refs,
                "fallbackReason": "",
            }

        validation_errors = critiques[:8]
        last_error = "; ".join(validation_errors)[:240]
        turn_log.append({
            "turn": turn,
            "at": utc_now(),
            "status": "critique_retry",
            "errorCount": len(critiques),
            "errors": validation_errors[:4],
        })

    if not last_error:
        last_error = "Agent loop exhausted without validated output"
    return {
        "ok": False,
        "turnsUsed": len(turn_log),
        "maxTurns": max_turns,
        "responseId": prev_resp_id,
        "data": {},
        "turnLog": turn_log,
        "learnReferences": learn_refs,
        "fallbackReason": last_error,
    }


__all__ = [
    "AGENT_SYSTEM_INSTRUCTIONS",
    "DATE_ANY_API_RE",
    "DATE_GA_API_RE",
    "HARNESS_VERSION",
    "MAX_HARNESS_TURNS",
    "BackupError",
    "build_task_envelope",
    "coerce_step_int",
    "extract_response_text",
    "instruction_fingerprint",
    "normalize_analysis_response",
    "normalize_keys_recursive",
    "normalize_step_diagnosis_response",
    "parse_model_json_object",
    "path_exists_in_body",
    "run_agent_harness_loop",
    "safe_override_path",
    "scan_dynamic_arm_characteristics",
    "validate_analysis_response",
    "validate_step_diagnosis_response",
]

