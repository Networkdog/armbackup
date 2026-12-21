"""Storage Account-backed Restore/Clone Plan Vault and Self-Evolving Blueprint Store.

Stores formulated plans and evolutionary topology blueprints strictly as immutable,
versioned JSON blobs under ``console/agent-plans/`` in ``Archive`` (Azure Storage Blob
or LocalArchive) — zero database dependency.

Two storage tiers work together:
1. ``console/agent-plans/cache/<planSignature>/<stamp>-<id>.json``
   Fast-reference cache for exact (resource snapshot + mode + target + options + memory)
   contexts so repeated analyses or review confirmations return in milliseconds without
   redundant LLM round-trips.
2. ``console/agent-plans/blueprints/<blueprintKey>/<gen:04d>-<stamp>-<id>.json``
   Self-evolving plan blueprints indexed by workload topology archetype
   ``(mode, resourceTypes, crossBoundary)``. Every in-flight execution adaptation,
   verified completion, or failure diagnosis evolves the blueprint to generation ``N+1``
   so subsequent restore/clone plans inherit proven API versions, field exclusions,
   immutable-keep rules, stabilization waits, and failure lessons automatically.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from copy import deepcopy
from typing import Any

from armbackup.agent_harness import DATE_GA_API_RE, safe_override_path
from armbackup.clone_scenarios import scenario_fingerprint
from armbackup.contracts import BrowseArchive, JsonObject, digest, encode_json, utc_now

AGENT_PLANS_PREFIX = "console/agent-plans"
PLAN_CACHE_PREFIX = f"{AGENT_PLANS_PREFIX}/cache"
PLAN_BLUEPRINTS_PREFIX = f"{AGENT_PLANS_PREFIX}/blueprints"


def _slugify_types(mode: str, resource_types: list[str], cross_boundary: bool) -> str:
    short_types = sorted({
        rt.strip().lower().split("/")[-1][:24]
        for rt in resource_types
        if isinstance(rt, str) and rt.strip()
    })
    joined = "+".join(short_types[:4]) or "bundle"
    if len(short_types) > 4:
        joined += f"+{len(short_types) - 4}more"
    boundary = "cross" if cross_boundary else "local"
    raw = f"{mode.lower()}__{boundary}__{joined}"
    return re.sub(r"[^a-z0-9_+.-]+", "-", raw)[:80]


def compute_blueprint_key(
    *,
    mode: str,
    resource_types: list[str],
    cross_boundary: bool = False,
    scenario_key: str = "",
) -> tuple[str, str]:
    canonical_types = sorted({
        str(rt).strip().lower()
        for rt in resource_types
        if isinstance(rt, str) and str(rt).strip()
    })
    seed = json.dumps(
        {
            "mode": mode.lower(),
            "resourceTypes": canonical_types,
            "crossBoundary": bool(cross_boundary),
            **({"scenarioKey": scenario_key} if scenario_key else {}),
        },
        sort_keys=True,
    )
    key_hex = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]
    slug = _slugify_types(mode, canonical_types, cross_boundary)
    if scenario_key:
        slug += f"__{scenario_key[:8]}"
    return key_hex, slug


def compute_plan_signature(
    *,
    harness_version: str,
    mode: str,
    actions: list[JsonObject],
    target_scope: str = "",
    memory_fingerprint: str = "",
    failure_context_id: str = "",
) -> str:
    action_items: list[JsonObject] = []
    for act in actions:
        body_sha = ""
        if isinstance(act.get("snapshotSha256"), str) and act["snapshotSha256"]:
            body_sha = str(act["snapshotSha256"])
        elif isinstance(act.get("body"), dict):
            body_sha = digest(encode_json(act["body"]))[:24]
        adj_summary = [
            {
                "path": str(a.get("path") or ""),
                "change": str(a.get("change") or ""),
            }
            for a in (act.get("adjustments") or [])
            if isinstance(a, dict)
        ]
        action_items.append({
            "src": str(act.get("sourceResourceId") or act.get("resourceId") or "").lower(),
            "dst": str(act.get("resourceId") or "").lower(),
            "type": str(act.get("resourceType") or "").lower(),
            "op": str(act.get("operation") or mode).lower(),
            "api": str(act.get("apiVersion") or ""),
            "wasPresent": bool(act.get("wasPresent")),
            "sha": body_sha,
            "adj": adj_summary,
            **({
                "scenarioKey": scenario_fingerprint(act["cloneScenario"]),
                "scenarioBodySha": digest(encode_json(act.get("body") or {})),
            } if act.get("cloneScenario") else {}),
        })
    seed = encode_json({
        "harness": harness_version,
        "mode": mode.lower(),
        "targetScope": target_scope.lower(),
        "memory": memory_fingerprint,
        "failureContext": failure_context_id,
        "actions": action_items,
    })
    return digest(seed)[:32]


def _delete_dot_path(node: Any, segments: list[str]) -> bool:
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
                if rest and _delete_dot_path(item, rest):
                    changed = True
            return changed
        if sel.isdigit() and int(sel) < len(target):
            return _delete_dot_path(target[int(sel)], rest) if rest else False
        if sel.startswith("name="):
            tname = sel[5:].lower()
            for item in target:
                if isinstance(item, dict) and str(item.get("name", "")).lower() == tname and rest:
                    if _delete_dot_path(item, rest):
                        changed = True
            return changed
        return False
    return _delete_dot_path(target, rest)


class PlanKnowledgeStore:
    """Blob-backed fast-reference plan cache and self-evolving blueprint repository."""

    def __init__(self, archive: BrowseArchive) -> None:
        self.archive = archive
        self._mem_snapshots: dict[str, tuple[str, JsonObject]] = {}
        self._mem_blueprints: dict[str, tuple[str, JsonObject]] = {}

    def _safe_names(self, prefix: str, *, limit: int = 200) -> list[str]:
        if not hasattr(self.archive, "names"):
            return []
        try:
            return self.archive.names(prefix, limit=limit)
        except Exception:
            return []

    def _safe_get_json(self, blob_name: str) -> JsonObject | None:
        try:
            raw = json.loads(self.archive.get(blob_name).decode("utf-8"))
            return raw if isinstance(raw, dict) else None
        except Exception:
            return None

    def _safe_put_json(self, blob_name: str, doc: JsonObject) -> bool:
        try:
            self.archive.put(blob_name, encode_json(doc))
            return True
        except Exception:
            return False

    def lookup_cached_plan(
        self,
        signature: str,
        *,
        expected_blueprint_gen: int = 0,
    ) -> tuple[JsonObject | None, str]:
        """Return ``(cached_agent_plan, blob_name)`` if a fresh snapshot exists in Storage Account."""
        if not signature:
            return None, ""
        prefix = f"{PLAN_CACHE_PREFIX}/{signature}"
        names = [n for n in self._safe_names(prefix, limit=30) if n.endswith(".json")]
        if not names:
            return None, ""
        latest_name = names[-1]
        cached_pair = self._mem_snapshots.get(signature)
        if cached_pair is not None and cached_pair[0] == latest_name:
            doc = cached_pair[1]
        else:
            loaded = self._safe_get_json(latest_name)
            if loaded is None:
                return None, ""
            doc = loaded
            self._mem_snapshots[signature] = (latest_name, doc)

        snap_gen = int(doc.get("blueprintGeneration") or 0)
        if expected_blueprint_gen > snap_gen:
            # Blueprint evolved after this snapshot was cached; let caller re-synthesize or upgrade
            return None, ""
        plan_payload = doc.get("agentPlan")
        if not isinstance(plan_payload, dict):
            return None, ""
        return deepcopy(plan_payload), latest_name

    def load_blueprint(self, blueprint_key: str) -> tuple[JsonObject | None, str]:
        """Load the latest generation of a topology blueprint from Storage Account."""
        if not blueprint_key:
            return None, ""
        prefix = f"{PLAN_BLUEPRINTS_PREFIX}/{blueprint_key}"
        names = [n for n in self._safe_names(prefix, limit=100) if n.endswith(".json")]
        if not names:
            return None, ""
        latest_name = names[-1]
        cached_pair = self._mem_blueprints.get(blueprint_key)
        if cached_pair is not None and cached_pair[0] == latest_name:
            return deepcopy(cached_pair[1]), latest_name
        loaded = self._safe_get_json(latest_name)
        if loaded is None:
            return None, ""
        self._mem_blueprints[blueprint_key] = (latest_name, loaded)
        return deepcopy(loaded), latest_name

    def apply_blueprint_to_actions(
        self,
        blueprint: JsonObject | None,
        actions: list[JsonObject],
    ) -> list[JsonObject]:
        """Proactively apply verified evolutionary rules from a stored blueprint onto planned actions."""
        if not isinstance(blueprint, dict):
            return []
        maturity = str(blueprint.get("maturity") or "draft")
        if maturity not in {"verified", "battle-hardened"}:
            return []
        gen = int(blueprint.get("generation") or 1)
        type_rules = blueprint.get("typeRules")
        if not isinstance(type_rules, dict):
            return []

        applied_notes: list[JsonObject] = []
        for act in actions:
            rtype = str(act.get("resourceType") or "").lower()
            rules = type_rules.get(rtype)
            if not isinstance(rules, dict):
                continue
            pref_api = str(rules.get("preferredApiVersion") or "")
            if pref_api and DATE_GA_API_RE.fullmatch(pref_api) and act.get("apiVersion") != pref_api:
                old_api = str(act.get("apiVersion") or "")
                act["apiVersion"] = pref_api
                act.setdefault("adjustments", []).append({
                    "path": "apiVersion",
                    "change": "overridden",
                    "reason": f"Storage Account 진화 계획(세대 v{gen})을 참조해 API 버전을 {old_api} → {pref_api}(으)로 선제 적용합니다.",
                })
                applied_notes.append({
                    "resourceType": rtype,
                    "kind": "apiVersion",
                    "detail": f"{old_api} → {pref_api}",
                })

            drop_fields = rules.get("dropFields")
            body = act.get("body")
            if isinstance(drop_fields, dict) and isinstance(body, dict):
                for fpath, reason in drop_fields.items():
                    if not isinstance(fpath, str) or not safe_override_path(fpath):
                        continue
                    if _delete_dot_path(body, fpath.split(".")):
                        act.setdefault("adjustments", []).append({
                            "path": fpath,
                            "change": "dropped",
                            "reason": str(reason or f"Storage Account 진화 계획(세대 v{gen})에서 검증된 제외 속성입니다."),
                        })
                        applied_notes.append({
                            "resourceType": rtype,
                            "kind": "dropField",
                            "detail": fpath,
                        })

            stab_delay = rules.get("stabilizationDelaySeconds")
            if isinstance(stab_delay, (int, float)) and stab_delay > 0:
                act["stabilizationDelaySeconds"] = min(float(stab_delay), 5.0)
        return applied_notes

    def save_formulated_plan(
        self,
        *,
        signature: str,
        blueprint_key: str,
        slug: str,
        mode: str,
        resource_types: list[str],
        cross_boundary: bool,
        agent_plan: JsonObject,
    ) -> JsonObject:
        """Persist a newly formulated plan snapshot (and seed blueprint v1 if absent) in Storage Account."""
        existing_bp, bp_blob = self.load_blueprint(blueprint_key)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        short_id = uuid.uuid4().hex[:8]

        if existing_bp is None:
            step_guidance: dict[str, JsonObject] = {}
            for st in agent_plan.get("steps") or []:
                if not isinstance(st, dict):
                    continue
                rt = str(st.get("resourceType") or "").lower()
                if rt and rt not in step_guidance:
                    step_guidance[rt] = {
                        "rationale": str(st.get("rationale") or ""),
                        "verification": str(st.get("verification") or ""),
                        "risk": str(st.get("risk") or "low"),
                    }
            bp_doc: JsonObject = {
                "schemaVersion": 1,
                "blueprintKey": blueprint_key,
                "slug": slug,
                "generation": 1,
                "maturity": "draft",
                "mode": mode,
                "resourceTypes": sorted({rt.lower() for rt in resource_types if rt}),
                "crossBoundary": cross_boundary,
                "createdAt": utc_now(),
                "updatedAt": utc_now(),
                "formulatedCount": 1,
                "executionSuccessCount": 0,
                "executionFailureCount": 0,
                "inFlightReplanCount": 0,
                "strategy": str(agent_plan.get("strategy") or ""),
                "typeRules": {},
                "stepGuidance": step_guidance,
                "discoveredOptionsTemplate": [
                    {
                        "path": str(opt.get("path") or ""),
                        "resourceType": next(
                            (
                                str(s.get("resourceType") or "").lower()
                                for s in (agent_plan.get("steps") or [])
                                if isinstance(s, dict)
                                and str(s.get("sourceResourceId") or "").lower() == str(opt.get("resourceId") or "").lower()
                            ),
                            "",
                        ),
                        "title": str(opt.get("title") or ""),
                        "reason": str(opt.get("reason") or ""),
                        "deferredHint": str(opt.get("deferredHint") or ""),
                        "defaultMode": str(opt.get("defaultMode") or "immediate"),
                    }
                    for opt in (agent_plan.get("discoveredOptions") or [])
                    if isinstance(opt, dict) and opt.get("path")
                ][:12],
                "failureLessons": [],
                "lineage": [
                    {
                        "generation": 1,
                        "at": utc_now(),
                        "event": "initial-formulation",
                        "summary": f"초기 {mode} 계획 청사진 생성 ({slug})",
                    }
                ],
            }
            bp_blob = f"{PLAN_BLUEPRINTS_PREFIX}/{blueprint_key}/0001-{stamp}-{short_id}.json"
            if self._safe_put_json(bp_blob, bp_doc):
                self._mem_blueprints[blueprint_key] = (bp_blob, bp_doc)
            existing_bp = bp_doc

        bp_gen = int(existing_bp.get("generation") or 1)
        bp_maturity = str(existing_bp.get("maturity") or "draft")

        snap_blob = ""
        if signature:
            clean_plan = deepcopy(agent_plan)
            clean_plan.pop("planStore", None)
            snap_doc: JsonObject = {
                "schemaVersion": 1,
                "signature": signature,
                "blueprintKey": blueprint_key,
                "blueprintGeneration": bp_gen,
                "blueprintMaturity": bp_maturity,
                "savedAt": utc_now(),
                "mode": mode,
                "agentPlan": clean_plan,
            }
            snap_blob = f"{PLAN_CACHE_PREFIX}/{signature}/{stamp}-{short_id}.json"
            if self._safe_put_json(snap_blob, snap_doc):
                self._mem_snapshots[signature] = (snap_blob, snap_doc)

        return {
            "stored": bool(snap_blob or bp_blob),
            "cacheHit": False,
            "referenceKind": "evolved-blueprint" if bp_gen > 1 or bp_maturity != "draft" else "newly-saved",
            "signature": signature[:16] if signature else "",
            "blueprintKey": blueprint_key,
            "blueprintSlug": slug,
            "blueprintGeneration": bp_gen,
            "blueprintMaturity": bp_maturity,
            "savedBlob": snap_blob or bp_blob,
        }

    def evolve_from_execution(
        self,
        *,
        blueprint_key: str,
        slug: str,
        mode: str,
        resource_types: list[str],
        cross_boundary: bool,
        agent_state: JsonObject,
        succeeded: bool,
        pending_memories: list[JsonObject] | None = None,
        failure_lesson: JsonObject | None = None,
    ) -> JsonObject | None:
        """Evolve the stored blueprint in Storage Account using verified execution or failure diagnostics."""
        if not blueprint_key:
            return None
        current_bp, _ = self.load_blueprint(blueprint_key)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        short_id = uuid.uuid4().hex[:8]

        if current_bp is None:
            current_bp = {
                "schemaVersion": 1,
                "blueprintKey": blueprint_key,
                "slug": slug,
                "generation": 0,
                "maturity": "draft",
                "mode": mode,
                "resourceTypes": sorted({rt.lower() for rt in resource_types if rt}),
                "crossBoundary": cross_boundary,
                "createdAt": utc_now(),
                "formulatedCount": 1,
                "executionSuccessCount": 0,
                "executionFailureCount": 0,
                "inFlightReplanCount": 0,
                "strategy": str(agent_state.get("strategy") or ""),
                "typeRules": {},
                "stepGuidance": {},
                "discoveredOptionsTemplate": [],
                "failureLessons": [],
                "lineage": [],
            }

        steps = [s for s in (agent_state.get("steps") or []) if isinstance(s, dict)]
        verified_step_nums = {
            int(s["step"])
            for s in steps
            if s.get("status") in {"applied", "succeeded"} and isinstance(s.get("step"), int)
        }
        revisions = [r for r in (agent_state.get("revisions") or []) if isinstance(r, dict)]
        type_rules: dict[str, JsonObject] = deepcopy(current_bp.get("typeRules") or {})
        step_guidance: dict[str, JsonObject] = deepcopy(current_bp.get("stepGuidance") or {})
        lessons: list[JsonObject] = list(current_bp.get("failureLessons") or [])
        lineage: list[JsonObject] = list(current_bp.get("lineage") or [])

        rules_changed = False
        for mem in pending_memories or []:
            step_ref = mem.get("_step")
            if step_ref is not None and int(step_ref) not in verified_step_nums:
                continue
            rt = str(mem.get("resourceType") or "").lower()
            if not rt:
                continue
            r_entry = type_rules.setdefault(rt, {"dropFields": {}, "keepLiveFields": {}})
            kind = str(mem.get("kind") or "")
            if kind == "api_version_override":
                ver = str(mem.get("apiVersion") or "")
                if DATE_GA_API_RE.fullmatch(ver) and r_entry.get("preferredApiVersion") != ver:
                    r_entry["preferredApiVersion"] = ver
                    rules_changed = True
            elif kind == "drop_field":
                fp = str(mem.get("fieldPath") or "")
                if fp and safe_override_path(fp) and fp not in r_entry.setdefault("dropFields", {}):
                    r_entry["dropFields"][fp] = str(mem.get("reason") or "")
                    rules_changed = True
            elif kind == "immutable_field":
                fp = str(mem.get("fieldPath") or "")
                if fp and safe_override_path(fp) and fp not in r_entry.setdefault("keepLiveFields", {}):
                    r_entry["keepLiveFields"][fp] = str(mem.get("reason") or "")
                    rules_changed = True

        for rev in revisions:
            rev_step = int(rev.get("step") or 0)
            if rev_step and rev_step in verified_step_nums:
                matched_st = next((s for s in steps if int(s.get("step") or 0) == rev_step), None)
                rt = str((matched_st or {}).get("resourceType") or "").lower()
                if rt and rev.get("kind") == "stabilize-retry":
                    r_entry = type_rules.setdefault(rt, {"dropFields": {}, "keepLiveFields": {}})
                    prev_delay = float(r_entry.get("stabilizationDelaySeconds") or 0.0)
                    if prev_delay < 0.5:
                        r_entry["stabilizationDelaySeconds"] = 0.5
                        rules_changed = True
                lessons.append({
                    "at": str(rev.get("at") or utc_now()),
                    "resourceType": rt,
                    "errorCode": str((rev.get("details") or {}).get("errorCode") or rev.get("kind") or ""),
                    "liveSummary": str((rev.get("details") or {}).get("liveSummary") or ""),
                    "resolution": str(rev.get("summary") or rev.get("reason") or ""),
                    "resolvedInFlight": True,
                })

        if failure_lesson and isinstance(failure_lesson, dict):
            lessons.append({
                "at": utc_now(),
                **failure_lesson,
                "resolvedInFlight": False,
            })

        if succeeded:
            for st in steps:
                rt = str(st.get("resourceType") or "").lower()
                if rt and st.get("status") == "succeeded":
                    step_guidance[rt] = {
                        "rationale": str(st.get("rationale") or ""),
                        "verification": str(st.get("verification") or ""),
                        "risk": str(st.get("risk") or "low"),
                    }

        prev_gen = int(current_bp.get("generation") or 0)
        prev_maturity = str(current_bp.get("maturity") or "draft")
        should_bump_gen = bool(
            prev_gen == 0
            or (succeeded and prev_maturity == "draft")
            or (succeeded and (revisions or rules_changed))
            or failure_lesson is not None
        )
        next_gen = (prev_gen + 1) if should_bump_gen else prev_gen
        if succeeded and (revisions or rules_changed or prev_maturity == "battle-hardened"):
            next_maturity = "battle-hardened"
        elif succeeded:
            next_maturity = "verified"
        else:
            next_maturity = prev_maturity

        event_kind = (
            "evolved-after-replan"
            if (succeeded and revisions)
            else ("verified-clean" if succeeded else "failure-lesson-recorded")
        )
        event_summary = (
            f"실행 중 오류 보정 {len(revisions)}건 검증 성공 → 세대 v{next_gen} 승격"
            if (succeeded and revisions)
            else (
                f"실환경 적용·검증 통과 → 세대 v{next_gen} ({next_maturity})"
                if succeeded
                else f"실행 오류 및 실시간 상태 교훈 기록 → 다음 재수립 시 자동 반영 (세대 v{next_gen})"
            )
        )
        if should_bump_gen:
            lineage.append({
                "generation": next_gen,
                "at": utc_now(),
                "event": event_kind,
                "summary": event_summary,
                "planVersion": int(agent_state.get("planVersion") or 1),
            })

        updated_bp: JsonObject = {
            **current_bp,
            "generation": next_gen,
            "maturity": next_maturity,
            "updatedAt": utc_now(),
            "executionSuccessCount": int(current_bp.get("executionSuccessCount") or 0) + (1 if succeeded else 0),
            "executionFailureCount": int(current_bp.get("executionFailureCount") or 0) + (0 if succeeded else 1),
            "inFlightReplanCount": int(current_bp.get("inFlightReplanCount") or 0) + len(revisions),
            "strategy": str(agent_state.get("strategy") or current_bp.get("strategy") or ""),
            "typeRules": type_rules,
            "stepGuidance": step_guidance,
            "failureLessons": lessons[-12:],
            "lineage": lineage[-15:],
        }

        blob_name = f"{PLAN_BLUEPRINTS_PREFIX}/{blueprint_key}/{next_gen:04d}-{stamp}-{short_id}.json"
        if self._safe_put_json(blob_name, updated_bp):
            self._mem_blueprints[blueprint_key] = (blob_name, updated_bp)
        return {
            "blueprintKey": blueprint_key,
            "slug": slug,
            "generation": next_gen,
            "previousGeneration": prev_gen,
            "evolved": next_gen > prev_gen,
            "maturity": next_maturity,
            "summary": event_summary,
            "blobName": blob_name,
        }

    def summary(self) -> JsonObject:
        """Summarize stored plans and evolved blueprints in Storage Account for UI inspection."""
        cache_blobs = [n for n in self._safe_names(PLAN_CACHE_PREFIX, limit=500) if n.endswith(".json")]
        bp_blobs = [n for n in self._safe_names(PLAN_BLUEPRINTS_PREFIX, limit=500) if n.endswith(".json")]
        latest_by_bp: dict[str, str] = {}
        for name in bp_blobs:
            parts = name.split("/")
            # console/agent-plans/blueprints/<bkey>/<file>.json
            if len(parts) >= 5:
                latest_by_bp[parts[3]] = name

        blueprints: list[JsonObject] = []
        for bkey in latest_by_bp:
            doc, _ = self.load_blueprint(bkey)
            if isinstance(doc, dict):
                blueprints.append({
                    "blueprintKey": bkey,
                    "slug": doc.get("slug", bkey[:12]),
                    "mode": doc.get("mode", ""),
                    "generation": int(doc.get("generation") or 1),
                    "maturity": doc.get("maturity", "draft"),
                    "resourceTypes": doc.get("resourceTypes", []),
                    "executionSuccessCount": int(doc.get("executionSuccessCount") or 0),
                    "inFlightReplanCount": int(doc.get("inFlightReplanCount") or 0),
                    "lessonCount": len(doc.get("failureLessons") or []),
                    "updatedAt": doc.get("updatedAt", ""),
                    "latestSummary": (
                        (doc.get("lineage") or [{}])[-1].get("summary", "")
                        if isinstance(doc.get("lineage"), list) and doc.get("lineage")
                        else ""
                    ),
                })
        blueprints.sort(key=lambda item: str(item.get("updatedAt") or ""), reverse=True)
        verified_cnt = sum(1 for b in blueprints if b["maturity"] in {"verified", "battle-hardened"})
        hardened_cnt = sum(1 for b in blueprints if b["maturity"] == "battle-hardened")
        return {
            "cachedPlanCount": len(cache_blobs),
            "blueprintCount": len(blueprints),
            "verifiedBlueprintCount": verified_cnt,
            "battleHardenedCount": hardened_cnt,
            "recentBlueprints": blueprints[:10],
        }
