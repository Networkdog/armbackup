from __future__ import annotations

import re
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from azure.core.exceptions import AzureError

from armbackup.agent_harness import run_agent_harness_loop
from armbackup.azure_semantics import (
    POOL_MODES,
    RESERVED_SUBNET_NAMES,
    apply_override,
    destructive_changes,
    destructive_message,
    exclusive_reference,
    immutable_conflicts,
    immutable_message,
    inspect_runtime_state,
    keep_current,
    normalize_deferred_portal,
    normalize_placeholder_ips,
    normalize_reference_bindings,
    preserve_in_use_children,
    reconcile_clone_subnet_ips,
    reconcile_gateway_secrets_and_identity,
    refine_placeholder_pool_ips,
    suggest_placeholder_ip,
    validate_subnet_ips,
)
from armbackup.backup import Backup, new_run_id
from armbackup.catalog import summarize_envelope_for_catalog
from armbackup.clone_scenarios import (
    clone_scenario_catalog,
    readdress_vnet,
    scenario_fingerprint,
    validate_custom_scenario,
)
from armbackup.config import API_VERSION, UUID, keys
from armbackup.contracts import (
    ArmHttpError,
    BackupError,
    Events,
    JsonObject,
    digest,
    encode_json,
    is_in_progress_provisioning,
    object_value,
    utc_now,
)
from armbackup.feedback_store import ArmFlightRecorder, instrument_console_arm, summarize_arm_body
from armbackup.pack_format import build_pack
from armbackup.plan_store import compute_blueprint_key
from armbackup.recovery import (
    STARTED,
    STOPPED,
    ChangeLedger,
    OriginSource,
    already_applied,
    compare_written,
    decide,
    find_pending,
    load_pending,
    write_record,
)
from armbackup.resource_bundles import bundle_definition, clone_targets, dependency_owner, topology
from armbackup.resource_profiles import (
    AGW,
    LB,
    LB_POOL,
    PIP,
    PROFILE_APIS,
    SUPPORTED_TYPES,
    active_learned_api_versions,
    arm_identity,
    configuration_body,
    learned_evolution_scope,
    ownership_parent,
    references,
    restore_body,
)
from armbackup.support import (
    CATALOG,
    OFFICIAL_BUNDLE_TYPES,
    OFFICIAL_TYPES,
    related_kind,
    restore_profile_reason,
    verify_official_capture,
)

if TYPE_CHECKING:
    from armbackup.console import LiveConsole
    from armbackup.discovery import Resource


class BundleConsole:
    def __init__(self, console: LiveConsole) -> None:
        self.console = console
        self.config = console.config

    def _scenario_catalogs(self, source: JsonObject, resources: list[str]) -> list[JsonObject]:
        roots = {rid.lower() for rid in resources}
        result: list[JsonObject] = []
        seen: set[str] = set()
        for envelope in source["envelopes"]:
            rid = str(envelope["resourceId"])
            if rid.lower() not in roots:
                continue
            rtype = arm_identity(rid)[0]
            if rtype in seen:
                continue
            seen.add(rtype)
            spec = self.console.agent_orchestrator.procedure_store.get_procedure(rtype)
            result.append(clone_scenario_catalog(spec, envelope.get("raw") or {}))
        return result

    def _materialize_clone_scenario(
        self, payload: JsonObject, graph: JsonObject,
    ) -> tuple[JsonObject, JsonObject | None]:
        requested = payload.get("cloneScenario")
        if requested is None:
            return payload, None
        if payload.get("mode") != "clone":
            raise BackupError("복제 시나리오는 clone 모드에서만 사용할 수 있습니다.")
        if not isinstance(requested, dict) or set(requested) - {"id", "inputs", "prompt"}:
            raise BackupError("cloneScenario는 id, inputs, prompt만 포함할 수 있습니다.")
        sid = requested.get("id")
        if not isinstance(sid, str):
            raise BackupError("복제 시나리오 id는 문자열이어야 합니다.")
        nodes = {str(n["id"]).lower(): n for n in graph["nodes"]}
        selected = payload["resourceIds"]
        if not selected or any(rid.lower() not in nodes for rid in selected):
            raise BackupError("시나리오 대상 리소스가 백업에 없습니다.")
        root_nodes = [nodes[rid.lower()] for rid in selected]
        rtypes = {str(n["resourceType"]) for n in root_nodes}
        orchestrator = self.console.agent_orchestrator
        specs = [orchestrator.procedure_store.get_procedure(rt) for rt in sorted(rtypes)]
        common_ids = set.intersection(*[
            {s["id"] for s in spec.get("cloneScenarios", [])} for spec in specs
        ])
        scenario = next((s for s in specs[0].get("cloneScenarios", []) if s["id"] == sid), None)
        inputs = requested.get("inputs", {})
        if not isinstance(inputs, dict) or set(inputs) - {"addressPrefix"}:
            raise BackupError("복제 시나리오 입력 형식이 올바르지 않습니다.")
        context: JsonObject = {
            "id": sid, "inputs": deepcopy(inputs),
            "procedureRevisions": {spec["resourceType"]: spec["revision"] for spec in specs},
        }
        extra_overrides: list[JsonObject] = []
        result = deepcopy(payload)
        if sid == "custom":
            if inputs:
                raise BackupError("사용자 정의 시나리오는 prompt로 입력하세요.")
            prompt = requested.get("prompt")
            if not isinstance(prompt, str) or not 10 <= len(prompt.strip()) <= 4000:
                raise BackupError("사용자 정의 복제 프롬프트는 10~4000자로 입력하세요.")
            if orchestrator.reasoner is None or not orchestrator.config.enabled:
                raise BackupError("사용자 정의 복제 시나리오는 설정된 Foundry Agent가 필요합니다.")
            bodies = {str(n["id"]).lower(): n["body"] for n in root_nodes if isinstance(n.get("body"), dict)}
            reasoner = orchestrator.reasoner
            learn = orchestrator.learn_mcp if orchestrator.config.learn_mcp_enabled else None
            outcome = run_agent_harness_loop(
                task="plan_custom_clone_scenario",
                payload={
                    "userPrompt": prompt.strip(), "mode": "clone",
                    "constraints": [
                        "Return a concrete configuration-only clone plan; never modify original resources.",
                        "Only selected source resource IDs and reviewed mutable ARM fields may be overridden.",
                        "Do not claim data, secrets, code, peering or external infrastructure were cloned.",
                        "Unsupported mandatory work belongs in blockingReasons, not in a success-shaped fallback.",
                        "Post-creation manual work belongs in portalTodos; explain traffic and security impact.",
                        "Use blockingReasons if required input, credentials, topology or capability is missing.",
                    ],
                    "resources": [
                        {"resourceId": n["id"], "resourceType": n["resourceType"],
                         "configurationSummary": summarize_arm_body(n.get("body")),
                         "cloneHints": n.get("cloneHints") or {}}
                        for n in root_nodes
                    ],
                    "target": {
                        "subscriptionId": payload.get("targetSubscriptionId") or self.config.subscription,
                        "resourceGroup": payload.get("targetResourceGroup") or "",
                        "location": payload.get("targetLocation") or "",
                    },
                    "currentOptions": {
                        k: payload[k] for k in ("includeRelated", "backendPoolMode", "referenceBindings")
                        if k in payload
                    },
                    "responseSchema": {
                        "summary": "Korean explanation of how this plan satisfies userPrompt",
                        "includeRelated": True,
                        "backendPoolMode": "empty|keep|placeholder",
                        "overrides": [{"resourceId": "exact selected source ID", "path": "reviewed mutable path", "value": "JSON value"}],
                        "portalTodos": ["Post-creation manual work"],
                        "blockingReasons": ["Missing input or unsupported mandatory work; empty only if executable"],
                    },
                },
                invoke_fn=lambda task, env, prev: reasoner.invoke_json(task, env, previous_response_id=prev),
                normalize_fn=lambda doc: doc,
                validate_fn=lambda doc: validate_custom_scenario(doc, bodies),
                max_turns=orchestrator.config.max_loop_turns,
                learn_lookup_fn=(lambda q: learn.search_docs(q)) if learn is not None else None,
            )
            if not outcome["ok"]:
                raise BackupError(f"사용자 정의 시나리오 검증 실패: {outcome.get('fallbackReason') or '유효한 계획을 만들지 못했습니다.'}")
            proposal = outcome["data"]
            if proposal.get("blockingReasons"):
                raise BackupError("사용자 정의 복제 계획에 추가 조치가 필요합니다: " + " · ".join(proposal["blockingReasons"]))
            result["includeRelated"] = proposal["includeRelated"]
            result["backendPoolMode"] = proposal.get("backendPoolMode", "placeholder")
            extra_overrides = proposal.get("overrides", [])
            context.update({
                "title": "사용자 정의 복제", "prompt": prompt.strip(),
                "summary": proposal["summary"], "portalTodos": proposal.get("portalTodos", []),
                "llmInvoked": True, "responseId": outcome.get("responseId") or "",
                "turnLog": outcome["turnLog"], "loopTurns": outcome["turnsUsed"],
            })
        else:
            if sid not in common_ids or scenario is None:
                raise BackupError("선택한 리소스에 적용할 수 없는 복제 시나리오입니다.")
            if requested.get("prompt"):
                raise BackupError("프롬프트는 사용자 정의 시나리오에서만 사용할 수 있습니다.")
            effects = scenario["effects"]
            if any(
                item["effects"] != effects
                for spec in specs for item in spec.get("cloneScenarios", []) if item["id"] == sid
            ):
                raise BackupError("선택한 리소스들의 시나리오 실행 효과가 다릅니다. 유형별로 따로 복제하세요.")
            if inputs and not effects.get("readdressVnet"):
                raise BackupError("이 시나리오는 주소 변환 입력을 사용하지 않습니다.")
            context.update({
                "title": scenario["title"], "summary": scenario["description"],
                "portalTodos": scenario["portalTodos"], "llmInvoked": False,
            })
            for field in ("includeRelated", "backendPoolMode"):
                if field in effects:
                    result[field] = effects[field]
            for node in root_nodes:
                for change in effects.get("overrides", []):
                    extra_overrides.append({"resourceId": node["id"], **deepcopy(change)})
                if effects.get("readdressVnet"):
                    prefix = inputs.get("addressPrefix")
                    if len(root_nodes) != 1 or not isinstance(prefix, str):
                        raise BackupError("Spoke 주소 변환은 단일 VNet과 새 CIDR 입력이 필요합니다.")
                    if node["resourceType"] != "microsoft.network/virtualnetworks":
                        raise BackupError("주소 변환은 VNet에만 적용할 수 있습니다.")
                    extra_overrides.extend(
                        {"resourceId": node["id"], **change} for change in readdress_vnet(node["body"], prefix)
                    )
        if extra_overrides:
            manual = result.get("overrides") or []
            if not isinstance(manual, list) or any(not isinstance(m, dict) for m in manual):
                raise BackupError("overrides는 객체 목록이어야 합니다.")
            manual_keys = {(str(m.get("resourceId") or "").lower(), str(m.get("path") or "").lower()) for m in manual}
            # Explicit form values take precedence over scenario suggestions.
            result["overrides"] = [
                *[o for o in extra_overrides if (o["resourceId"].lower(), o["path"].lower()) not in manual_keys],
                *manual,
            ]
        return result, context

    def _official(self) -> bool:
        return self.config.inventory_scope != "lab"

    def _mark_profile(self, graph: JsonObject, envelopes: list[JsonObject]) -> None:
        """Resources outside the official restore scope remain readable without being executable."""
        if not self._official():
            return
        nodes = {node["id"].lower(): node for node in graph["nodes"]}
        for envelope in envelopes:
            node = nodes.get(str(envelope["resourceId"]).lower())
            if node is None:
                continue
            reason = restore_profile_reason(envelope["raw"])
            if reason:
                node.update({"restoreSupported": False, "blockedReason": reason, "body": None})

    def _inventory_graph(self) -> JsonObject:
        shared = getattr(getattr(self.console, "_collect_ctx", None), "snapshot_inputs", None)
        if shared is not None:
            inv_items, obs_by_id = shared
            items_with_obs: list[tuple[JsonObject, Resource, JsonObject]] = []
            for raw in inv_items:
                resource = self.config.read_resource(raw["id"])
                observed = obs_by_id.get(resource.id.lower())
                if observed is None:
                    observed = self.console.observe(
                        resource,
                        self.console._effective_api(resource.type),
                        require_ownership=self.config.inventory_scope == "lab",
                    )
                items_with_obs.append((raw, resource, observed))
        else:
            inv_items = self.console.inventory()

            def _observe_item(raw: JsonObject) -> tuple[JsonObject, Resource, JsonObject]:
                resource = self.config.read_resource(raw["id"])
                observed = self.console.observe(
                    resource,
                    self.console._effective_api(resource.type),
                    require_ownership=self.config.inventory_scope == "lab",
                )
                return raw, resource, observed

            if len(inv_items) > 1 and self.config.capture.workers > 1:
                with ThreadPoolExecutor(max_workers=min(len(inv_items), self.config.capture.workers)) as pool:
                    items_with_obs = list(pool.map(_observe_item, inv_items))
            else:
                items_with_obs = [_observe_item(raw) for raw in inv_items]

        envelopes = []
        for raw, resource, observed in items_with_obs:
            if observed["status"] != "present":
                if self._official():
                    continue
                raise BackupError(f"{raw['name']}: current inventory is unconfirmed")
            envelopes.append({"resourceId": resource.id, "resourceType": resource.type,
                              "captureApiVersion": observed["apiVersion"],
                              "raw": observed["raw"], "metadata": {"tags": raw.get("tags", {}),
                                                                  "ownershipParent": raw.get("ownershipParent", "")}})
        graph = topology(envelopes)
        self._mark_profile(graph, envelopes)
        return graph

    def inventory_graph(self) -> JsonObject:
        return self._public_graph(self._inventory_graph())

    def _public_graph(self, graph: JsonObject) -> JsonObject:
        for node in graph["nodes"]:
            node.pop("body", None)
            try:
                self.config.resource(node["id"])
                if self.config.inventory_scope == "lab" and (
                        node["tags"].get("armbackupLab") != self.config.lab_id
                        or node["tags"].get("armbackupWorkload") != "true"):
                    raise BackupError("Restore requires an explicitly marked LAB workload")
            except BackupError as exc:
                node.update({"restoreSupported": False, "blockedReason": str(exc)})
        return graph

    def graph(self, run_id: str) -> JsonObject:
        source = self.console.read_run(run_id)
        if not source["verified"]:
            raise BackupError("Bundle source is not a verified complete backup")
        graph = topology(source["envelopes"])
        self._mark_profile(graph, source["envelopes"])
        return {**self._public_graph(graph), "sourceRunId": run_id, "scope": self.config.scope}

    def _targeted_backup_state(
        self,
        requested_ids: list[str],
        *,
        include_related: bool,
        exclude_related: tuple[str, ...] | list[str] = (),
    ) -> tuple[JsonObject, list[str], dict[str, JsonObject], set[str], list[JsonObject]]:
        self.console.guard_scope()
        if not requested_ids or len(requested_ids) > 50:
            raise BackupError("Select 1..50 resource roots")
        target_roots: list[str] = []
        seen_target_keys: set[str] = set()
        for resource_id in requested_ids:
            res = self.config.read_resource(resource_id)
            parent_id = ownership_parent(res.id)
            root_id = self.config.read_resource(parent_id).id if parent_id else res.id
            if self._official() and self.config.read_resource(root_id).type not in OFFICIAL_TYPES:
                raise BackupError("1차 지원 범위 밖의 리소스는 새 백업을 실행할 수 없습니다. 기존 백업은 유지합니다.")
            rkey = root_id.lower()
            if rkey not in seen_target_keys:
                seen_target_keys.add(rkey)
                target_roots.append(root_id)

        requested_root_keys = {rid.lower() for rid in target_roots}
        excluded_keys = {rid.lower() for rid in exclude_related} - requested_root_keys
        own_sub_prefix = f"/subscriptions/{self.config.subscription.lower()}/"

        queue: deque[str] = deque(target_roots)
        raw_by_id: dict[str, JsonObject] = {}
        envelopes: list[JsonObject] = []
        valid_roots: list[str] = []
        failed_root_keys: set[str] = set()
        skipped_related_ids: set[str] = set()
        pre_capture_failures: list[JsonObject] = []

        while queue:
            cand_id = queue.popleft()
            ckey = cand_id.lower()
            if ckey in raw_by_id or ckey in skipped_related_ids or ckey in failed_root_keys:
                continue
            if len(raw_by_id) >= 50:
                raise BackupError("Expanded bundle exceeds 50 resources")
            is_requested_root = ckey in requested_root_keys
            try:
                res = self.config.read_resource(cand_id)
            except BackupError as exc:
                if is_requested_root:
                    raise
                skipped_related_ids.add(ckey)
                pre_capture_failures.append({"id": cand_id, "error": str(exc)})
                continue

            observed = self.console.observe(
                res,
                self.console._effective_api(res.type),
                require_ownership=self.config.inventory_scope == "lab",
            )
            if observed["status"] != "present":
                obs_reason = str(observed.get("code") or observed.get("status") or "unconfirmed")
                if is_requested_root:
                    failed_root_keys.add(ckey)
                    pre_capture_failures.append({
                        "id": res.id,
                        "error": f"Selected resource is not in the verified backup/inventory: {res.id} ({obs_reason})",
                    })
                else:
                    skipped_related_ids.add(ckey)
                    pre_capture_failures.append({
                        "id": res.id,
                        "error": f"Required related resource cannot be confirmed: {res.id} ({obs_reason})",
                    })
                continue

            raw_obj = observed["raw"]
            if self._official():
                raw_props = raw_obj.get("properties") if isinstance(raw_obj.get("properties"), dict) else {}
                if is_in_progress_provisioning(raw_props.get("provisioningState")):
                    prov = str(raw_props.get("provisioningState") or "Unknown")
                    res_name = str(raw_obj.get("name") or res.id.rsplit("/", 1)[-1])
                    err_msg = f"Official backup requires a stable non-mutating resource ({res_name}: provisioningState={prov})"
                    if is_requested_root:
                        failed_root_keys.add(ckey)
                    else:
                        skipped_related_ids.add(ckey)
                    pre_capture_failures.append({"id": res.id, "error": err_msg})
                    continue

            root_tags = raw_obj.get("tags") if isinstance(raw_obj.get("tags"), dict) else {}
            seed_item: JsonObject = {
                **raw_obj,
                "tags": root_tags,
                "ownershipParent": ownership_parent(res.id) or "",
            }
            expanded = self.console.expand_contained_children([seed_item], limit=50)
            if not any(str(item["id"]).lower() == ckey for item in expanded):
                if is_requested_root:
                    failed_root_keys.add(ckey)
                else:
                    skipped_related_ids.add(ckey)
                pre_capture_failures.append({
                    "id": res.id,
                    "error": f"Selected resource is not in the verified backup/inventory: {res.id} (missing)",
                })
                continue

            added_envelopes: list[JsonObject] = []
            for item_raw in expanded:
                ikey = str(item_raw["id"]).lower()
                if ikey in raw_by_id:
                    continue
                if len(raw_by_id) >= 50:
                    raise BackupError("Expanded bundle exceeds 50 resources")
                if ikey == ckey:
                    raw_by_id[ckey] = item_raw
                    env_obj: JsonObject = {
                        "resourceId": res.id,
                        "resourceType": res.type,
                        "captureApiVersion": observed["apiVersion"],
                        "raw": raw_obj,
                        "metadata": {
                            "tags": item_raw.get("tags", {}),
                            "ownershipParent": item_raw.get("ownershipParent", ""),
                        },
                    }
                    envelopes.append(env_obj)
                    added_envelopes.append(env_obj)
                    if is_requested_root:
                        valid_roots.append(res.id)
                else:
                    child_res = self.config.read_resource(item_raw["id"])
                    child_obs = self.console.observe(
                        child_res,
                        self.console._effective_api(child_res.type),
                        require_ownership=self.config.inventory_scope == "lab",
                    )
                    if child_obs["status"] != "present":
                        if not self._official():
                            raise BackupError(f"{item_raw.get('name', child_res.id)}: current inventory is unconfirmed")
                        continue
                    raw_by_id[ikey] = item_raw
                    child_env: JsonObject = {
                        "resourceId": child_res.id,
                        "resourceType": child_res.type,
                        "captureApiVersion": child_obs["apiVersion"],
                        "raw": child_obs["raw"],
                        "metadata": {
                            "tags": item_raw.get("tags", {}),
                            "ownershipParent": item_raw.get("ownershipParent", ""),
                        },
                    }
                    envelopes.append(child_env)
                    added_envelopes.append(child_env)

            profile = next((entry for entry in CATALOG["resources"] if entry["type"] == res.type.lower()), None)
            for env_item in added_envelopes:
                for ref in references(env_item["raw"]):
                    ref_id = str(ref["id"])
                    rkey = ref_id.lower()
                    if not rkey.startswith(own_sub_prefix) or rkey == ckey or rkey.startswith(ckey + "/"):
                        continue
                    ref_kind = related_kind(ref_id)
                    eligible = (
                        ref_kind in profile["relatedTypes"]
                        if profile is not None
                        else (ref_kind in SUPPORTED_TYPES and ownership_parent(ref_id) is None)
                    )
                    if not eligible:
                        continue
                    if not include_related or rkey in excluded_keys:
                        skipped_related_ids.add(rkey)
                    elif rkey not in raw_by_id and rkey not in skipped_related_ids and rkey not in failed_root_keys:
                        queue.append(ref_id)

        if not valid_roots:
            raise BackupError(
                str(pre_capture_failures[0]["error"])
                if pre_capture_failures
                else "Selected resource is not in the verified backup/inventory"
            )

        graph = topology(envelopes)
        self._mark_profile(graph, envelopes)
        return graph, valid_roots, raw_by_id, skipped_related_ids, pre_capture_failures

    def backup(self, job: JsonObject, payload: JsonObject) -> JsonObject:
        keys(payload, {"resourceIds", "includeRelated", "excludedRelated", "label", "origin"}, "bundle backup")
        resources = payload.get("resourceIds")
        if not isinstance(resources, list) or not resources or not all(isinstance(value, str) for value in resources):
            raise BackupError("Bundle resource IDs are required")
        label = payload.get("label", "")
        if not isinstance(label, str) or len(label) > 120:
            raise BackupError("Backup label must be at most 120 characters")
        origin = payload.get("origin", "")
        if not isinstance(origin, str) or origin not in {"", "status", "restore"}:
            raise BackupError("Invalid bundle backup origin")
        if origin:
            job["origin"] = origin
        for resource_id in resources:
            self.config.read_resource(resource_id)
        related = payload.get("includeRelated", True)
        if not isinstance(related, bool):
            raise BackupError("includeRelated must be boolean")
        excluded = self._excluded_related(payload)
        graph, valid_roots, inventory, skipped_related_ids, pre_capture_failures = self._targeted_backup_state(
            resources, include_related=related, exclude_related=excluded,
        )
        definition = bundle_definition(
            graph, valid_roots, include_related=related, exclude_related=excluded, require_restorable=False,
        )
        selected = [self.config.read_resource(identifier) for identifier in definition["resourceIds"]]
        job["backupResourceIds"] = [resource.id for resource in selected]
        run_id = new_run_id()
        events = self.console.events(run_id, job["id"])
        job.update({"phase": "capturing", "runId": run_id})
        capture = self.config.capture
        merged_apis = {
            **PROFILE_APIS,
            **capture.api_versions,
            **active_learned_api_versions(),
            **self.console._runtime_api_overrides,
        }
        capture = replace(
            capture,
            resource_groups=tuple(sorted({resource.group.lower() for resource in selected})),
            api_versions=merged_apis,
        )
        selection = {"scope": self.config.read_scope, "scopeIds": definition["resourceIds"],
                     "types": sorted({resource.type for resource in selected}), "tags": []}
        with learned_evolution_scope(api_versions=self.console._runtime_api_overrides):
            result = Backup(
                capture, self.console.arm, self.console.archive, events,
                catalog=self.console.catalog,
                inventory_scope=self.config.inventory_scope,
                lab_id=self.config.lab_id,
            ).run(
                run_id, inventory=selected, inventory_source="verified allowed-scope bundle inventory",
                selection=selection, bundle=definition,
                resource_metadata={
                    resource.id.lower(): {
                        "tags": inventory[resource.id.lower()].get("tags", {}),
                        "ownershipParent": inventory[resource.id.lower()].get("ownershipParent", ""),
                    }
                    for resource in selected
                },
                verify_capture=(
                    (lambda env, cids: verify_official_capture(env, cids, skipped_related_ids=skipped_related_ids))
                    if self._official() else None
                ),
                label=label,
                allow_partial=True,
                required_any_ids={r.lower() for r in valid_roots},
                extra_failures=pre_capture_failures,
            )
        cap_failures = list(result.get("captureFailures") or [])
        disc_failures = list(result.get("discoveryFailures") or [])
        if cap_failures:
            job["captureFailures"] = cap_failures[:25]
        if disc_failures:
            job["discoveryFailures"] = disc_failures[:20]
        job["captureSummary"] = {
            "discoveredCount": int(result.get("discoveredCount", len(selected))),
            "capturedCount": int(result.get("capturedCount", 0)),
            "failedCount": len(cap_failures),
        }
        if result["status"] != "Captured":
            sample = ""
            if cap_failures:
                first_f = cap_failures[0]
                fname = str(first_f.get("id", "")).rsplit("/", 1)[-1] or "resource"
                sample = f" ({len(cap_failures)} failed; first: {fname} — {first_f.get('error', '')})"
            raise BackupError(f"Bundle backup is incomplete; no complete restore source exists{sample}")
        return {
            "status": "Captured",
            "partial": bool(cap_failures),
            "runId": run_id,
            "capturedCount": result["capturedCount"],
            "failedCount": len(cap_failures),
            "captureFailures": cap_failures[:25],
            "label": label,
            "bundle": definition,
        }

    def _subscriptions(self) -> dict[str, JsonObject]:
        found: dict[str, JsonObject] = {}
        for raw in self.console.arm.pages("/subscriptions", "2022-12-01"):
            identifier = raw.get("subscriptionId")
            if isinstance(identifier, str) and UUID.fullmatch(identifier) and raw.get("state") == "Enabled":
                found[identifier.lower()] = {"subscriptionId": identifier,
                                             "name": str(raw.get("displayName") or identifier)}
        current = self.config.subscription
        found.setdefault(current.lower(), {"subscriptionId": current, "name": self.config.subscription_name})
        return found

    def targets(self, subscription_id: str = "", *, include_networks: bool = False) -> JsonObject:
        """Subscriptions, resource groups, and optionally VNets/Subnets that a clone may target."""
        current = self.config.subscription
        result: JsonObject = {"enabled": False, "currentSubscription": current,
                              "subscriptions": [], "resourceGroups": []}
        if not self.config.restore_enabled or self.config.inventory_scope != "subscription":
            return result
        subscriptions = self._subscriptions()
        result.update({"enabled": True, "subscriptions": sorted(
            subscriptions.values(), key=lambda item: (item["subscriptionId"].lower() != current.lower(),
                                                      item["name"].lower()))})
        if subscription_id:
            chosen = subscriptions.get(subscription_id.lower())
            if chosen is None:
                raise BackupError("Target subscription is unavailable or not enabled for this identity")
            groups = [{"name": raw["name"], "location": raw.get("location", "")}
                      for raw in self.console.arm.pages(f"/subscriptions/{chosen['subscriptionId']}/resourcegroups",
                                                        "2021-04-01")
                      if isinstance(raw.get("name"), str)
                      and raw.get("properties", {}).get("provisioningState") in {None, "Succeeded"}]
            result["resourceGroups"] = sorted(groups, key=lambda item: item["name"].lower())
            result["subscriptionId"] = chosen["subscriptionId"]
            if include_networks:
                vnets: list[JsonObject] = []
                for raw in self.console.arm.pages(
                    f"/subscriptions/{chosen['subscriptionId']}/providers/Microsoft.Network/virtualNetworks",
                    "2024-05-01",
                ):
                    vid, vname = raw.get("id"), raw.get("name")
                    props = raw.get("properties", {}) if isinstance(raw.get("properties"), dict) else {}
                    if (not isinstance(vid, str) or not isinstance(vname, str)
                            or props.get("provisioningState") not in {None, "Succeeded"}):
                        continue
                    vparts = vid.split("/")
                    vrg = vparts[4] if len(vparts) > 4 else ""
                    subnets: list[JsonObject] = []
                    for sub in props.get("subnets") or []:
                        if not isinstance(sub, dict) or not isinstance(sub.get("name"), str):
                            continue
                        sprops = sub.get("properties", {}) if isinstance(sub.get("properties"), dict) else {}
                        if sprops.get("provisioningState") not in {None, "Succeeded"}:
                            continue
                        sid_val = sub.get("id") if isinstance(sub.get("id"), str) else f"{vid}/subnets/{sub['name']}"
                        prefixes = ([sprops["addressPrefix"]] if isinstance(sprops.get("addressPrefix"), str)
                                    else [str(p) for p in (sprops.get("addressPrefixes") or []) if isinstance(p, str)])
                        subnets.append({"id": sid_val, "name": sub["name"], "addressPrefixes": prefixes})
                    vnets.append({
                        "id": vid, "name": vname, "resourceGroup": vrg,
                        "location": str(raw.get("location") or ""),
                        "subnets": sorted(subnets, key=lambda s: str(s["name"]).lower()),
                    })
                result["virtualNetworks"] = sorted(vnets, key=lambda v: (str(v["resourceGroup"]).lower(),
                                                                         str(v["name"]).lower()))
        return result

    def _target(self, subscription_id: object, group: object) -> JsonObject:
        if (self.config.inventory_scope != "subscription"
                or not isinstance(subscription_id, str) or not UUID.fullmatch(subscription_id)
                or not isinstance(group, str) or not re.fullmatch(r"[-\w._()]{1,90}", group)):
            raise BackupError("Clone target must be a subscription ID and resource group name of a subscription-scope console")
        chosen = self._subscriptions().get(subscription_id.lower())
        if chosen is None:
            raise BackupError("Target subscription is unavailable or not enabled for this identity")
        sid = chosen["subscriptionId"]
        try:
            raw = self.console.arm.request("GET", f"/subscriptions/{sid}/resourcegroups/{group}", "2021-04-01")
        except ArmHttpError as exc:
            if exc.status == 404:
                raise BackupError("Target resource group does not exist") from exc
            raise
        name = raw.get("name")
        if not isinstance(name, str) or name.lower() != group.lower():
            raise BackupError("Target resource group response does not match the request")
        if raw.get("properties", {}).get("provisioningState") not in {None, "Succeeded"}:
            raise BackupError("Target resource group is not in a stable state")
        return {"id": f"/subscriptions/{sid}/resourceGroups/{name}", "subscriptionId": sid,
                "subscriptionName": chosen["name"], "resourceGroup": name}

    @staticmethod
    def _excluded_related(payload: JsonObject) -> list[str]:
        value = payload.get("excludedRelated", [])
        if not isinstance(value, list) or len(value) > 50 or not all(isinstance(item, str) for item in value):
            raise BackupError("excludedRelated must be a list of resource IDs")
        return value

    @staticmethod
    def _changes(payload: JsonObject, allowed: list[str], mode: str) -> tuple[dict[str, str], dict[str, list[JsonObject]]]:
        """Split edits into per-resource renames (clone-only) and per-resource field overrides."""
        items = payload.get("overrides", [])
        if not isinstance(items, list) or len(items) > 100:
            raise BackupError("overrides must be a list of at most 100 entries")
        known = {identifier.lower(): identifier for identifier in allowed}
        names: dict[str, str] = {}
        changes: dict[str, list[JsonObject]] = {}
        for item in items:
            if not isinstance(item, dict) or set(item) - {"resourceId", "path", "value"} or "path" not in item:
                raise BackupError("Each override needs resourceId, path and value")
            owner = str(item.get("resourceId", "")).lower()
            if owner not in known:
                label = "clone" if mode == "clone" else "restore"
                raise BackupError(f"An override names a resource that is not part of this {label}")
            if item["path"] == "name":
                if mode != "clone":
                    raise BackupError("Resource rename (name) is only allowed for clone mode")
                if not isinstance(item.get("value"), str) or owner in names:
                    raise BackupError("A resource can be renamed once, to a non-empty name")
                names[owner] = item["value"]
            else:
                changes.setdefault(owner, []).append({"path": item["path"], "value": item.get("value")})
        return names, changes

    @staticmethod
    def _confirmation_for(plan: JsonObject, default: str) -> str:
        target = plan.get("target")
        return target["resourceGroup"] if isinstance(target, dict) else default

    def _external(self, edge: JsonObject, *, allowed_subscription: str | None = None) -> JsonObject:
        identifier = edge.get("referenceId") or edge.get("to")
        if not isinstance(identifier, str):
            raise BackupError("Shared reference ID is missing")
        kind, _, _ = arm_identity(identifier)
        if allowed_subscription and self.config.inventory_scope == "subscription":
            prefix = f"/subscriptions/{allowed_subscription}/resourceGroups/"
        else:
            prefix = self.config.scope + ("/resourceGroups/" if self.config.inventory_scope == "subscription" else "/providers/")
        if not identifier.lower().startswith(prefix.lower()):
            raise BackupError("Shared reference is outside the configured subscription or resource group")
        base = kind.rsplit("/", 1)[0] if kind == "microsoft.network/virtualnetworks/subnets" else kind
        if base not in PROFILE_APIS:
            return {
                "id": identifier, "apiVersion": "", "readOnly": True,
                "resourceType": kind, "observedAt": utc_now(),
                "location": "", "fingerprint": None,
                "ownershipRequired": False, "unverifiedContract": True,
            }
        api = self.config.api_version(base)
        raw = self.console.arm.request("GET", identifier, api)
        props = raw.get("properties", {}) if isinstance(raw.get("properties"), dict) else {}
        state = props.get("provisioningState")
        if state not in {None, "Succeeded"}:
            raise BackupError("Shared dependency is not ready")
        location = raw.get("location") if isinstance(raw.get("location"), str) else ""
        prefixes: list[str] = []
        if kind == "microsoft.network/virtualnetworks/subnets":
            prefixes = ([props["addressPrefix"]] if isinstance(props.get("addressPrefix"), str)
                        else [str(p) for p in (props.get("addressPrefixes") or []) if isinstance(p, str)])
            if not location and "/subnets/" in identifier:
                vnet_id = identifier.rsplit("/subnets/", 1)[0]
                try:
                    vnet_raw = self.console.arm.request("GET", vnet_id, api)
                    if isinstance(vnet_raw.get("location"), str):
                        location = vnet_raw["location"]
                except ArmHttpError as exc:
                    if exc.status != 404:
                        raise
        elif kind == "microsoft.network/virtualnetworks":
            subnet_cidrs: list[str] = []
            reserved_cidrs: list[str] = []
            for sub in props.get("subnets") or []:
                if not isinstance(sub, dict):
                    continue
                sname = str(sub.get("name", "")).lower()
                raw_sprops = sub.get("properties")
                sprops: JsonObject = raw_sprops if isinstance(raw_sprops, dict) else {}
                sprefixes = ([sprops["addressPrefix"]] if isinstance(sprops.get("addressPrefix"), str)
                             else [str(p) for p in (sprops.get("addressPrefixes") or []) if isinstance(p, str)])
                if sname in RESERVED_SUBNET_NAMES:
                    reserved_cidrs.extend(sprefixes)
                else:
                    subnet_cidrs.extend(sprefixes)
            raw_space = props.get("addressSpace")
            addr_space: JsonObject = raw_space if isinstance(raw_space, dict) else {}
            space_cidrs = [str(p) for p in (addr_space.get("addressPrefixes") or []) if isinstance(p, str)]
            prefixes = subnet_cidrs or space_cidrs or reserved_cidrs
        ownership_required = edge.get("kind") == "contained" or edge.get("ownershipRequired") is True
        if ownership_required and self.config.inventory_scope == "lab":
            owner = ownership_parent(identifier)
            owner_raw = (self.console.arm.request("GET", owner, self.config.api_version(arm_identity(owner)[0]))
                         if owner else raw)
            if (owner_raw.get("tags", {}).get("armbackupLab") != self.config.lab_id
                    or owner_raw.get("tags", {}).get("armbackupWorkload") != "true"):
                raise BackupError("Contained child parent is not an approved owned workload")
        entry: JsonObject = {
            "id": identifier, "apiVersion": api, "readOnly": True,
            "resourceType": kind, "observedAt": utc_now(),
            "location": location,
            "fingerprint": digest(encode_json(raw)), "ownershipRequired": ownership_required,
        }
        if prefixes:
            entry["addressPrefixes"] = prefixes
        return entry

    @staticmethod
    def _same_region(actions: list[JsonObject], external: list[JsonObject]) -> None:
        """Network resources can only reference each other inside one region; catch it before the write."""
        def place(value: object) -> str:
            return str(value or "").replace(" ", "").lower()

        located = {action["resourceId"].lower(): place(action["body"].get("location")) for action in actions}
        located.update({item["id"].lower(): place(item.get("location")) for item in external})
        for action in actions:
            here = place(action["body"].get("location"))
            for reference in references(action["body"]):
                owner = dependency_owner(reference["id"], set(located))
                there = located.get(owner or "", "")
                if here and there and "global" not in {here, there} and here != there:
                    raise BackupError(
                        f"{action['name']}: 복제본의 위치({here})와 참조하는 자원({reference['id'].rsplit('/', 1)[-1]}, {there})가 "
                        "달라 연결할 수 없습니다. 참조 자원도 같은 위치로 함께 복제하세요.")

    def _load_failure_context(self, raw_ctx: object) -> tuple[JsonObject | None, set[str]]:
        """Validate optional failureContext and recover owned target IDs from a failed job in this scope."""
        if raw_ctx is None:
            return None, set()
        if not isinstance(raw_ctx, dict):
            raise BackupError("failureContext must be an object when provided")
        owned_targets: set[str] = set()
        normalized: JsonObject = {}
        failed_job_id = str(raw_ctx.get("failedJobId") or "").strip()
        if failed_job_id:
            if not UUID.fullmatch(failed_job_id):
                raise BackupError("Invalid failedJobId in failureContext")
            normalized["failedJobId"] = failed_job_id
            job_doc: JsonObject | None = None
            with self.console.jobs_lock:
                in_mem = self.console.jobs.get(failed_job_id)
                if isinstance(in_mem, dict):
                    job_doc = deepcopy(in_mem)
            if job_doc is None:
                try:
                    job_doc = json_document(self.console.archive.get(f"console/jobs/{failedJobId_clean}/finished.json")) if (failedJobId_clean := failed_job_id) else None
                except Exception:
                    job_doc = None
            if isinstance(job_doc, dict) and job_doc.get("scope") == self.config.scope:
                for rid in job_doc.get("appliedResources") or []:
                    if isinstance(rid, str) and rid:
                        owned_targets.add(rid.lower())
                proposal = job_doc.get("replanProposal")
                if isinstance(proposal, dict):
                    for rid in proposal.get("alreadyAppliedResourceIds") or []:
                        if isinstance(rid, str) and rid:
                            owned_targets.add(rid.lower())
                    if proposal.get("failedTargetCreatedInAzure"):
                        f_rid = str((proposal.get("failedStep") or {}).get("resourceId") or "")
                        if f_rid:
                            owned_targets.add(f_rid.lower())
                    for k in ("errorCode", "httpStatus", "errorMessage", "liveSummary", "operatorGuidance", "suggestedClonePrefix", "failedStep"):
                        if k in proposal and proposal[k]:
                            normalized.setdefault(k, proposal[k])
                if job_doc.get("error"):
                    normalized.setdefault("errorMessage", str(job_doc["error"])[:300])
                if job_doc.get("errorCode"):
                    normalized.setdefault("errorCode", str(job_doc["errorCode"]))
            record = find_pending(self.console.archive, failed_job_id, self.config.scope)
            if record is not None:
                owned_targets |= {
                    str(item["resourceId"]).lower() for item in ChangeLedger(record["resources"]).touched()
                    if not item["originPresent"]
                }
        for k in ("errorCode", "errorMessage", "liveSummary", "operatorGuidance", "suggestedClonePrefix"):
            val = raw_ctx.get(k)
            if isinstance(val, str) and val.strip():
                normalized[k] = val.strip()[:300]
        return (normalized if normalized else None), owned_targets

    def _probe_live_situation(
        self,
        *,
        action: JsonObject,
        target_scope: str | None,
        applied_ids: list[str],
        shared_dependencies: list[JsonObject],
    ) -> JsonObject:
        """Actively inspect live Azure target and referenced dependencies when an execution error occurs."""
        res_id = str(action["resourceId"])
        api_ver = str(action["apiVersion"])
        resource = self.config.resource(res_id, target_scope)
        target_status = "unknown"
        prov_state = ""
        op_state = ""
        err_summary = ""
        sub_errors: list[JsonObject] = []
        target_live_body: JsonObject | None = None

        try:
            obs = self.console.observe(resource, api_ver, target_scope=target_scope)
            target_status = str(obs.get("status") or "unknown")
            if target_status == "present" and isinstance(obs.get("raw"), dict):
                raw_doc = obs["raw"]
                target_live_body = restore_body(raw_doc, resource.type)
                props = raw_doc.get("properties") if isinstance(raw_doc.get("properties"), dict) else {}
                prov_state = str(props.get("provisioningState") or "Succeeded")
                op_state = str(props.get("operationalState") or "")
                err_obj = props.get("error")
                if isinstance(err_obj, dict):
                    err_summary = f"{err_obj.get('code', '')}: {err_obj.get('message', '')}".strip(": ")[:240]
                for pk, pv in props.items():
                    if isinstance(pv, list):
                        for child_item in pv[:20]:
                            if isinstance(child_item, dict) and isinstance(child_item.get("properties"), dict):
                                c_prov = str(child_item["properties"].get("provisioningState") or "")
                                if c_prov in {"Failed", "Canceled"}:
                                    cname = str(child_item.get("name") or "")
                                    sub_errors.append({
                                        "target": f"properties.{pk}[name={cname}]" if cname else f"properties.{pk}",
                                        "provisioningState": c_prov,
                                    })
        except Exception as probe_exc:
            target_status = "probe-error"
            err_summary = str(probe_exc)[:160]

        subnet_cidrs: list[str] = []
        occupied_ips: set[str] = set()
        for ext in shared_dependencies:
            if isinstance(ext, dict) and isinstance(ext.get("addressPrefixes"), list):
                subnet_cidrs.extend(str(p) for p in ext["addressPrefixes"] if isinstance(p, str))

        dep_states: list[JsonObject] = []
        dep_in_progress = False
        seen_refs: set[str] = set()
        body = action.get("body") if isinstance(action.get("body"), dict) else {}
        for ref_entry in references(body):
            ref_id = str(ref_entry.get("id") or "")
            ref_low = ref_id.lower()
            if not ref_id or ref_low == res_id.lower() or ref_low.startswith(res_id.lower() + "/") or ref_low in seen_refs:
                continue
            seen_refs.add(ref_low)
            if len(dep_states) >= 6:
                break
            ref_type, _, _ = arm_identity(ref_id)
            base_type = ref_type.rsplit("/", 1)[0] if ref_type == "microsoft.network/virtualnetworks/subnets" else ref_type
            if base_type not in PROFILE_APIS:
                continue
            try:
                ref_raw = self.console.arm.request("GET", ref_id, self.console._effective_api(base_type))
                raw_rprops = ref_raw.get("properties")
                rprops: JsonObject = raw_rprops if isinstance(raw_rprops, dict) else {}
                rprov = str(rprops.get("provisioningState") or "Succeeded")
                if is_in_progress_provisioning(rprov):
                    dep_in_progress = True
                if ref_type == "microsoft.network/virtualnetworks/subnets":
                    if isinstance(rprops.get("addressPrefix"), str):
                        subnet_cidrs.append(rprops["addressPrefix"])
                    elif isinstance(rprops.get("addressPrefixes"), list):
                        subnet_cidrs.extend(str(p) for p in rprops["addressPrefixes"] if isinstance(p, str))
                    for ip_cfg in rprops.get("ipConfigurations") or []:
                        if isinstance(ip_cfg, dict) and isinstance(ip_cfg.get("properties"), dict):
                            occ_ip = ip_cfg["properties"].get("privateIPAddress")
                            if isinstance(occ_ip, str) and occ_ip:
                                occupied_ips.add(occ_ip)
                dep_states.append({
                    "name": ref_id.rsplit("/", 1)[-1],
                    "resourceType": ref_type,
                    "status": "present",
                    "provisioningState": rprov,
                })
            except ArmHttpError as r_exc:
                dep_states.append({
                    "name": ref_id.rsplit("/", 1)[-1],
                    "resourceType": ref_type,
                    "status": "missing" if r_exc.status == 404 else f"http-{r_exc.status}",
                })
            except Exception:
                continue

        target_desc = (
            f"대상 존재(provisioningState={prov_state}{f', operationalState={op_state}' if op_state else ''})"
            if target_status == "present"
            else ("대상 미생성(부재 확인)" if target_status == "missing" else f"대상 조회 상태={target_status}")
        )
        summary_parts = [
            target_desc,
            f"선행 완료 {len(applied_ids)}개",
        ]
        if dep_states:
            dep_brief = ", ".join(f"{d['name']}({d.get('provisioningState') or d['status']})" for d in dep_states[:3])
            summary_parts.append(f"참조 상태: {dep_brief}")
        if err_summary:
            summary_parts.append(f"세부 상태: {err_summary}")

        return {
            "probedAt": utc_now(),
            "targetResourceId": res_id,
            "targetStatus": target_status,
            "provisioningState": prov_state,
            "operationalState": op_state,
            "errorSummary": err_summary,
            "subresourceErrors": sub_errors,
            "dependencyStates": dep_states,
            "dependencyInProgress": dep_in_progress,
            "subnetCidrs": list(dict.fromkeys(subnet_cidrs)),
            "occupiedIps": sorted(occupied_ips),
            "appliedCount": len(applied_ids),
            "summary": " · ".join(summary_parts),
            **({"targetLiveBody": target_live_body} if target_live_body is not None else {}),
        }

    def analyze(self, payload: JsonObject) -> JsonObject:
        """Pre-UI AI Agent resource analysis, option synthesis, and initial plan generation."""
        keys(payload, {"runId", "resourceIds", "intent", "clonePrefix", "failureContext", "forceReplan", "cloneScenario"}, "bundle analyze")
        self.console.guard_scope()
        run_id = payload.get("runId")
        resources = payload.get("resourceIds")
        intent = payload.get("intent", "restore")
        raw_prefix = payload.get("clonePrefix", "copy")
        force_replan = bool(payload.get("forceReplan", False))
        failure_ctx, owned_recovery_targets = self._load_failure_context(payload.get("failureContext"))
        if (
            not isinstance(run_id, str)
            or not run_id
            or not isinstance(resources, list)
            or not 1 <= len(resources) <= 50
            or not all(isinstance(v, str) and v for v in resources)
            or intent not in {"restore", "clone"}
            or (raw_prefix is not None and not isinstance(raw_prefix, str))
        ):
            raise BackupError("Valid runId, resourceIds, and intent ('restore' or 'clone') are required")
        for resource_id in resources:
            self.config.read_resource(resource_id)

        source = self.console.read_run(run_id)
        if not source["verified"]:
            raise BackupError("Bundle source is not a verified complete backup")
        raw_graph = topology(source["envelopes"])
        self._mark_profile(raw_graph, source["envelopes"])
        bodies_by_source: dict[str, JsonObject] = {
            str(n["id"]).lower(): deepcopy(n["body"])
            for n in raw_graph["nodes"]
            if isinstance(n.get("body"), dict)
        }
        public_graph: JsonObject = {
            **self._public_graph(deepcopy(raw_graph)),
            "sourceRunId": run_id,
            "scope": self.config.scope,
        }

        is_clone = intent == "clone"
        if is_clone and failure_ctx and isinstance(failure_ctx.get("suggestedClonePrefix"), str) and not payload.get("clonePrefix"):
            raw_prefix = str(failure_ctx["suggestedClonePrefix"])
        clone_prefix = (raw_prefix or "copy").strip().lower() if is_clone else ""
        if is_clone and not re.fullmatch(r"[a-z][a-z0-9-]{1,19}", clone_prefix):
            clone_prefix = "copy"
        if is_clone:
            # Proactively probe live Azure so default clone prefix never collides with an unrelated existing resource
            for attempt_idx in range(5):
                cand_prefix = clone_prefix if attempt_idx == 0 else f"{clone_prefix[:17]}{attempt_idx + 1}"
                collision = False
                for root_rid in resources:
                    r_obj = self.config.read_resource(root_rid)
                    cand_name = f"{cand_prefix}-{r_obj.id.rsplit('/', 1)[-1]}"[:63]
                    cand_id = f"{r_obj.id.rsplit('/', 1)[0]}/{cand_name}"
                    if cand_id.lower() in owned_recovery_targets:
                        continue
                    try:
                        cand_res = self.config.resource(cand_id)
                        cand_obs = self.console.observe(cand_res, self.console._effective_api(cand_res.type))
                        if cand_obs.get("status") == "present":
                            collision = True
                            break
                    except Exception:
                        continue
                if not collision:
                    clone_prefix = cand_prefix
                    break

        targets_data: JsonObject | None = None
        subnet_cidrs_by_id: dict[str, list[str]] = {}
        if is_clone:
            targets_data = self.targets(self.config.subscription, include_networks=True)
            for vnet in targets_data.get("virtualNetworks") or []:
                if not isinstance(vnet, dict):
                    continue
                for sub in vnet.get("subnets") or []:
                    if isinstance(sub, dict) and isinstance(sub.get("id"), str):
                        subnet_cidrs_by_id[sub["id"].lower()] = [
                            str(p) for p in (sub.get("addressPrefixes") or []) if isinstance(p, str)
                        ]
            resolved_mode = "clone"
            include_related = True
            excluded_related: list[str] = []
        else:
            primary_res = self.config.read_resource(resources[0])
            primary_obs = self.console.observe(
                primary_res,
                self.console._effective_api(primary_res.type),
                require_ownership=self.config.inventory_scope == "lab",
            )
            resolved_mode = "create" if primary_obs.get("status") == "missing" else "update"
            base_def = bundle_definition(raw_graph, resources, include_related=True, exclude_related=[])
            root_keys = {r.lower() for r in resources}
            rel_candidates = [
                rid
                for rid in base_def["resourceIds"]
                if rid.lower() not in root_keys and not arm_identity(rid)[2]
            ]
            missing_rel: set[str] = set()
            for rel_id in rel_candidates:
                rel_res = self.config.read_resource(rel_id)
                rel_obs = self.console.observe(
                    rel_res,
                    self.console._effective_api(rel_res.type),
                    require_ownership=self.config.inventory_scope == "lab",
                )
                if rel_obs.get("status") == "missing":
                    missing_rel.add(rel_id.lower())
            if missing_rel:
                include_related = True
                excluded_related = [rid for rid in rel_candidates if rid.lower() not in missing_rel]
            else:
                include_related = False
                excluded_related = []

        definition = bundle_definition(
            raw_graph,
            resources,
            include_related=include_related,
            exclude_related=excluded_related,
            require_restorable=False,
        )
        nodes_by_key = {str(n["id"]).lower(): n for n in public_graph["nodes"]}

        # Synthesize safe initial overrides & deferred portal defaults so initial plan validation succeeds
        auto_overrides: list[JsonObject] = []
        auto_deferred: list[JsonObject] = []
        prefilled_dns: dict[str, str] = {}
        prefilled_ips: dict[str, str] = {}
        for rid in definition["resourceIds"]:
            nkey = rid.lower()
            node = nodes_by_key.get(nkey)
            if not node or node.get("parentId"):
                continue
            hints = node.get("cloneHints") if isinstance(node.get("cloneHints"), dict) else {}
            for cert_name in hints.get("pfxCertificates") or []:
                if isinstance(cert_name, str) and cert_name:
                    auto_deferred.append({"resourceId": node["id"], "kind": "ssl-cert", "target": cert_name})
            if is_clone:
                dns_base = hints.get("dnsLabel")
                if isinstance(dns_base, str) and dns_base:
                    cand_dns = re.sub(r"[^a-z0-9-]+", "-", f"{clone_prefix}-{dns_base}".lower()).strip("-")[:63].rstrip("-")
                    if len(cand_dns) >= 2:
                        prefilled_dns[nkey] = cand_dns
                        auto_overrides.append({
                            "resourceId": node["id"],
                            "path": "properties.dnsSettings.domainNameLabel",
                            "value": cand_dns,
                        })
                for fe in hints.get("staticFrontends") or []:
                    if not isinstance(fe, dict) or not isinstance(fe.get("name"), str):
                        continue
                    fe_name = fe["name"]
                    orig_ip = str(fe.get("privateIPAddress") or "")
                    sub_id = str(fe.get("subnetId") or "").lower()
                    cidrs = subnet_cidrs_by_id.get(sub_id, [])
                    suggested_ip = (
                        suggest_placeholder_ip(cidrs, [orig_ip] if orig_ip else (), avoid_ips={orig_ip} if orig_ip else set())
                        or str(fe.get("suggestedPrivateIp") or "")
                    )
                    if suggested_ip:
                        prefilled_ips[f"{nkey}::{fe_name.lower()}"] = suggested_ip
                        col_field = str(fe.get("collectionField") or "frontendIPConfigurations")
                        auto_overrides.append({
                            "resourceId": node["id"],
                            "path": f"properties.{col_field}[name={fe_name}].properties.privateIPAddress",
                            "value": suggested_ip,
                        })

        initial_plan: JsonObject | None = None
        plan_gate_note = ""
        if self.config.restore_enabled and all(
            bool(nodes_by_key.get(rid.lower(), {}).get("restoreSupported", True))
            for rid in definition["resourceIds"]
        ):
            review_payload: JsonObject = {
                "runId": run_id,
                "resourceIds": resources,
                "mode": resolved_mode,
                "includeRelated": include_related,
                "excludedRelated": excluded_related,
                "acknowledgeExternal": True,
                "overrides": auto_overrides,
                "deferredPortal": auto_deferred,
                **({"clonePrefix": clone_prefix, "backendPoolMode": "placeholder"} if is_clone else {}),
                **({"immutableConflict": "keep-current"} if resolved_mode == "update" else {}),
                **({"failureContext": payload["failureContext"]} if payload.get("failureContext") else {}),
                **({"forceReplan": True} if force_replan else {}),
                **({"cloneScenario": payload["cloneScenario"]} if payload.get("cloneScenario") is not None else {}),
            }
            try:
                initial_plan = self.prepare(review_payload, _task_name="analyze_target_and_plan")
            except BackupError as exc:
                if payload.get("cloneScenario") is not None:
                    raise
                plan_gate_note = str(exc)

        if initial_plan is not None and isinstance(initial_plan.get("agentPlan"), dict):
            agent_analysis = initial_plan["agentPlan"]
        else:
            draft_actions: list[JsonObject] = []
            for rid in definition["resourceIds"]:
                nkey = rid.lower()
                node = nodes_by_key.get(nkey, {"id": rid, "name": rid.rsplit("/", 1)[-1], "resourceType": ""})
                rtype = str(node.get("resourceType") or "")
                tname = f"{clone_prefix}-{node.get('name', '')}" if (is_clone and not node.get("parentId")) else str(node.get("name") or "")
                draft_actions.append({
                    "resourceId": rid,
                    "sourceResourceId": rid,
                    "resourceType": rtype,
                    "name": tname,
                    "operation": resolved_mode,
                    "apiVersion": self.console._effective_api(rtype) if rtype else "",
                    "body": bodies_by_source.get(nkey, {}),
                    "adjustments": [],
                    "warnings": [plan_gate_note] if plan_gate_note else [],
                })
            agent_analysis = self.console.agent_orchestrator.build_plan(
                mode=resolved_mode,
                actions=draft_actions,
                warnings=[plan_gate_note] if plan_gate_note else [],
                external_references=list(definition.get("externalReferences") or []),
                task_name="analyze_target_and_plan",
                bodies_by_source=bodies_by_source,
                failure_context=failure_ctx,
                force_replan=force_replan,
            )

        return {
            "analyzedAt": utc_now(),
            "intent": intent,
            "resolvedMode": resolved_mode,
            "includeRelated": include_related,
            "excludedRelated": excluded_related,
            "prefilled": {
                "clonePrefix": clone_prefix,
                "smartDnsLabels": prefilled_dns,
                "smartPrivateIps": prefilled_ips,
            },
            "graph": public_graph,
            "targets": targets_data,
            "analysis": agent_analysis,
            "initialPlan": initial_plan,
            "planGateNote": plan_gate_note,
            "cloneScenarioCatalogs": self._scenario_catalogs(source, resources) if is_clone else [],
        }

    def prepare(
        self, payload: JsonObject, *, _task_name: str = "plan_restore_workflow",
        _origin: OriginSource | None = None,
    ) -> JsonObject:
        keys(payload, {"runId", "resourceIds", "mode", "includeRelated", "ticket", "reason",
                       "acknowledgeExternal", "clonePrefix", "targetSubscriptionId", "targetResourceGroup",
                       "excludedRelated", "overrides", "immutableConflict",
                       "referenceBindings", "targetLocation", "backendPoolMode", "placeholderIps",
                       "deferredPortal", "failureContext", "forceReplan", "cloneScenario"},
             "bundle review")
        self.console.guard_scope()
        if not self.config.restore_enabled:
            raise BackupError("Restore is disabled")
        failure_ctx, owned_recovery_targets = self._load_failure_context(payload.get("failureContext"))
        force_replan = bool(payload.get("forceReplan", False))
        run_id = payload.get("runId")
        resources = payload.get("resourceIds")
        mode = payload.get("mode")
        if (not isinstance(run_id, str) or not isinstance(resources, list)
                or not all(isinstance(value, str) for value in resources) or mode not in {"create", "update", "clone"}):
            raise BackupError("Select a backup, resources and an explicit mode")
        for resource_id in resources:
            self.config.resource(resource_id)
        default_ticket = "CLONE" if mode == "clone" else "RESTORE"
        default_reason = "콘솔 독립 설정 복제" if mode == "clone" else "콘솔 백업 형상 복원"
        resolved_audit: dict[str, str] = {}
        for field, minimum, maximum, fallback in (
            ("ticket", 3, 80, default_ticket),
            ("reason", 5, 500, default_reason),
        ):
            value = payload.get(field)
            if value is None or (isinstance(value, str) and not value.strip()):
                resolved_audit[field] = fallback
            elif not isinstance(value, str) or not minimum <= len(value.strip()) <= maximum:
                raise BackupError(f"Bundle {field} is required")
            else:
                resolved_audit[field] = value.strip()
        if _origin is None:
            source = self.console.read_run(run_id)
            if not source["verified"]:
                raise BackupError("Bundle backup completion/integrity is unconfirmed")
        else:
            source = {"envelopes": _origin.envelopes}
        graph = topology(source["envelopes"])
        self._mark_profile(graph, source["envelopes"])
        payload, clone_scenario = self._materialize_clone_scenario(payload, graph)
        related = payload.get("includeRelated", True)
        if not isinstance(related, bool):
            raise BackupError("includeRelated must be boolean")
        policy = payload.get("immutableConflict", "keep-current")
        if policy not in {"block", "keep-current"}:
            raise BackupError("immutableConflict must be block or keep-current")
        if "immutableConflict" in payload and payload.get("immutableConflict") != "block" and mode != "update":
            raise BackupError("immutableConflict only applies to update mode")
        if payload.get("targetLocation") is not None and mode != "clone":
            raise BackupError("Target location is only allowed for clone mode")
        if (payload.get("backendPoolMode") is not None or payload.get("placeholderIps") is not None) and mode not in {"clone", "create"}:
            raise BackupError("Backend pool options are only allowed for clone or create mode")
        backend_pool_mode = payload.get("backendPoolMode", "placeholder" if mode == "clone" else "keep")
        if backend_pool_mode not in POOL_MODES:
            raise BackupError("backendPoolMode must be placeholder, empty or keep")
        placeholder_ips = normalize_placeholder_ips(payload.get("placeholderIps"))
        deferred_items = normalize_deferred_portal(payload.get("deferredPortal"))
        bindings = normalize_reference_bindings(payload.get("referenceBindings"))
        target_location = payload.get("targetLocation")
        if target_location is not None and not isinstance(target_location, str):
            raise BackupError("targetLocation must be a string")
        definition = bundle_definition(graph, resources, include_related=related,
                                       exclude_related=self._excluded_related(payload),
                                       only=_origin.only if _origin else None)
        nodes = {node["id"].lower(): node for node in graph["nodes"]}
        selected_key_set = {rid.lower() for rid in definition["resourceIds"]}
        for d_item in deferred_items:
            d_rid = str(d_item["resourceId"]).lower()
            if d_item["kind"] == "companion":
                if d_rid not in nodes:
                    raise BackupError("포털 후속 설정으로 지정한 연관 리소스가 백업 그래프에 없습니다.")
            elif d_rid not in selected_key_set:
                raise BackupError("포털 후속 설정으로 지정한 리소스가 선택된 대상에 포함되어 있지 않습니다.")
        if bindings:
            ext_sources = {str(edge.get("referenceId") or edge.get("to") or "").lower()
                           for edge in definition["externalReferences"]}
            for src_key in bindings:
                if not any(ref == src_key or ref.startswith(src_key + "/") for ref in ext_sources):
                    raise BackupError("연결 대상을 바꾸려는 공유 리소스가 선택된 대상의 외부 참조에 없습니다.")
        names, changes = self._changes(payload, definition["resourceIds"], mode)
        prefix = payload.get("clonePrefix")
        target: JsonObject | None = None
        if payload.get("targetSubscriptionId") is not None or payload.get("targetResourceGroup") is not None:
            if mode != "clone":
                raise BackupError("A target subscription and resource group are only allowed for clone mode")
            target = self._target(payload.get("targetSubscriptionId"), payload.get("targetResourceGroup"))
        target_scope = target["id"] if target else None
        top_ids = [rid.lower() for rid in definition["resourceIds"] if not arm_identity(rid)[2]]
        all_renamed = bool(top_ids) and all(rid in names for rid in top_ids)
        if mode == "clone" and not isinstance(prefix, str) and target is None and not all_renamed:
            raise BackupError("Clone requires an explicit target name prefix or a target resource group")
        if mode != "clone" and payload.get("clonePrefix"):
            raise BackupError("Clone prefix is only allowed for clone mode")
        targets = (clone_targets(graph, definition["resourceIds"], prefix, target_scope, names, changes,
                                 reference_bindings=bindings, target_location=target_location,
                                 backend_pool_mode=backend_pool_mode, placeholder_ips=placeholder_ips,
                                 deferred_portal=deferred_items)
                   if mode == "clone" else {})
        clone_external_edges: list[JsonObject] = []
        if mode == "clone":
            cloned_ids = {item["resourceId"].lower() for item in targets.values()}
            seen_ext: set[str] = set()
            for rid in definition["resourceIds"]:
                mapped_entry = targets[rid.lower()]
                own_target = mapped_entry["resourceId"].lower()
                projected = restore_body(mapped_entry["body"], nodes[rid.lower()]["resourceType"])
                for ref in references(projected):
                    ref_id = str(ref["id"])
                    if "/resourcegroups/" not in ref_id.lower():
                        continue
                    ref_low = ref_id.lower()
                    if ref_low == own_target or ref_low.startswith(own_target + "/"):
                        continue
                    if dependency_owner(ref_id, cloned_ids):
                        continue
                    if ref_low not in seen_ext:
                        seen_ext.add(ref_low)
                        clone_external_edges.append({"to": ref_id, "referenceId": ref_id, "kind": "shared",
                                                     "path": ref["path"]})
            if (target and target["subscriptionId"].lower() != self.config.subscription.lower()
                    and any(not str(edge["referenceId"]).lower().startswith(
                        f"/subscriptions/{target['subscriptionId'].lower()}/") for edge in clone_external_edges)):
                raise BackupError("Shared references cannot cross subscriptions; add the related resources to the clone")
        def _rebind_restore_body(val: object, path_prefix: str, rebound: list[tuple[str, str]]) -> object:
            if isinstance(val, dict):
                return {k: _rebind_restore_body(child, f"{path_prefix}.{k}" if path_prefix else k, rebound)
                        for k, child in val.items()}
            if isinstance(val, list):
                return [_rebind_restore_body(child, f"{path_prefix}[{idx}]", rebound)
                        for idx, child in enumerate(val)]
            if isinstance(val, str) and val.lower().startswith("/subscriptions/") and not path_prefix.startswith("tags"):
                bound_owner = dependency_owner(val, set(bindings))
                if bound_owner:
                    rewritten = bindings[bound_owner] + val[len(bound_owner):]
                    rebound.append((path_prefix, rewritten))
                    return rewritten
            return deepcopy(val)

        deferred_by_owner: dict[str, list[JsonObject]] = {}
        for d_item in deferred_items:
            deferred_by_owner.setdefault(str(d_item["resourceId"]).lower(), []).append(d_item)

        root_ids = {rid.lower() for rid in resources}
        actions = []
        live_targets: dict[str, JsonObject] = {}
        for resource_id in definition["resourceIds"]:
            node = nodes[resource_id.lower()]
            parent_id_low = str(node.get("parentId") or "").lower()
            owner_key = parent_id_low or resource_id.lower()
            owner_deferred = deferred_by_owner.get(resource_id.lower(), []) + (
                deferred_by_owner.get(parent_id_low, []) if parent_id_low else []
            )
            mapped = targets.get(resource_id.lower(), {
                "resourceId": resource_id,
                "body": deepcopy(node["body"]),
                "adjustments": deepcopy(node.get("omitted", [])),
                "warnings": [],
            })
            resource = self.config.resource(mapped["resourceId"], target_scope)
            body = mapped["body"]
            adjustments = list(mapped.get("adjustments", []))
            warnings = list(mapped.get("warnings", []))
            if mode != "clone":
                if bindings and isinstance(body, dict):
                    rebound_restore: list[tuple[str, str]] = []
                    body = object_value(_rebind_restore_body(body, "", rebound_restore), "rebound restore body")
                    adjustments.extend(
                        {"path": rpath, "change": "rebound",
                         "reason": f"복원 전 지정한 공유 리소스({new_ref.rsplit('/', 1)[-1]})로 연결 대상을 변경합니다."}
                        for rpath, new_ref in rebound_restore
                    )
                if changes.get(resource_id.lower()) and isinstance(body, dict):
                    for change in changes[resource_id.lower()]:
                        opath = apply_override(body, change["path"], change.get("value"), resource.type)
                        adjustments.append({
                            "path": opath, "change": "overridden",
                            "reason": "복원 전 사용자가 지정한 속성 값으로 변경합니다.",
                        })
                    body = restore_body(body, resource.type)
            if self.config.inventory_scope == "lab" and (
                    node["tags"].get("armbackupLab") != self.config.lab_id
                    or node["tags"].get("armbackupWorkload") != "true"):
                raise BackupError(f"{node['name']}: bundle source lacks approved LAB workload ownership")
            learned_apis = active_learned_api_versions()
            configured_api = self.config.api_version(resource.type)
            capture_api = str(node["captureApiVersion"] or "")
            proc_engine = self.console.agent_orchestrator.procedure_engine
            resolved_proc_api, proc_api_adjs = proc_engine.resolve_api_version(
                resource_type=resource.type,
                capture_api=capture_api,
                configured_api=configured_api,
                explicit_api_configured=resource.type in self.config.capture.api_versions,
                api_resolver=self.console.api_resolver,
                subscription_id=resource.subscription,
            )
            procedure_api_override = ""
            api = capture_api
            if proc_api_adjs and resolved_proc_api != capture_api:
                adjustments.extend(proc_api_adjs)
                api = resolved_proc_api
                procedure_api_override = resolved_proc_api
            elif resource.type in learned_apis and api != configured_api:
                adjustments.append({
                    "path": "apiVersion",
                    "change": "overridden",
                    "reason": f"진화 절차·메모리에 따라 API 버전을 {api} → {configured_api}(으)로 자동 전환합니다.",
                })
                api = configured_api
                procedure_api_override = configured_api
            elif api != configured_api:
                if (
                    resource.type in self.config.capture.api_versions
                    or not API_VERSION.fullmatch(api)
                    or api.endswith("-preview")
                ):
                    raise BackupError("Bundle API version differs from the reviewed configuration")
            observed = self.console.observe(resource, api, target_scope=target_scope)
            if (self.config.inventory_scope == "lab" and observed["status"] == "present"
                    and observed["metadataTags"].get("armbackupWorkload") != "true"):
                raise BackupError("Current bundle target is no longer an approved workload")
            is_root = resource_id.lower() in root_ids
            resumed_clone_target = False
            if mode == "clone":
                if observed["status"] == "present" and resource.id.lower() in owned_recovery_targets:
                    resumed_clone_target = True
                    adjustments.append({
                        "path": "id",
                        "change": "kept-current",
                        "reason": "직전 복제 실행에서 이미 생성된 리소스 상태를 실시간 확인하여 재생성 충돌 없이 이어서 보정·검증합니다.",
                    })
                elif observed["status"] != "missing":
                    raise BackupError(f"{node['name']}: create-only target exists or is unconfirmed")
            elif is_root:
                if mode == "create" and observed["status"] != "missing" and resource.id.lower() not in owned_recovery_targets:
                    raise BackupError(f"{node['name']}: create-only target exists or is unconfirmed")
                if mode == "update" and observed["status"] != "present":
                    raise BackupError(f"{node['name']}: update-only target is missing or unconfirmed")
            elif observed["status"] not in {"present", "missing"}:
                raise BackupError(f"{node['name']}: companion target state is unconfirmed")
            action_mode = (
                "update" if resumed_clone_target
                else ("clone" if mode == "clone" else ("update" if observed["status"] == "present" else "create"))
            )
            if mode != "clone" and action_mode == "create" and isinstance(body, dict):
                if resource.type == PIP and any(d["kind"] == "dns-label" for d in owner_deferred):
                    dns_cfg = body.get("properties", {}).get("dnsSettings")
                    if isinstance(dns_cfg, dict):
                        dns_cfg.pop("domainNameLabel", None)
                        dns_cfg.pop("reverseFqdn", None)
                        if not dns_cfg:
                            body["properties"].pop("dnsSettings", None)
                    adjustments.append({
                        "path": "properties.dnsSettings.domainNameLabel",
                        "change": "deferred-portal",
                        "portalTodo": True,
                        "reason": "복원 완료 후 Azure 포털(공용 IP › 구성)에서 DNS 이름 레이블을 직접 설정하도록 비워 둡니다.",
                    })
                if resource.type in {AGW, LB}:
                    def_fes = {str(d["target"]).lower() for d in owner_deferred if d["kind"] == "private-ip"}
                    if def_fes:
                        all_fe_ips = {
                            str(fe.get("properties", {}).get("privateIPAddress"))
                            for fe in (body.get("properties", {}).get("frontendIPConfigurations") or [])
                            if isinstance(fe, dict) and isinstance(fe.get("properties", {}).get("privateIPAddress"), str)
                        }
                        for fe in body.get("properties", {}).get("frontendIPConfigurations") or []:
                            if not isinstance(fe, dict) or not isinstance(fe.get("properties"), dict):
                                continue
                            fname = str(fe.get("name", ""))
                            if fname.lower() not in def_fes and "*" not in def_fes:
                                continue
                            fprops = fe["properties"]
                            orig_ip = str(fprops.get("privateIPAddress") or "")
                            fpath = f"properties.frontendIPConfigurations[name={fname}].properties.privateIPAddress"
                            if resource.type == AGW:
                                temp_ip = suggest_placeholder_ip((), [orig_ip] if orig_ip else (), avoid_ips=all_fe_ips | ({orig_ip} if orig_ip else set())) or "10.0.0.250"
                                all_fe_ips.add(temp_ip)
                                fprops["privateIPAddress"] = temp_ip
                                adjustments.append({
                                    "path": fpath,
                                    "change": "deferred-portal",
                                    "portalTodo": True,
                                    "autoFrontendIp": True,
                                    "origIp": orig_ip,
                                    "frontendName": fname,
                                    "subnetId": str(fprops.get("subnet", {}).get("id") if isinstance(fprops.get("subnet"), dict) else ""),
                                    "reason": f"복원 완료 후 Azure 포털(프런트엔드 IP 구성 '{fname}')에서 직접 변경하도록 임시 정적 사설 IP({temp_ip})로 먼저 생성합니다.",
                                })
                            else:
                                fprops["privateIPAllocationMethod"] = "Dynamic"
                                fprops.pop("privateIPAddress", None)
                                adjustments.append({
                                    "path": fpath,
                                    "change": "deferred-portal",
                                    "portalTodo": True,
                                    "reason": f"복원 완료 후 Azure 포털(프런트엔드 IP 구성 '{fname}')에서 정적 사설 IP를 직접 설정하도록 동적 배정으로 먼저 생성합니다.",
                                })
                if resource.type == AGW:
                    def_agw_pools = {str(d["target"]).lower() for d in owner_deferred if d["kind"] == "agw-pool"}
                    if def_agw_pools:
                        for pool in body.get("properties", {}).get("backendAddressPools") or []:
                            if not isinstance(pool, dict) or not isinstance(pool.get("properties"), dict):
                                continue
                            pname = str(pool.get("name", ""))
                            if pname.lower() in def_agw_pools or "*" in def_agw_pools:
                                pool["properties"].pop("backendAddresses", None)
                                adjustments.append({
                                    "path": f"properties.backendAddressPools[name={pname}].properties.backendAddresses",
                                    "change": "deferred-portal",
                                    "portalTodo": True,
                                    "reason": f"복원 완료 후 Azure 포털(백엔드 풀 '{pname}')에서 대상 서버 IP·FQDN을 직접 입력하도록 빈 백엔드 풀로 먼저 생성합니다.",
                                })
                if resource.type in {LB, LB_POOL}:
                    def_lb_pools = {str(d["target"]).lower() for d in owner_deferred if d["kind"] == "lb-pool"}
                    pools_iter = (
                        [(p, str(p.get("name", "")), f"properties.backendAddressPools[name={p.get('name', '')}].properties.loadBalancerBackendAddresses")
                         for p in (body.get("properties", {}).get("backendAddressPools") or []) if isinstance(p, dict)]
                        if resource.type == LB
                        else [(body, str(node.get("name", "")), "properties.loadBalancerBackendAddresses")]
                    )
                    fallback_vnet = ""
                    if resource.type == LB:
                        for fe in body.get("properties", {}).get("frontendIPConfigurations") or []:
                            fe_sub = fe.get("properties", {}).get("subnet", {}).get("id") if isinstance(fe, dict) else None
                            if isinstance(fe_sub, str) and "/subnets/" in fe_sub.lower():
                                fallback_vnet = fe_sub[:fe_sub.lower().index("/subnets/")]
                                break
                    elif parent_id_low in nodes:
                        for fe in (nodes[parent_id_low].get("body") or {}).get("properties", {}).get("frontendIPConfigurations") or []:
                            fe_sub = fe.get("properties", {}).get("subnet", {}).get("id") if isinstance(fe, dict) else None
                            if isinstance(fe_sub, str) and "/subnets/" in fe_sub.lower():
                                fallback_vnet = fe_sub[:fe_sub.lower().index("/subnets/")]
                                break
                    for pool_obj, pname, ppath in pools_iter:
                        pprops = pool_obj.get("properties") if isinstance(pool_obj, dict) else None
                        if not isinstance(pprops, dict):
                            continue
                        if pname.lower() in def_lb_pools or "*" in def_lb_pools or backend_pool_mode == "empty":
                            pprops.pop("loadBalancerBackendAddresses", None)
                            if not pprops.get("syncMode"):
                                pprops.pop("location", None)
                            adjustments.append({
                                "path": ppath,
                                "change": "deferred-portal",
                                "portalTodo": True,
                                "reason": f"복원 완료 후 Azure 포털(백엔드 풀 '{pname}')에서 대상 VM·NIC 또는 IP 주소를 직접 연결하도록 빈 백엔드 풀로 먼저 생성합니다.",
                            })
                        elif placeholder_ips:
                            explicit_ip = next((placeholder_ips[k] for k in (f"{owner_key}::{pname.lower()}", pname.lower()) if k in placeholder_ips), "")
                            if explicit_ip:
                                ip_vals = [part.strip() for part in explicit_ip.split(",") if part.strip()]
                                vnet_ref = str(pprops.get("virtualNetwork", {}).get("id") if isinstance(pprops.get("virtualNetwork"), dict) else "")
                                if not vnet_ref:
                                    for m_item in pprops.get("loadBalancerBackendAddresses") or []:
                                        mv = m_item.get("properties", {}).get("virtualNetwork", {}).get("id") if isinstance(m_item, dict) and isinstance(m_item.get("properties"), dict) else None
                                        if isinstance(mv, str) and mv:
                                            vnet_ref = mv
                                            break
                                vnet_ref = vnet_ref or fallback_vnet
                                has_sync = bool(pprops.get("syncMode"))
                                if vnet_ref and not has_sync:
                                    pprops.pop("virtualNetwork", None)
                                pprops["loadBalancerBackendAddresses"] = [
                                    {
                                        "name": f"placeholder-{idx + 1}",
                                        "properties": {
                                            "ipAddress": ip_v,
                                            **({} if has_sync or not vnet_ref else {"virtualNetwork": {"id": vnet_ref}}),
                                        },
                                    }
                                    for idx, ip_v in enumerate(ip_vals)
                                ]
                                adjustments.append({
                                    "path": ppath,
                                    "change": "overridden",
                                    "vnetId": vnet_ref,
                                    "autoPlaceholder": False,
                                    "reason": f"복원 시 지정한 사설 IP({', '.join(ip_vals)})로 백엔드 풀을 구성합니다.",
                                })
            if observed["status"] == "present":
                state_block, state_warnings = inspect_runtime_state(resource.type, observed["raw"], action_mode, snapshot=body)
                if state_block:
                    raise BackupError(f"{node['name']}: {state_block}")
                warnings.extend(state_warnings)
            if action_mode == "create" and resource.type == AGW:
                body = deepcopy(body)
                gw_adj, gw_warn = reconcile_gateway_secrets_and_identity(body, mode="create")
                adjustments.extend(gw_adj)
                warnings.extend(gw_warn)
            if mode == "clone":
                body = restore_body(body, resource.type)
                shared_ip = exclusive_reference(body, {item["resourceId"].lower() for item in targets.values()})
                if shared_ip:
                    raise BackupError(
                        f"{node['name']}: 복제본이 원본의 공용 IP({shared_ip.rsplit('/', 1)[1]})를 그대로 참조합니다. "
                        "공용 IP는 한 곳에만 연결할 수 있으므로 '연관 자원 추가'로 공용 IP를 함께 복제하세요.")
            if action_mode == "update":
                body = deepcopy(body)
                live = restore_body(observed["raw"], resource.type)
                if resource.type == AGW and owner_deferred:
                    def_subs = {str(d["target"]).lower() for d in owner_deferred if d["kind"] == "subnet-binding"}
                    if def_subs:
                        live_gw_map = {
                            str(g.get("name", "")).lower(): g.get("properties", {}).get("subnet")
                            for g in (live.get("properties", {}).get("gatewayIPConfigurations") or [])
                            if isinstance(g, dict) and isinstance(g.get("properties"), dict)
                        }
                        for g in body.get("properties", {}).get("gatewayIPConfigurations") or []:
                            if not isinstance(g, dict) or not isinstance(g.get("properties"), dict):
                                continue
                            gname = str(g.get("name", ""))
                            snap_sub_id = str(g["properties"].get("subnet", {}).get("id") if isinstance(g["properties"].get("subnet"), dict) else "").lower()
                            live_sub_obj = live_gw_map.get(gname.lower())
                            live_sub_id = str(live_sub_obj.get("id") if isinstance(live_sub_obj, dict) else "").lower()
                            if live_sub_obj and live_sub_id != snap_sub_id and (
                                gname.lower() in def_subs or snap_sub_id in def_subs or "*" in def_subs
                            ):
                                g["properties"]["subnet"] = deepcopy(live_sub_obj)
                                adjustments.append({
                                    "path": f"properties.gatewayIPConfigurations[name={gname}].properties.subnet.id",
                                    "change": "kept-current",
                                    "portalTodo": True,
                                    "reason": "복원 완료 후 Azure 포털에서 네트워크 구성을 직접 점검하도록 현재 연결된 게이트웨이 서브넷을 그대로 유지합니다.",
                                })
                    def_agw_upd_pools = {str(d["target"]).lower() for d in owner_deferred if d["kind"] == "agw-pool"}
                    if def_agw_upd_pools:
                        live_pools_map = {
                            str(p.get("name", "")).lower(): p.get("properties", {}).get("backendAddresses")
                            for p in (live.get("properties", {}).get("backendAddressPools") or [])
                            if isinstance(p, dict) and isinstance(p.get("properties"), dict)
                        }
                        for p in body.get("properties", {}).get("backendAddressPools") or []:
                            if not isinstance(p, dict) or not isinstance(p.get("properties"), dict):
                                continue
                            pname = str(p.get("name", ""))
                            if pname.lower() in def_agw_upd_pools or "*" in def_agw_upd_pools:
                                live_addrs = live_pools_map.get(pname.lower())
                                if isinstance(live_addrs, list) and live_addrs:
                                    p["properties"]["backendAddresses"] = deepcopy(live_addrs)
                                else:
                                    p["properties"].pop("backendAddresses", None)
                                adjustments.append({
                                    "path": f"properties.backendAddressPools[name={pname}].properties.backendAddresses",
                                    "change": "kept-current",
                                    "portalTodo": True,
                                    "reason": f"복원 완료 후 Azure 포털(백엔드 풀 '{pname}')에서 직접 조정하도록 현재 백엔드 대상 주소를 그대로 유지합니다.",
                                })
                if resource.type in {LB, LB_POOL} and owner_deferred:
                    def_lb_upd_pools = {str(d["target"]).lower() for d in owner_deferred if d["kind"] == "lb-pool"}
                    if def_lb_upd_pools:
                        if resource.type == LB:
                            live_lb_pools = {
                                str(p.get("name", "")).lower(): p.get("properties", {}).get("loadBalancerBackendAddresses")
                                for p in (live.get("properties", {}).get("backendAddressPools") or [])
                                if isinstance(p, dict) and isinstance(p.get("properties"), dict)
                            }
                            for p in body.get("properties", {}).get("backendAddressPools") or []:
                                if not isinstance(p, dict) or not isinstance(p.get("properties"), dict):
                                    continue
                                pname = str(p.get("name", ""))
                                if pname.lower() in def_lb_upd_pools or "*" in def_lb_upd_pools:
                                    live_addrs = live_lb_pools.get(pname.lower())
                                    if isinstance(live_addrs, list) and live_addrs:
                                        p["properties"]["loadBalancerBackendAddresses"] = deepcopy(live_addrs)
                                    else:
                                        p["properties"].pop("loadBalancerBackendAddresses", None)
                                    adjustments.append({
                                        "path": f"properties.backendAddressPools[name={pname}].properties.loadBalancerBackendAddresses",
                                        "change": "kept-current",
                                        "portalTodo": True,
                                        "reason": f"복원 완료 후 Azure 포털(백엔드 풀 '{pname}')에서 직접 조정하도록 현재 백엔드 풀 멤버를 그대로 유지합니다.",
                                    })
                        else:
                            pname = str(node.get("name", ""))
                            if pname.lower() in def_lb_upd_pools or "*" in def_lb_upd_pools:
                                live_addrs = live.get("properties", {}).get("loadBalancerBackendAddresses")
                                pprops = body.setdefault("properties", {})
                                if isinstance(live_addrs, list) and live_addrs:
                                    pprops["loadBalancerBackendAddresses"] = deepcopy(live_addrs)
                                else:
                                    pprops.pop("loadBalancerBackendAddresses", None)
                                adjustments.append({
                                    "path": "properties.loadBalancerBackendAddresses",
                                    "change": "kept-current",
                                    "portalTodo": True,
                                    "reason": f"복원 완료 후 Azure 포털(백엔드 풀 '{pname}')에서 직접 조정하도록 현재 백엔드 풀 멤버를 그대로 유지합니다.",
                                })
                if resource.type == AGW:
                    gw_adj, gw_warn = reconcile_gateway_secrets_and_identity(
                        body, mode="update", live=live, conflict_policy=policy,
                    )
                    adjustments.extend(gw_adj)
                    warnings.extend(gw_warn)
                conflicts = immutable_conflicts(resource.type, body, live, observed["raw"])
                learned_immutables = self.console.agent_memory.compiled_rules()["immutablePaths"].get(resource.type, {})
                existing_conflict_paths = {str(c["path"]) for c in conflicts}
                for lpath, lreason in learned_immutables.items():
                    if lpath in existing_conflict_paths:
                        continue
                    from armbackup.foundry_agent import _read_field_path

                    has_snap, snap_v = _read_field_path(body, lpath)
                    has_live, live_v = _read_field_path(live, lpath)
                    if (has_snap or has_live) and snap_v != live_v:
                        conflicts.append({
                            "path": lpath,
                            "backup": snap_v,
                            "current": live_v,
                            "reason": lreason,
                            "keepable": True,
                        })
                if conflicts and policy != "keep-current":
                    raise BackupError(f"{node['name']}: {immutable_message(conflicts)}")
                if conflicts:
                    adjustments += keep_current(body, live, conflicts)
                lost = destructive_changes(resource.type, body, live, observed["raw"])
                if lost and policy != "keep-current":
                    raise BackupError(f"{node['name']}: {destructive_message(resource.type, lost)}")
                if lost:
                    adjustments += preserve_in_use_children(resource.type, body, live, lost)

            # Apply declarative Markdown Runbook options, schema migrations, stripPaths, customOverrides & immutablePaths
            proc_spec = self.console.procedure_store.get_procedure(resource.type)
            live_projected = restore_body(observed["raw"], resource.type) if observed["status"] == "present" else None
            if isinstance(body, dict):
                deferred_dyn_targets = {
                    str(d.get("target") or "").lower()
                    for d in owner_deferred
                    if d.get("kind") == "dynamic-option" and d.get("target")
                }
                if deferred_dyn_targets:
                    adjustments.extend(
                        proc_engine.apply_deferred_runbook_options(
                            resource_type=resource.type,
                            body=body,
                            mode=action_mode,
                            live_body=live_projected,
                            deferred_targets=deferred_dyn_targets,
                        )
                    )
                user_ov_paths = {
                    str(c.get("path") or "")
                    for c in (changes.get(resource_id.lower()) or [])
                    if isinstance(c, dict) and c.get("path")
                }
                proc_adjs, proc_warns = proc_engine.apply_projection_and_migrations(
                    resource_type=resource.type,
                    body=body,
                    mode=action_mode,
                    capture_api=capture_api,
                    target_api=api,
                    live_body=live_projected,
                    immutable_policy=policy,
                    user_overridden_paths=user_ov_paths,
                )
                adjustments.extend(proc_adjs)
                warnings.extend(proc_warns)

            proc_stab = float(proc_spec.get("execution", {}).get("stabilizationDelaySeconds") or 0)
            action_entry: JsonObject = {
                "resourceId": resource.id, "sourceResourceId": resource_id, "resourceType": resource.type,
                "apiVersion": api, "sourceCaptureApiVersion": node["captureApiVersion"],
                "procedureRevision": int(proc_spec.get("revision") or 1),
                "name": resource.id.rsplit("/", 1)[1], "body": body,
                "adjustments": adjustments, "warnings": warnings,
                "expectedFingerprint": observed.get("fingerprint"),
                "expectedConfigurationFingerprint": (
                    digest(encode_json(configuration_body(observed["raw"], resource.type)))
                    if observed["status"] == "present" else None),
                "wasPresent": observed["status"] == "present",
                "snapshotSha256": digest(encode_json(next(item for item in source["envelopes"]
                                                         if item["resourceId"].lower() == resource_id.lower()))),
            }
            unsent = list(proc_spec.get("projection", {}).get("stripPaths") or [])
            if unsent:
                action_entry["unsentPaths"] = unsent
            if procedure_api_override:
                action_entry["procedureApiOverride"] = procedure_api_override
            if proc_stab > 0:
                action_entry["stabilizationDelaySeconds"] = proc_stab
            if _origin is not None:
                action_entry["sourceRunId"] = _origin.runs[resource_id.lower()]
            live_targets[resource.id.lower()] = observed
            actions.append(action_entry)
        allowed_sub = target["subscriptionId"] if target else None
        if mode == "clone":
            external_edges = clone_external_edges
        else:
            action_ids = {action["resourceId"].lower() for action in actions}
            seen_restore_ext: set[str] = set()
            external_edges = [edge for edge in definition["externalReferences"] if edge.get("kind") == "contained"]
            for edge in external_edges:
                seen_restore_ext.add(str(edge.get("referenceId") or edge.get("to") or "").lower())
            for action in actions:
                own_id = action["resourceId"].lower()
                for ref in references(restore_body(action["body"], action["resourceType"])):
                    ref_id = str(ref["id"])
                    if "/resourcegroups/" not in ref_id.lower():
                        continue
                    ref_low = ref_id.lower()
                    if ref_low == own_id or ref_low.startswith(own_id + "/"):
                        continue
                    if dependency_owner(ref_id, action_ids):
                        continue
                    if ref_low not in seen_restore_ext:
                        seen_restore_ext.add(ref_low)
                        external_edges.append({"to": ref_id, "referenceId": ref_id, "kind": "shared", "path": ref["path"]})
        external = [self._external(edge, allowed_subscription=allowed_sub) for edge in external_edges]
        subnet_prefixes = {
            str(item["id"]).lower(): list(item["addressPrefixes"])
            for item in external
            if item.get("resourceType") == "microsoft.network/virtualnetworks/subnets"
            and isinstance(item.get("addressPrefixes"), list)
        }
        vnet_cidrs: dict[str, list[str]] = {}
        for item in external:
            if not isinstance(item.get("addressPrefixes"), list):
                continue
            iid_low = str(item["id"]).lower()
            if item.get("resourceType") == "microsoft.network/virtualnetworks":
                vnet_cidrs[iid_low] = list(item["addressPrefixes"])
            elif "/subnets/" in iid_low:
                vnet_cidrs.setdefault(iid_low.split("/subnets/")[0], []).extend(item["addressPrefixes"])
        if mode == "clone":
            refine_placeholder_pool_ips(actions, vnet_cidrs)
            for action in actions:
                action_overrides = {
                    str(c["path"]) for c in changes.get(str(action["sourceResourceId"]).lower(), [])
                }
                reconcile_clone_subnet_ips(
                    action["resourceType"], action["body"], subnet_prefixes,
                    action_overrides, action["adjustments"],
                )
                validate_subnet_ips(action["resourceType"], action["body"], subnet_prefixes)
            self._same_region(actions, external)
        elif bindings or changes or deferred_items or placeholder_ips:
            refine_placeholder_pool_ips(actions, vnet_cidrs)
            for action in actions:
                action_overrides = {
                    str(c["path"]) for c in changes.get(str(action["sourceResourceId"]).lower(), [])
                }
                reconcile_clone_subnet_ips(
                    action["resourceType"], action["body"], subnet_prefixes,
                    action_overrides, action["adjustments"],
                )
                validate_subnet_ips(action["resourceType"], action["body"], subnet_prefixes)
        portal_todos: list[JsonObject] = []
        action_by_source = {str(a["sourceResourceId"]).lower(): a for a in actions}
        guide_by_kind = {
            "private-ip": ("사설 프런트엔드 정적 IP", "포털 › 프런트엔드 IP 구성에서 원하는 정적 사설 IP로 변경"),
            "dns-label": ("공용 IP DNS 도메인 레이블", "포털 › 공용 IP › 구성(Configuration)에서 DNS 이름 레이블 설정"),
            "ssl-cert": ("SSL/TLS 인증서 및 수신기", "포털 › Application Gateway › SSL 인증서·수신기(Listeners)에서 인증서 등록"),
            "lb-pool": ("Load Balancer 백엔드 풀", "포털 › Load Balancer › 백엔드 풀에서 대상 VM·NIC 또는 IP 주소 연결"),
            "agw-pool": ("Application Gateway 백엔드 풀", "포털 › Application Gateway › 백엔드 풀에서 대상 서버 IP·FQDN 입력"),
            "subnet-binding": ("게이트웨이·프런트엔드 서브넷", "포털 › 가상 네트워크 / 서브넷 구성 점검"),
            "companion": ("연관 정책·동반 리소스", "포털에서 연관 정책 리소스 직접 생성 또는 연결 확인"),
            "dynamic-option": ("AI·스키마 분석 맞춤 속성", "포털 › 해당 리소스 설정 블레이드에서 속성 값 직접 확인 및 조정"),
        }
        for d_item in deferred_items:
            src_low = str(d_item["resourceId"]).lower()
            act = action_by_source.get(src_low)
            src_node = nodes.get(src_low, {})
            res_name = str(act["name"] if act else src_node.get("name") or d_item["resourceId"].rsplit("/", 1)[-1])
            res_id = str(act["resourceId"] if act else d_item["resourceId"])
            d_kind = str(d_item["kind"])
            d_target = str(d_item.get("target") or "")
            base_title, portal_guide = guide_by_kind.get(d_kind, (d_kind, "Azure 포털에서 직접 설정"))
            short_target = d_target.rsplit("/", 1)[-1] if d_target.startswith("/subscriptions/") else d_target
            full_title = f"{base_title} ({short_target})" if short_target and short_target != "domainNameLabel" else base_title
            portal_todos.append({
                "resource": res_name,
                "resourceId": res_id,
                "kind": d_kind,
                "target": d_target,
                "title": full_title,
                "portalGuide": portal_guide,
            })
        selected_ids = {identifier.lower() for identifier in definition["resourceIds"]}
        if clone_scenario:
            for action in actions:
                action["cloneScenario"] = deepcopy(clone_scenario)
            for todo in clone_scenario.get("portalTodos") or []:
                portal_todos.append({
                    "resource": "복제 시나리오", "resourceId": actions[0]["resourceId"],
                    "kind": "clone-scenario", "title": clone_scenario["title"], "portalGuide": todo,
                })
        addresses = [address for address in graph["addresses"] if address["from"].lower() in selected_ids]
        if (external or addresses) and payload.get("acknowledgeExternal") is not True:
            raise BackupError("Explicitly acknowledge shared/address dependencies; they are not restored")
        all_warnings = [w for act in actions for w in act.get("warnings", [])]
        for act in actions:
            act["operation"] = "clone" if (mode == "clone" and not act.get("wasPresent")) else ("update" if act.get("wasPresent") else "create")
        cross_boundary = bool(
            (target and target["subscriptionId"].lower() != self.config.subscription.lower())
            or (isinstance(target_location, str) and target_location.strip())
        )
        bp_key, _ = compute_blueprint_key(
            mode=mode,
            resource_types=[str(a.get("resourceType") or "") for a in actions],
            cross_boundary=cross_boundary,
            scenario_key=scenario_fingerprint(clone_scenario),
        )
        stored_bp, _ = self.console.agent_orchestrator.plan_store.load_blueprint(bp_key)
        bp_applied = (self.console.agent_orchestrator.plan_store.apply_blueprint_to_actions(stored_bp, actions)
                      if clone_scenario is None else 0)
        if bp_applied:
            for act in actions:
                if any(a.get("path") == "apiVersion" for a in (act.get("adjustments") or [])):
                    act["blueprintApiOverride"] = act["apiVersion"]
        for act in actions:
            target_key = str(act["resourceId"]).lower()
            if target_key in owned_recovery_targets and already_applied(act, live_targets[target_key]):
                act["noChange"] = True
        bodies_by_source = {
            str(act.get("sourceResourceId") or act["resourceId"]).lower(): act["body"]
            for act in actions
            if isinstance(act.get("body"), dict)
        }
        agent_plan = self.console.agent_orchestrator.build_plan(
            mode=mode,
            actions=actions,
            warnings=all_warnings,
            external_references=external,
            task_name=_task_name,
            bodies_by_source=bodies_by_source,
            target_scope=target_scope or self.config.scope,
            cross_boundary=cross_boundary,
            failure_context=failure_ctx,
            force_replan=force_replan,
        )
        if clone_scenario:
            agent_plan["cloneScenario"] = deepcopy(clone_scenario)
            agent_plan["strategy"] = f"{clone_scenario['summary']} · {agent_plan['strategy']}"
            if clone_scenario.get("llmInvoked"):
                agent_plan.update({
                    "engineMode": "foundry-agent", "llmInvoked": True,
                    "llmTriggerReasons": [*agent_plan.get("llmTriggerReasons", []), "custom-clone-scenario"],
                })
        identifier = str(uuid.uuid4())
        plan: JsonObject = {
            "id": identifier, "schemaVersion": 1, "scope": self.config.scope, "sourceRunId": run_id,
            "mode": "create" if mode == "clone" else mode, "operationMode": mode,
            "ticket": resolved_audit["ticket"], "reason": resolved_audit["reason"],
            "createdAt": utc_now(),
            "expiresAt": (datetime.now(UTC) + timedelta(minutes=60)).isoformat().replace("+00:00", "Z"),
            "bundle": definition, "actions": actions, "sharedDependencies": external,
            "addressDependencies": addresses,
            "agentPlan": agent_plan,
            **({"cloneScenario": clone_scenario} if clone_scenario else {}),
            "limitations": ["Only reviewed API fields in the configured subscription", "Public IP/domain identities may change after recreation",
                            "Backend contents, secrets/certificates and shared resources are not restored",
                            "No atomic lock over Azure Portal/other tools", "Failure is not rollback"],
        }
        if portal_todos:
            plan["portalTodos"] = portal_todos
        if definition["excludedRelations"]:
            plan["limitations"].append("VNet 피어링, 서브넷에 연결된 NIC·프라이빗 엔드포인트, 백엔드 풀의 NIC 멤버는 복원·복제하지 않습니다")
        if target:
            plan["target"] = target
            plan["targetScope"] = target["id"]
            plan["limitations"].append("The managed identity needs write access to the target resource group; this is not pre-verified")
        failed_job_id = str((failure_ctx or {}).get("failedJobId") or "")
        if _origin is not None:
            plan["recovery"] = _origin.link
        elif failed_job_id and find_pending(self.console.archive, failed_job_id, self.config.scope):
            plan["recovery"] = {"choice": "continue", "jobId": failed_job_id}
        return self.save_plan(plan)

    def save_plan(self, plan: JsonObject) -> JsonObject:
        """Store a reviewed plan and return what the operator approves; bodies stay on the server."""
        sha = digest(encode_json(plan))
        with self.console.archive.guard("capture"):
            self.console.guard_scope()
            events = self.console.events(plan["id"], plan["id"], plan["ticket"])
            events.emit("bundle_plan_reviewed", status="PendingApproval", resource_id=self.config.scope,
                        resources=len(plan["actions"]), planSha256=sha)
            events.flush()
            self.console.archive.put(f"console/bundle-plans/{plan['id']}.json", encode_json(plan))
        return {"id": plan["id"], "approvalSha256": sha, "sourceRunId": plan["sourceRunId"],
                "mode": plan["operationMode"],
                "ticket": plan["ticket"], "reason": plan["reason"], "expiresAt": plan["expiresAt"],
                "actions": [{key: value for key, value in action.items() if key != "body"}
                            for action in plan["actions"]],
                "sharedDependencies": plan["sharedDependencies"],
                "addressDependencies": plan["addressDependencies"],
                "target": plan.get("target"),
                "confirmation": self._confirmation_for(plan, self.config.confirmation),
                "bundle": plan["bundle"], "limitations": plan["limitations"],
                "portalTodos": plan.get("portalTodos", []),
                "cloneScenario": plan.get("cloneScenario"),
                "includeRelated": plan["bundle"]["includeRelated"],
                "agentPlan": plan["agentPlan"]}

    def _expected_action_api(self, resource_type: str, source_capture_api: str) -> str:
        rtype = resource_type.lower()
        learned_apis = active_learned_api_versions()
        configured_api = self.config.api_version(rtype)
        if (
            rtype not in learned_apis
            and rtype not in self.config.capture.api_versions
            and bool(API_VERSION.fullmatch(source_capture_api))
            and not source_capture_api.endswith("-preview")
        ):
            return source_capture_api
        return configured_api

    def _safety(self, plan: JsonObject, job: JsonObject, events: Events) -> str:
        run_id = new_run_id()
        manifest: JsonObject = {"schemaVersion": 1, "runId": run_id, "kind": "safety",
                               "startedAt": utc_now(), "status": "Captured", "resources": [],
                               "absences": [], "bundlePlanId": plan["id"], "sourceRunId": plan["sourceRunId"]}
        target_scope = plan.get("targetScope")
        capture = Backup(
            self.config.capture, self.console.arm, self.console.archive, events,
            catalog=self.console.catalog,
            inventory_scope=self.config.inventory_scope,
            lab_id=self.config.lab_id,
        )
        envelopes: list[JsonObject] = []
        for action in plan["actions"]:
            resource = self.config.resource(action["resourceId"], target_scope)
            observed = self.console.observe(resource, action["apiVersion"], target_scope=target_scope)
            if observed["status"] not in {"present", "missing"}:
                raise BackupError("Bundle safety state is unconfirmed")
            if observed.get("fingerprint") != action["expectedFingerprint"]:
                raise BackupError("Bundle target changed after review")
            if observed["status"] == "present":
                entry, envelope, content = capture.capture_envelope(
                    resource, action["apiVersion"],
                    {"tags": observed.get("metadataTags", {}), "bundlePlanId": plan["id"],
                     "ownershipParent": ownership_parent(resource.id) or ""},
                )
                events.emit("resource_captured", resource_id=resource.id, status="Succeeded",
                            bytes=len(content), apiVersion=action["apiVersion"])
                if digest(encode_json(envelope["raw"])) != action["expectedFingerprint"]:
                    raise BackupError("Bundle safety readback/shape mismatch")
                manifest["resources"].append(entry)
                envelopes.append(envelope)
            else:
                manifest["absences"].append({"resourceId": resource.id, "status": "ConfirmedAbsent",
                                             "observedAt": observed["observedAt"], "source": "ARM GET"})
        manifest.update({"finishedAt": utc_now(), "capturedCount": len(manifest["resources"])})
        events.emit("bundle_safety_completed", status="Succeeded", resource_id=self.config.scope,
                    safetyRunId=run_id, resources=len(plan["actions"]))
        events.flush()
        ingestion = (
            "Degraded" if getattr(events, "degraded", False)
            else ("Accepted" if self.config.capture.logging_enabled else "Disabled")
        )
        chunk_summaries = {
            str(env["resourceId"]).lower(): summarize_envelope_for_catalog(
                env, inventory_scope=self.config.inventory_scope, lab_id=self.config.lab_id,
            )
            for env in envelopes
        }
        pack_name, pack_bytes, _ = build_pack(
            run_id,
            manifest,
            envelopes,
            complete={"completedAt": utc_now(), "logsIngestion": ingestion, "kind": "safety"},
            chunk_summaries=chunk_summaries,
        )
        self.console.archive.put(pack_name, pack_bytes)
        self.console.catalog.record_pack(pack_name, pack_bytes, locked=True)
        if not self.console.read_run(run_id)["verified"]:
            raise BackupError("Bundle safety completion verification failed")
        job["safetyRunId"] = run_id
        return run_id

    def restore(self, job: JsonObject, payload: JsonObject) -> JsonObject:
        keys(payload, {"planId", "approvalSha256", "confirmGroup"}, "bundle execution")
        identifier = payload.get("planId")
        if not isinstance(identifier, str) or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", identifier):
            raise BackupError("Invalid bundle plan ID")
        plan = json_document(self.console.archive.get(f"console/bundle-plans/{identifier}.json"))
        # A clone only creates new resources, so the typed scope confirmation applies to restores alone.
        confirmed = (plan.get("operationMode") == "clone"
                     or payload.get("confirmGroup") == self._confirmation_for(plan, self.config.confirmation))
        if (digest(encode_json(plan)) != payload.get("approvalSha256") or plan.get("scope") != self.config.scope
                or not confirmed):
            raise BackupError("Bundle approval hash/scope confirmation mismatch")
        if not self.config.restore_enabled:
            raise BackupError("Restore is disabled")
        deadline = datetime.fromisoformat(plan["expiresAt"].replace("Z", "+00:00"))
        if deadline <= datetime.now(UTC):
            raise BackupError("Bundle review expired")
        if self._official() and any(
            str(action["resourceType"]).lower() not in OFFICIAL_BUNDLE_TYPES
            for action in plan["actions"]
        ):
            raise BackupError("1차 지원 범위 밖의 리소스가 포함된 이전 계획입니다. 지원 대상을 다시 선택해 주세요.")
        events = self.console.events(job["id"], job["id"], plan["ticket"])
        applied: list[str] = []
        verified: list[str] = []
        created_by_parent: dict[str, str] = {}
        link: JsonObject | None = plan.get("recovery")
        previous: JsonObject | None = None
        started: JsonObject | None = None
        target_scope = plan.get("targetScope")
        op_mode = str(plan.get("operationMode", plan["mode"]))
        orchestrator = self.console.agent_orchestrator
        stored_agent_plan = plan.get("agentPlan")
        agent_state: JsonObject = (
            deepcopy(stored_agent_plan)
            if isinstance(stored_agent_plan, dict)
            else orchestrator.build_plan(
                mode=op_mode,
                actions=plan["actions"],
                warnings=[],
                external_references=plan.get("sharedDependencies", []),
            )
        )
        pending_memories: list[JsonObject] = []
        pending_procedure_patches: list[JsonObject] = []
        dynamic_omitted_or_kept: list[JsonObject] = []
        job_started_at = utc_now()
        flight_recorder = ArmFlightRecorder(
            job_id=str(job.get("id") or identifier),
            plan_id=identifier,
            mode=op_mode,
        )
        steps: list[JsonObject] = [
            {
                "resourceId": action["resourceId"],
                "name": action["name"],
                "resourceType": action["resourceType"],
                "mode": "clone" if op_mode == "clone" else ("update" if action.get("wasPresent") else "create"),
                "status": "pending",
            }
            for action in plan["actions"]
        ]

        def _sync_agent_job(**extra: object) -> None:
            with self.console.jobs_lock:
                job.update({
                    **extra,
                    "steps": deepcopy(steps),
                    "agent": deepcopy(agent_state),
                })

        with self.console.archive.guard("capture"), instrument_console_arm(self.console, flight_recorder):
            self.console.guard_scope()
            if link is not None:
                previous = load_pending(self.console.archive, link["jobId"], self.config.scope)
            if target_scope:
                target = plan["target"]
                if self._target(target["subscriptionId"], target["resourceGroup"])["id"] != target_scope:
                    raise BackupError("Clone target changed after review; no write performed")
            for action in plan["actions"]:
                expected_api = self._expected_action_api(
                    str(action["resourceType"]),
                    str(action.get("sourceCaptureApiVersion") or ""),
                )
                if (
                    action["apiVersion"] != expected_api
                    and action.get("blueprintApiOverride") != action["apiVersion"]
                    and action.get("procedureApiOverride") != action["apiVersion"]
                ):
                    raise BackupError("Bundle API configuration changed after review")
            claim = f"console/bundle-claims/{identifier}.json"
            if self.console.archive.names(claim):
                raise BackupError("This bundle plan was already submitted; inspect its result")
            self.console.archive.put(claim, encode_json({"operationId": job["id"], "claimedAt": utc_now()}))
            flight_recorder.set_context(phase="safety-backup", step=0)
            _sync_agent_job(
                phase="safety-backup",
                operationMode=op_mode,
                ticket=plan["ticket"],
                planId=identifier,
                sourceRunId=plan["sourceRunId"],
                plannedResources=[action["resourceId"] for action in plan["actions"]],
                appliedResources=[],
                verifiedResources=[],
                totalCount=len(plan["actions"]),
                completedCount=0,
                currentResourceName="",
                **({"portalTodos": deepcopy(plan["portalTodos"])} if plan.get("portalTodos") else {}),
                **({"recovery": deepcopy(link)} if link else {}),
            )
            safety_id = self._safety(plan, job, events)
            agent_state.setdefault("timeline", []).append({
                "at": utc_now(),
                "phase": "safety-backup",
                "title": f"안전 백업(Safety Snapshot) 검증 완료 · {safety_id}",
                "detail": f"대상 리소스 {len(plan['actions'])}건의 변경 전 스냅샷 무결성 확인 완료",
            })
            _sync_agent_job()
            ledger = ChangeLedger(previous["resources"] if previous else None)
            sources: dict[str, dict[str, JsonObject]] = {}
            for action in plan["actions"]:
                ledger.register(action, safety_id)
                source_run_id = str(action.get("sourceRunId") or plan["sourceRunId"])
                if source_run_id not in sources:
                    source = self.console.read_run(source_run_id)
                    if not source["verified"]:
                        raise BackupError("Bundle source no longer verifies")
                    sources[source_run_id] = {item["resourceId"].lower(): item for item in source["envelopes"]}
                snapshot = sources[source_run_id].get(action.get("sourceResourceId", action["resourceId"]).lower())
                if snapshot is None or digest(encode_json(snapshot)) != action["snapshotSha256"]:
                    raise BackupError("Bundle source changed after review")
            allowed_sub = plan["target"]["subscriptionId"] if isinstance(plan.get("target"), dict) else None
            for external in plan["sharedDependencies"]:
                if external.get("unverifiedContract"):
                    continue
                current_external = self._external(
                    {"to": external["id"], "ownershipRequired": external["ownershipRequired"]},
                    allowed_subscription=allowed_sub,
                )
                if current_external["fingerprint"] != external["fingerprint"]:
                    raise BackupError("Shared dependency changed after review; no write performed")

            def _live_body_lookup(res_id: str, api_ver: str) -> JsonObject | None:
                res_obj = self.config.resource(res_id, target_scope)
                obs = self.console.observe(res_obj, api_ver, target_scope=target_scope)
                if obs["status"] != "present" or not isinstance(obs.get("raw"), dict):
                    return None
                return restore_body(obs["raw"], res_obj.type)

            current_step_idx = 0
            current_action: JsonObject | None = None
            last_live_sit: JsonObject | None = None
            try:
                for idx, action in enumerate(plan["actions"]):
                    current_step_idx = idx + 1
                    current_action = action
                    last_live_sit = None
                    flight_recorder.set_context(phase="preflight", step=idx + 1)
                    self.console.guard_scope()
                    self.console.archive.assert_lock()
                    if deadline <= datetime.now(UTC):
                        raise BackupError("Bundle approval expired before write; safety is retained")
                    resource = self.config.resource(action["resourceId"], target_scope)
                    observed = self.console.observe(resource, action["apiVersion"], target_scope=target_scope)
                    parent = arm_identity(resource.id)[2]
                    parent_applied = parent is not None and parent.lower() in {item_id.lower() for item_id in applied}
                    expect_present = bool(action.get("wasPresent"))
                    if not expect_present and observed["status"] != "missing":
                        expected = created_by_parent.get(resource.id.lower())
                        if not parent_applied or expected is None or observed.get("fingerprint") != expected:
                            raise BackupError("A create-only bundle target appeared before write")
                    if expect_present:
                        if observed["status"] != "present":
                            raise BackupError("An update-only bundle target disappeared before write")
                        if observed["fingerprint"] != action["expectedFingerprint"]:
                            config_fingerprint = digest(encode_json(configuration_body(observed["raw"], resource.type)))
                            dependency_applied = any(
                                reference["id"].lower() == applied_id.lower()
                                or reference["id"].lower().startswith(applied_id.lower() + "/")
                                for reference in references(action["body"]) for applied_id in applied)
                            if (not parent_applied and not dependency_applied) or config_fingerprint != action["expectedConfigurationFingerprint"]:
                                job["targetDrift"] = {"resourceId": resource.id,
                                                      "configurationChanged": config_fingerprint != action["expectedConfigurationFingerprint"]}
                                raise BackupError("An update-only bundle target changed before write")
                            events.emit("bundle_readonly_state_revalidated", resource_id=resource.id,
                                        status="Succeeded", planId=identifier, safetyRunId=safety_id)
                            events.flush()

                    action_exec_mode = "clone" if (op_mode == "clone" and not expect_present) else ("update" if expect_present else "create")
                    agent_steps = agent_state.get("steps") or []
                    agent_step = agent_steps[idx] if idx < len(agent_steps) and isinstance(agent_steps[idx], dict) else None
                    if action.get("noChange"):
                        applied.append(resource.id)
                        steps[idx].update({"status": "applied", "skipped": True})
                        if agent_step is not None:
                            agent_step["status"] = "skipped"
                        _sync_agent_job(phase="applying", appliedResources=list(applied), completedCount=len(applied))
                        continue
                    if started is None:
                        started = {
                            "schemaVersion": 1, "jobId": job["id"], "scope": self.config.scope,
                            "choice": link["choice"] if link else "apply", "ticket": plan["ticket"],
                            "safetyRunId": safety_id, "startedAt": utc_now(),
                            # Undo keeps the plan it interrupted, so the operator can still move forward again.
                            "forward": (previous["forward"] if previous and link and link["choice"] == "undo"
                                        else {key: value for key, value in plan.items() if key != "recovery"}),
                            "resources": list(ledger.entries.values()),
                        }
                        write_record(self.console.archive, STARTED, started)
                        if link is not None:
                            decide(self.console.archive, link["jobId"], link["choice"], job["id"])
                    ledger.mark_written(resource.id)
                    step_started = time.monotonic()
                    steps[idx]["status"] = "applying"
                    if agent_step is not None:
                        agent_step["status"] = "running"
                        agent_step["startedAt"] = utc_now()
                    _sync_agent_job(
                        phase="applying",
                        targetResourceId=resource.id,
                        currentResourceName=action["name"],
                        currentStepIndex=idx + 1,
                        writeAttempted=True,
                        appliedResources=list(applied),
                    )
                    events.emit("bundle_resource_apply_started", resource_id=resource.id, status="Running",
                                planId=identifier, safetyRunId=safety_id)
                    events.flush()

                    step_proc_exec = self.console.procedure_store.get_procedure(resource.type).get("execution", {})
                    poll_max = int(step_proc_exec.get("pollMaxAttempts") or 480)
                    poll_interval = float(step_proc_exec.get("pollIntervalSeconds") or 5.0)
                    stab_delay = action.get("stabilizationDelaySeconds", step_proc_exec.get("stabilizationDelaySeconds", 0))
                    if isinstance(stab_delay, (int, float)) and stab_delay > 0:
                        time.sleep(min(float(stab_delay), 1.0))

                    attempt = 0
                    while True:
                        if agent_step is not None:
                            agent_step["attempts"] = attempt + 1
                        from_async_prov_failure = False
                        try:
                            flight_recorder.set_context(phase="apply", step=idx + 1)
                            body = restore_body(action["body"], resource.type)
                            self.console.arm.request("PUT", resource.id, action["apiVersion"], body)
                            flight_recorder.set_context(phase="lro-poll", step=idx + 1)
                            current = None
                            for _ in range(poll_max):
                                observed = self.console.observe(resource, action["apiVersion"], target_scope=target_scope)
                                if observed["status"] == "missing":
                                    time.sleep(poll_interval)
                                    continue
                                if observed["status"] != "present":
                                    raise BackupError("Applied bundle state is unconfirmed; inspect current state")
                                current = observed["raw"]
                                state = current.get("properties", {}).get("provisioningState", "Succeeded")
                                if state in {"Failed", "Canceled"}:
                                    from_async_prov_failure = True
                                    err_obj = current.get("properties", {}).get("error") if isinstance(current.get("properties"), dict) else None
                                    p_code = str(err_obj.get("code") or f"Provisioning{state}") if isinstance(err_obj, dict) else f"Provisioning{state}"
                                    p_target = str(err_obj.get("target") or "") if isinstance(err_obj, dict) else ""
                                    p_msg = str(err_obj.get("message") or "") if isinstance(err_obj, dict) else ""
                                    raise ArmHttpError(
                                        409 if state == "Canceled" else 400,
                                        p_code,
                                        target=p_target,
                                        method="PUT",
                                        error_message=p_msg,
                                        api_version=str(action["apiVersion"]),
                                        request_path=resource.id,
                                    )
                                if state == "Succeeded":
                                    break
                                time.sleep(poll_interval)
                            else:
                                raise BackupError("Bundle resource provisioning timeout; inspect actual state")
                            break
                        except ArmHttpError as exc:
                            flight_recorder.set_context(phase="live-probe", step=idx + 1)
                            last_live_sit = self._probe_live_situation(
                                action=action,
                                target_scope=target_scope,
                                applied_ids=applied,
                                shared_dependencies=list(plan.get("sharedDependencies") or []),
                            )
                            compact_sit = {k: v for k, v in last_live_sit.items() if k != "targetLiveBody"}
                            _sync_agent_job(liveSituation=compact_sit)
                            revised = orchestrator.adapt_step_on_error(
                                agent_state=agent_state,
                                step_index=idx + 1,
                                action=action,
                                remaining_actions=plan["actions"][idx + 1 :],
                                exc=exc,
                                attempt=attempt,
                                subscription_id=resource.subscription,
                                mode=action_exec_mode,
                                live_body_fn=_live_body_lookup,
                                live_situation=last_live_sit,
                                omitted_or_kept=dynamic_omitted_or_kept,
                                pending_memories=pending_memories,
                                pending_procedure_patches=pending_procedure_patches,
                                flight_recorder=flight_recorder,
                                job_id=str(job.get("id") or ""),
                            )
                            if revised:
                                attempt += 1
                                if last_live_sit.get("targetStatus") == "present":
                                    expect_present = True
                                    if op_mode != "clone":
                                        action_exec_mode = "update"
                                steps[idx]["revised"] = True
                                _sync_agent_job(phase="adapting-plan")
                                events.emit(
                                    "bundle_plan_adapted",
                                    resource_id=resource.id,
                                    status="Retrying",
                                    planId=identifier,
                                    safetyRunId=safety_id,
                                    planVersion=int(agent_state.get("planVersion", 1)),
                                )
                                events.flush()
                                continue
                            steps[idx]["status"] = "failed"
                            if agent_step is not None:
                                agent_step["status"] = "failed"
                                agent_step["durationMs"] = int((time.monotonic() - step_started) * 1000)
                            _sync_agent_job()
                            if from_async_prov_failure:
                                raise BackupError("Bundle resource provisioning failed; no rollback assumed") from exc
                            raise
                        except Exception:
                            steps[idx]["status"] = "failed"
                            if agent_step is not None:
                                agent_step["status"] = "failed"
                                agent_step["durationMs"] = int((time.monotonic() - step_started) * 1000)
                            _sync_agent_job()
                            raise

                    applied.append(resource.id)
                    steps[idx]["status"] = "applied"
                    if agent_step is not None:
                        agent_step["status"] = "applied"
                        agent_step["durationMs"] = int((time.monotonic() - step_started) * 1000)
                        agent_step.setdefault("feedback", []).append({
                            "at": utc_now(),
                            "attempt": attempt + 1,
                            "httpStatus": 200,
                            "code": "Succeeded",
                            "message": f"ARM PUT 및 provisioningState=Succeeded 확인 ({agent_step['durationMs']}ms)",
                        })
                    _sync_agent_job(
                        phase="applying",
                        appliedResources=list(applied),
                        completedCount=len(applied),
                    )
                    if not expect_present:
                        for child_action in plan["actions"]:
                            c_parent = arm_identity(child_action["resourceId"])[2]
                            if c_parent is not None and c_parent.lower() == resource.id.lower():
                                child = self.console.observe(self.config.resource(child_action["resourceId"], target_scope),
                                                             child_action["apiVersion"], target_scope=target_scope)
                                if child["status"] == "present":
                                    created_by_parent[child_action["resourceId"].lower()] = child["fingerprint"]
                    events.emit("bundle_resource_apply_completed", resource_id=resource.id, status="Succeeded",
                                planId=identifier, safetyRunId=safety_id)
                    events.flush()

                for idx, action in enumerate(plan["actions"]):
                    current_step_idx = idx + 1
                    current_action = action
                    flight_recorder.set_context(phase="post-verify", step=idx + 1)
                    resource = self.config.resource(action["resourceId"], target_scope)
                    steps[idx]["status"] = "verifying"
                    agent_steps = agent_state.get("steps") or []
                    agent_step = agent_steps[idx] if idx < len(agent_steps) and isinstance(agent_steps[idx], dict) else None
                    if agent_step is not None:
                        agent_step["status"] = "verifying"
                    _sync_agent_job(
                        phase="verification",
                        targetResourceId=resource.id,
                        currentResourceName=action["name"],
                    )
                    observed = self.console.observe(resource, action["apiVersion"], target_scope=target_scope)
                    comparison = compare_written(action, observed)
                    api_evolved = action["apiVersion"] != action.get("sourceCaptureApiVersion", action["apiVersion"])
                    only_newer_api_defaults = (
                        api_evolved
                        and bool(comparison.get("diffs"))
                        and all(
                            item.get("beforePresent") is False and item.get("afterPresent") is True
                            for item in comparison["diffs"]
                        )
                    )
                    reapply_allowed = bool(
                        self.console.procedure_store.get_procedure(resource.type)
                        .get("execution", {})
                        .get("reapplyOnPostVerifyDrift", True)
                    )
                    if comparison["status"] != "same" and not only_newer_api_defaults and reapply_allowed:
                        # Attempt one corrective re-apply when initial creation ignored mutable sub-properties
                        try:
                            ledger.mark_written(resource.id)
                            re_body = restore_body(action["body"], resource.type)
                            self.console.arm.request("PUT", resource.id, action["apiVersion"], re_body)
                            observed_re = self.console.observe(resource, action["apiVersion"], target_scope=target_scope)
                            comparison_re = compare_written(action, observed_re)
                            if comparison_re["status"] == "same":
                                observed = observed_re
                                comparison = comparison_re
                                agent_state.setdefault("timeline", []).append({
                                    "at": utc_now(),
                                    "phase": "verification-repaired",
                                    "step": idx + 1,
                                    "title": f"사후 검증 차이 자동 재적용 완료 · {action['name']}",
                                    "detail": "초기 생성 직후 미반영된 속성을 확인하여 추가 PUT으로 형상을 일치시켰습니다.",
                                })
                        except Exception:
                            pass
                    if only_newer_api_defaults:
                        for diff_item in comparison["diffs"]:
                            dynamic_omitted_or_kept.append({
                                "resource": action["name"],
                                "path": str(diff_item.get("path", "")),
                                "change": "kept-current",
                                "reason": f"업그레이드된 Azure API({action['apiVersion']})에서 새로 추가된 기본 속성을 현재 값으로 수용합니다.",
                            })
                    elif comparison["status"] != "same":
                        steps[idx]["status"] = "failed"
                        if agent_step is not None:
                            agent_step["status"] = "failed"
                        job["verification"] = {"resourceId": resource.id, **comparison}
                        _sync_agent_job()
                        detail = ", ".join(item["path"] for item in comparison["diffs"]) or comparison["reason"]
                        raise BackupError(
                            f"{resource.id.rsplit('/', 1)[-1]}: Azure write completed, but post-write "
                            f"verification is {comparison['status']} ({detail}); inspect current state "
                            "and safety backup; failure is not rollback"
                        )
                    verified.append(resource.id)
                    steps[idx]["status"] = "succeeded"
                    if agent_step is not None:
                        agent_step["status"] = "succeeded"
                    _sync_agent_job(verifiedResources=list(verified))
                    events.emit("bundle_resource_verified", resource_id=resource.id, status="Succeeded",
                                planId=identifier, safetyRunId=safety_id)
            except Exception as run_exc:
                if current_action is not None and last_live_sit is None:
                    try:
                        last_live_sit = self._probe_live_situation(
                            action=current_action,
                            target_scope=target_scope,
                            applied_ids=applied,
                            shared_dependencies=list(plan.get("sharedDependencies") or []),
                        )
                    except Exception:
                        last_live_sit = None
                replan_proposal = orchestrator.build_failure_recovery_proposal(
                    agent_state=agent_state,
                    plan=plan,
                    failed_step_index=current_step_idx or 1,
                    failed_action=current_action,
                    exc=run_exc,
                    live_situation=last_live_sit,
                    applied_resources=applied,
                    write_attempted=bool(job.get("writeAttempted")),
                )
                replan_proposal["failedJobId"] = str(job.get("id") or "")
                failure_lesson: JsonObject = {
                    "resourceType": str((current_action or {}).get("resourceType") or "").lower(),
                    "errorCode": str(replan_proposal.get("errorCode") or ""),
                    "httpStatus": int(replan_proposal.get("httpStatus") or 0),
                    "liveSummary": str(replan_proposal.get("liveSummary") or ""),
                    "resolution": str(replan_proposal.get("operatorGuidance") or ""),
                }
                orchestrator.finalize_execution(
                    agent_state=agent_state,
                    mode=op_mode,
                    run_id=safety_id,
                    succeeded=False,
                    pending_memories=pending_memories,
                    pending_procedure_patches=pending_procedure_patches,
                    job_id=str(job.get("id") or ""),
                    failure_lesson=failure_lesson,
                )
                failed_feedback = self.console.feedback_store.persist_execution(
                    recorder=flight_recorder,
                    status="Failed",
                    started_at=job_started_at,
                    safety_run_id=safety_id,
                    procedures_used=list(agent_state.get("proceduresUsed") or []),
                    steps_summary=deepcopy(steps),
                    llm_invoked=bool(agent_state.get("llmInvoked", False)),
                    llm_trigger_reasons=list(agent_state.get("llmTriggerReasons") or []),
                    promoted_procedures=[],
                    final_error=str(run_exc),
                )
                replan_proposal["feedbackManifestBlob"] = failed_feedback["manifestBlob"]
                replan_proposal["apiCallCount"] = failed_feedback["apiCallCount"]
                compact_final_sit = (
                    {k: v for k, v in last_live_sit.items() if k != "targetLiveBody"}
                    if isinstance(last_live_sit, dict)
                    else None
                )
                _sync_agent_job(
                    replanProposal=replan_proposal,
                    feedback=failed_feedback,
                    **({"liveSituation": compact_final_sit} if compact_final_sit else {}),
                )
                if started is not None:
                    self._hold_for_decision(job, started, ledger, replan_proposal, dynamic_omitted_or_kept, target_scope)
                raise

            orchestrator.finalize_execution(
                agent_state=agent_state,
                mode=op_mode,
                run_id=safety_id,
                succeeded=True,
                pending_memories=pending_memories,
                pending_procedure_patches=pending_procedure_patches,
                job_id=str(job.get("id") or ""),
            )
            feedback_meta = self.console.feedback_store.persist_execution(
                recorder=flight_recorder,
                status="Succeeded",
                started_at=job_started_at,
                safety_run_id=safety_id,
                procedures_used=list(agent_state.get("proceduresUsed") or []),
                steps_summary=deepcopy(steps),
                llm_invoked=bool(agent_state.get("llmInvoked", False)),
                llm_trigger_reasons=list(agent_state.get("llmTriggerReasons") or []),
                promoted_procedures=list(agent_state.get("promotedProcedures") or []),
            )
            _sync_agent_job(feedback=feedback_meta)
            if link is not None and started is None:
                decide(self.console.archive, link["jobId"], link["choice"], job["id"])
            events.flush()
            events.emit("bundle_restore_completed", status="Succeeded", resource_id=self.config.scope,
                        resources=len(applied), safetyRunId=safety_id, planId=identifier)
            events.flush()
            pool_action_ids = {
                action["resourceId"].lower()
                for action in plan["actions"]
                if action.get("resourceType") == LB_POOL
            }
            omitted_or_kept = [*dynamic_omitted_or_kept]
            for action in plan["actions"]:
                for adj in action.get("adjustments", []):
                    if adj.get("change") not in {"dropped", "kept-current", "placeholder", "deferred-portal"}:
                        continue
                    apath = str(adj.get("path", ""))
                    if action.get("resourceType") != LB_POOL and apath.startswith("properties.backendAddressPools[name="):
                        pname = apath.split("[name=", 1)[1].split("]", 1)[0]
                        if f"{action['resourceId'].lower()}/backendaddresspools/{pname.lower()}" in pool_action_ids:
                            continue
                    omitted_or_kept.append({"resource": action["name"], **adj})
            root_source_ids = {
                str(rid).lower()
                for rid in plan.get("bundle", {}).get("rootResourceIds", [])
                if isinstance(rid, str)
            }
            primary_ids = [
                action["resourceId"]
                for action in plan["actions"]
                if str(action.get("sourceResourceId", "")).lower() in root_source_ids
            ]
        return {"status": "Succeeded", "planId": identifier, "ticket": plan["ticket"],
                "mode": plan.get("operationMode", plan["mode"]), "resourceIds": applied,
                "primaryResourceIds": primary_ids, "tenantId": getattr(self.console, "tenant_id", ""),
                "safetyRunId": safety_id,
                "omittedOrKept": omitted_or_kept,
                "portalTodos": list(plan.get("portalTodos", [])),
                "agent": deepcopy(agent_state),
                "feedback": feedback_meta,
                **({"recovery": deepcopy(link)} if link else {}),
                "verifiedAt": utc_now(), "sharedResourcesWriteAttempted": False}

    def _hold_for_decision(
        self, job: JsonObject, started: JsonObject, ledger: ChangeLedger, proposal: JsonObject,
        adaptations: list[JsonObject], target_scope: str | None,
    ) -> None:
        """Leave what was written on record, so the operator can continue, undo or keep it later."""
        actions = {str(action["resourceId"]).lower(): action for action in started["forward"]["actions"]}
        for item in adaptations if started["choice"] != "undo" else []:
            action = actions.get(str(item.get("resourceId") or "").lower())
            if action is not None:
                action["adjustments"].append({key: item[key] for key in ("path", "change", "reason") if key in item})
        failed = proposal.get("failedStep") or {}
        try:
            ledger.settle(lambda item: self.console.observe(
                self.config.resource(item["resourceId"], target_scope), item["apiVersion"], target_scope=target_scope,
            ), started["forward"]["actions"])
            outcome: JsonObject = {"recoveryPending": not ledger.unchanged()}
            if outcome["recoveryPending"]:
                write_record(self.console.archive, STOPPED, {
                    **started, "stoppedAt": utc_now(), "resources": list(ledger.entries.values()),
                    "failure": {
                        **{key: failed.get(key) for key in ("step", "name", "resourceId", "resourceType")},
                        **{key: proposal.get(key) for key in ("errorCode", "httpStatus", "errorMessage")},
                    },
                })
        except (BackupError, AzureError, OSError, ValueError) as exc:
            # The original failure matters more; the safety backup still allows a manual restore.
            outcome = {"recoveryError": str(exc) if isinstance(exc, BackupError) else type(exc).__name__}
        with self.console.jobs_lock:
            job.update(outcome)


def json_document(value: bytes) -> JsonObject:
    import json

    return object_value(json.loads(value), "bundle stored document")
