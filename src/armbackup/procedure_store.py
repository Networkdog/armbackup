"""Code-decoupled Restore/Clone Procedure Store and Deterministic Runbook Engine.

Procedures live as human-readable Korean Markdown Runbooks containing an executable,
strictly validated ``json armbackup-procedure`` block:

- **Development-time seeds:** ``src/armbackup/procedures/*.md`` shipped with the package.
- **Runtime active & versioned procedures:** ``console/procedures/active/<slug>.md`` and
  ``console/procedures/history/<slug>/v000N-<stamp>-<actor>.md`` in ``BrowseArchive``
  (Azure Storage Blob or LocalArchive — zero database dependency).

Operators can modify procedures via Storage Blob or the Web Console Admin UI without
changing Python code or redeploying. Normal restore/clone planning and execution run
100% deterministically through ``ProcedureEngine`` with **zero LLM calls**; the AI
Evolver Agent only intervenes on unhandled errors or novel API/schema drift and
promotes patches only after verified Azure ``PUT`` + post-write ``GET`` success.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from importlib.resources import files
from typing import Any

from armbackup.agent_harness import DATE_GA_API_RE, safe_override_path
from armbackup.clone_scenarios import validate_clone_scenarios
from armbackup.contracts import ArmHttpError, BackupError, BrowseArchive, JsonObject, utc_now

PROCEDURES_PREFIX = "console/procedures"
PROCEDURES_ACTIVE_PREFIX = f"{PROCEDURES_PREFIX}/active"
PROCEDURES_REVISIONS_PREFIX = f"{PROCEDURES_PREFIX}/revisions"
DEFAULTS_SLUG = "_defaults"

ALLOWED_REMEDIATION_ACTIONS = frozenset({
    "upgrade-to-latest-ga-api",
    "upgrade-to-explicit-api",
    "drop-target-field",
    "drop-paths",
    "keep-live-field",
    "keep-live-or-drop-target",
    "set-field-value",
    "reallocate-subnet-ip",
    "regenerate-clone-dns-label",
    "wait-and-retry",
})

ALLOWED_CUSTOM_OPS = frozenset({
    "set-value",
    "set-if-missing",
    "drop-path",
})

ALLOWED_DEFERRED_STRATEGIES = frozenset({
    "drop",
    "keep-current",
    "placeholder",
})

FORBIDDEN_MUTATION_ROOTS = frozenset({"id", "name", "type"})

_FENCED_PROC_RE = re.compile(
    r"```(?:json\s+armbackup-procedure|armbackup-procedure)\s*\r?\n([\s\S]*?)\r?\n```",
    re.IGNORECASE,
)
_FENCED_JSON_FALLBACK_RE = re.compile(
    r"```json\s*\r?\n([\s\S]*?)\r?\n```",
    re.IGNORECASE,
)
_SAFE_SLUG_RE = re.compile(r"^[a-z0-9_.-]{2,140}$")
_SAFE_SEGMENT_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+)(?:\[(?:(\*)|(\d+)|name=([A-Za-z0-9_.-]+))\])?$")


def resource_type_to_slug(resource_type: str) -> str:
    cleaned = resource_type.strip().lower()
    if cleaned == DEFAULTS_SLUG:
        return DEFAULTS_SLUG
    slug = cleaned.replace("/", "__")
    slug = re.sub(r"[^a-z0-9_.-]+", "-", slug).strip("-")
    if not slug or not _SAFE_SLUG_RE.fullmatch(slug):
        raise BackupError(f"Invalid procedure resource type or slug: {resource_type!r}")
    return slug


def slug_to_resource_type(slug: str) -> str:
    cleaned = slug.strip().lower()
    if cleaned.endswith(".md"):
        cleaned = cleaned[:-3]
    if cleaned == DEFAULTS_SLUG:
        return DEFAULTS_SLUG
    return cleaned.replace("__", "/")


def _is_safe_wildcard_path(path: str) -> bool:
    raw = path.strip()
    if not raw or len(raw) > 220:
        return False
    parts = [p for p in raw.split(".") if p]
    if not parts:
        return False
    root_match = _SAFE_SEGMENT_KEY_RE.fullmatch(parts[0])
    if not root_match or root_match.group(1) in FORBIDDEN_MUTATION_ROOTS:
        return False
    return all(_SAFE_SEGMENT_KEY_RE.fullmatch(part) is not None for part in parts)


def validate_procedure_spec(raw: Any) -> JsonObject:
    if not isinstance(raw, dict):
        raise BackupError("절차 명세 블록은 JSON 객체여야 합니다.")
    proc_id = str(raw.get("procedureId") or raw.get("resourceType") or "").strip().lower()
    if not proc_id:
        raise BackupError("procedureId 또는 resourceType 필드가 필요합니다.")
    res_type = str(raw.get("resourceType") or proc_id).strip().lower()
    if res_type != DEFAULTS_SLUG and "/" not in res_type:
        raise BackupError(f"유효하지 않은 Azure resourceType 형식입니다: {res_type}")
    revision = raw.get("revision", 1)
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        raise BackupError("revision은 1 이상의 정수여야 합니다.")

    # 1. apiPolicy
    raw_api_policy = raw.get("apiPolicy")
    api_policy_in: JsonObject = raw_api_policy if isinstance(raw_api_policy, dict) else {}
    pref_api = str(api_policy_in.get("preferredApiVersion") or "").strip()
    if pref_api and not DATE_GA_API_RE.fullmatch(pref_api):
        raise BackupError(f"preferredApiVersion은 정식(GA) 날짜형(YYYY-MM-DD)이어야 합니다: {pref_api}")
    dep_apis: list[str] = []
    for ver in api_policy_in.get("deprecatedApiVersions") or []:
        if isinstance(ver, str) and re.fullmatch(r"20\d{2}-\d{2}-\d{2}(?:-preview)?", ver.strip()):
            dep_apis.append(ver.strip())
    migrations: list[JsonObject] = []
    for mig in api_policy_in.get("apiMigrations") or []:
        if not isinstance(mig, dict):
            continue
        drop_paths: list[str] = []
        for dp in mig.get("dropPaths") or []:
            if isinstance(dp, str) and _is_safe_wildcard_path(dp):
                drop_paths.append(dp.strip())
            else:
                raise BackupError(f"apiMigrations.dropPaths에 허용되지 않는 경로가 있습니다: {dp!r}")
        rename_paths: dict[str, str] = {}
        raw_renames = mig.get("renamePaths")
        if isinstance(raw_renames, dict):
            for old_p, new_p in raw_renames.items():
                if not (isinstance(old_p, str) and isinstance(new_p, str) and _is_safe_wildcard_path(old_p) and safe_override_path(new_p)):
                    raise BackupError(f"apiMigrations.renamePaths 경로가 유효하지 않습니다: {old_p!r} -> {new_p!r}")
                rename_paths[old_p.strip()] = new_p.strip()
        default_vals: dict[str, Any] = {}
        raw_defs = mig.get("defaultValues")
        if isinstance(raw_defs, dict):
            for def_p, def_v in raw_defs.items():
                if not (isinstance(def_p, str) and safe_override_path(def_p)):
                    raise BackupError(f"apiMigrations.defaultValues 경로가 유효하지 않습니다: {def_p!r}")
                default_vals[def_p.strip()] = deepcopy(def_v)
        migrations.append({
            "whenSourceApiBefore": str(mig.get("whenSourceApiBefore") or "").strip(),
            "whenSourceApis": [
                str(x).strip()
                for x in (mig.get("whenSourceApis") or [])
                if isinstance(x, str) and str(x).strip()
            ],
            "dropPaths": drop_paths,
            "renamePaths": rename_paths,
            "defaultValues": default_vals,
            "reason": str(mig.get("reason") or "API 버전 스키마 마이그레이션 규칙 적용")[:240],
        })

    # 2. relations
    raw_rel = raw.get("relations")
    rel_in: JsonObject = raw_rel if isinstance(raw_rel, dict) else {}
    exposure = str(rel_in.get("exposure") or "top-level").strip()
    if exposure not in {"top-level", "parent-blade"}:
        exposure = "top-level"
    relations: JsonObject = {
        "exposure": exposure,
        "containedTypes": [str(x).strip().lower() for x in (rel_in.get("containedTypes") or []) if isinstance(x, str) and str(x).strip()],
        "exclusiveTypes": [str(x).strip().lower() for x in (rel_in.get("exclusiveTypes") or []) if isinstance(x, str) and str(x).strip()],
        "shareableTypes": [str(x).strip().lower() for x in (rel_in.get("shareableTypes") or []) if isinstance(x, str) and str(x).strip()],
        "sharedInfraTypes": [str(x).strip().lower() for x in (rel_in.get("sharedInfraTypes") or []) if isinstance(x, str) and str(x).strip()],
    }

    # 3. projection
    raw_proj = raw.get("projection")
    proj_in: JsonObject = raw_proj if isinstance(raw_proj, dict) else {}
    strip_paths: list[str] = []
    for sp in proj_in.get("stripPaths") or []:
        if not (isinstance(sp, str) and _is_safe_wildcard_path(sp)):
            raise BackupError(f"projection.stripPaths에 허용되지 않는 경로가 있습니다: {sp!r}")
        strip_paths.append(sp.strip())

    immutable_paths: list[JsonObject] = []
    for imm in proj_in.get("immutablePaths") or []:
        if isinstance(imm, str):
            if not _is_safe_wildcard_path(imm):
                raise BackupError(f"projection.immutablePaths 경로가 유효하지 않습니다: {imm!r}")
            immutable_paths.append({
                "path": imm.strip(),
                "grade": "M2",
                "keepCurrentOnUpdate": True,
                "reason": f"절차 Runbook 규칙에 따라 생성 후 불변 속성({imm.strip()})을 보호합니다.",
            })
        elif isinstance(imm, dict):
            ipath = str(imm.get("path") or "").strip()
            if not _is_safe_wildcard_path(ipath):
                raise BackupError(f"projection.immutablePaths 경로가 유효하지 않습니다: {ipath!r}")
            if ipath.endswith("[*]"):
                raise BackupError(f"projection.immutablePaths에서 목록 전체를 유지하려면 [*]를 빼고 적으세요: {ipath!r}")
            grade = str(imm.get("grade") or "M2").upper()
            if grade not in {"M1", "M2"}:
                grade = "M2"
            immutable_paths.append({
                "path": ipath,
                "grade": grade,
                "keepCurrentOnUpdate": False if grade == "M1" else bool(imm.get("keepCurrentOnUpdate", True)),
                "reason": str(imm.get("reason") or f"생성 후 불변 속성({ipath})입니다.")[:240],
            })

    custom_overrides: list[JsonObject] = []
    for cov in proj_in.get("customOverrides") or []:
        if not isinstance(cov, dict):
            continue
        op = str(cov.get("op") or "set-value").strip()
        if op not in ALLOWED_CUSTOM_OPS:
            raise BackupError(f"허용되지 않는 projection.customOverrides.op 입니다: {op}")
        cpath = str(cov.get("path") or "").strip()
        if not (_is_safe_wildcard_path(cpath) if op == "drop-path" else safe_override_path(cpath)):
            raise BackupError(f"projection.customOverrides 경로가 유효하지 않습니다: {cpath!r}")
        modes = [
            m for m in (cov.get("whenModes") or ["create", "update", "clone"])
            if m in {"create", "update", "clone"}
        ] or ["create", "update", "clone"]
        custom_overrides.append({
            "op": op,
            "path": cpath,
            "whenModes": modes,
            **({"value": deepcopy(cov.get("value"))} if op != "drop-path" else {}),
            "reason": str(cov.get("reason") or f"절차 Runbook 규칙({op})을 적용합니다.")[:240],
        })

    # 4. options
    options_list: list[JsonObject] = []
    for opt in raw.get("options") or []:
        if not isinstance(opt, dict):
            continue
        oid = re.sub(r"[^a-zA-Z0-9_.-]+", "-", str(opt.get("id") or "").strip())[:64]
        opath = str(opt.get("path") or "").strip()
        if not oid or not safe_override_path(opath):
            raise BackupError(f"options 항목의 id 또는 path가 유효하지 않습니다: {opt!r}")
        d_strat = str(opt.get("deferredStrategy") or "drop").strip()
        if d_strat not in ALLOWED_DEFERRED_STRATEGIES:
            raise BackupError(f"허용되지 않는 deferredStrategy 입니다: {d_strat}")
        options_list.append({
            "id": oid,
            "path": opath,
            "title": str(opt.get("title") or opath.rsplit(".", 1)[-1])[:100],
            "whenModes": [m for m in (opt.get("whenModes") or ["clone"]) if m in {"create", "update", "clone"}] or ["clone"],
            "whenPresentOnly": bool(opt.get("whenPresentOnly", True)),
            "suggestedPrefix": str(opt.get("suggestedPrefix") or "").strip()[:32],
            "defaultValue": opt.get("defaultValue"),
            "defaultMode": "defer" if opt.get("defaultMode") == "defer" else "input",
            "deferredStrategy": d_strat,
            "placeholderValue": opt.get("placeholderValue"),
            "reason": str(opt.get("reason") or "복원·복제 절차 Runbook에서 지정한 입력/포털 후속 설정 항목입니다.")[:260],
            "portalGuide": str(opt.get("portalGuide") or "완료 후 Azure 포털에서 해당 속성을 확인·조정합니다.")[:220],
        })

    # 5. execution
    raw_exec = raw.get("execution")
    exec_in: JsonObject = raw_exec if isinstance(raw_exec, dict) else {}
    stab_sec = exec_in.get("stabilizationDelaySeconds", 0)
    if not isinstance(stab_sec, int | float) or isinstance(stab_sec, bool) or not 0 <= float(stab_sec) <= 120:
        raise BackupError("execution.stabilizationDelaySeconds는 0~120 범위여야 합니다.")
    poll_int = exec_in.get("pollIntervalSeconds", 5)
    if not isinstance(poll_int, int | float) or isinstance(poll_int, bool) or not 1 <= float(poll_int) <= 60:
        raise BackupError("execution.pollIntervalSeconds는 1~60 범위여야 합니다.")
    poll_max = exec_in.get("pollMaxAttempts", 480)
    if not isinstance(poll_max, int) or isinstance(poll_max, bool) or not 1 <= poll_max <= 1200:
        raise BackupError("execution.pollMaxAttempts는 1~1200 범위 정수여야 합니다.")
    execution: JsonObject = {
        "stabilizationDelaySeconds": float(stab_sec),
        "pollIntervalSeconds": float(poll_int),
        "pollMaxAttempts": poll_max,
        "reapplyOnPostVerifyDrift": bool(exec_in.get("reapplyOnPostVerifyDrift", True)),
        "rationale": str(exec_in.get("rationale") or "")[:280],
        "preconditions": [str(x)[:180] for x in (exec_in.get("preconditions") or []) if isinstance(x, str) and x.strip()][:6],
        "verification": str(exec_in.get("verification") or "ARM GET 재조회 및 provisioningState=Succeeded 확인")[:220],
    }

    # 6. knownRemediations
    remediations: list[JsonObject] = []
    for rem in raw.get("knownRemediations") or []:
        if not isinstance(rem, dict):
            continue
        rid = re.sub(r"[^a-zA-Z0-9_.-]+", "-", str(rem.get("id") or "").strip())[:80]
        r_act = str(rem.get("action") or "").strip()
        if not rid or r_act not in ALLOWED_REMEDIATION_ACTIONS:
            raise BackupError(f"knownRemediations의 id 또는 action({r_act!r})이 유효하지 않습니다.")
        codes = [str(c).strip() for c in (rem.get("matchErrorCodes") or []) if isinstance(c, str) and str(c).strip()]
        substrs = [str(s).strip() for s in (rem.get("matchMessageContains") or []) if isinstance(s, str) and str(s).strip()]
        if not codes and not substrs:
            raise BackupError(f"knownRemediations({rid})에는 최소 하나의 matchErrorCodes 또는 matchMessageContains가 필요합니다.")
        entry: JsonObject = {
            "id": rid,
            "matchErrorCodes": codes,
            "matchMessageContains": substrs,
            "matchTarget": str(rem.get("matchTarget") or "").strip(),
            "whenModes": [m for m in (rem.get("whenModes") or ["create", "update", "clone"]) if m in {"create", "update", "clone"}],
            "action": r_act,
            "description": str(rem.get("description") or rid)[:240],
        }
        if r_act == "upgrade-to-explicit-api":
            t_api = str(rem.get("targetApiVersion") or "").strip()
            if not DATE_GA_API_RE.fullmatch(t_api):
                raise BackupError(f"upgrade-to-explicit-api에는 정식 날짜형 targetApiVersion이 필요합니다: {t_api!r}")
            entry["targetApiVersion"] = t_api
        elif r_act == "drop-paths":
            dpaths = [str(p).strip() for p in (rem.get("paths") or []) if isinstance(p, str) and _is_safe_wildcard_path(p)]
            if not dpaths:
                raise BackupError(f"drop-paths({rid})에는 최소 1개의 유효한 paths가 필요합니다.")
            entry["paths"] = dpaths
        elif r_act == "set-field-value":
            spath = str(rem.get("path") or "").strip()
            if not safe_override_path(spath):
                raise BackupError(f"set-field-value({rid})의 path가 유효하지 않습니다: {spath!r}")
            entry["path"] = spath
            entry["value"] = deepcopy(rem.get("value"))
        elif r_act == "wait-and-retry":
            wsec = rem.get("waitSeconds", 5)
            entry["waitSeconds"] = float(wsec) if isinstance(wsec, int | float) and 0 <= float(wsec) <= 60 else 5.0
        remediations.append(entry)

    # 7. subresourceProcedures (optional child overrides embedded in parent runbook)
    sub_procs: dict[str, JsonObject] = {}
    raw_subs = raw.get("subresourceProcedures")
    if isinstance(raw_subs, dict):
        for child_type, child_raw in raw_subs.items():
            if isinstance(child_type, str) and isinstance(child_raw, dict):
                merged_child = {
                    **child_raw,
                    "procedureId": child_type.strip().lower(),
                    "resourceType": child_type.strip().lower(),
                    "revision": int(child_raw.get("revision") or revision),
                }
                sub_procs[child_type.strip().lower()] = validate_procedure_spec(merged_child)

    return {
        "schemaVersion": "1.0",
        "procedureId": proc_id,
        "resourceType": res_type,
        "title": str(raw.get("title") or f"{res_type} 복원·복제 절차")[:140],
        "revision": revision,
        "baseSeedRevision": int(raw.get("baseSeedRevision") or revision),
        "updatedBy": str(raw.get("updatedBy") or "seed")[:40],
        "updatedAt": str(raw.get("updatedAt") or ""),
        "apiPolicy": {
            "preferredApiVersion": pref_api,
            "fallbackStrategy": "latest-non-preview-ga",
            "deprecatedApiVersions": list(dict.fromkeys(dep_apis)),
            "apiMigrations": migrations,
        },
        "relations": relations,
        "projection": {
            "stripPaths": list(dict.fromkeys(strip_paths)),
            "immutablePaths": immutable_paths,
            "customOverrides": custom_overrides,
        },
        "options": options_list,
        "cloneScenarios": validate_clone_scenarios(raw.get("cloneScenarios", [])),
        "execution": execution,
        "knownRemediations": remediations,
        **({"subresourceProcedures": sub_procs} if sub_procs else {}),
    }


def parse_procedure_markdown(markdown_text: str) -> JsonObject:
    if not isinstance(markdown_text, str) or not markdown_text.strip():
        raise BackupError("절차 Runbook Markdown 문서가 비어 있습니다.")
    match = _FENCED_PROC_RE.search(markdown_text)
    if match is None:
        json_matches = list(_FENCED_JSON_FALLBACK_RE.finditer(markdown_text))
        if len(json_matches) == 1:
            match = json_matches[0]
        else:
            raise BackupError(
                "Markdown 문서에서 ```json armbackup-procedure ... ``` 구조화 블록을 찾을 수 없습니다."
            )
    raw_json = match.group(1).strip()
    try:
        parsed = json.loads(raw_json)
    except ValueError as exc:
        raise BackupError(f"절차 명세 JSON 구문 오류: {exc}") from exc
    return validate_procedure_spec(parsed)


def render_updated_procedure_markdown(
    base_markdown: str,
    updated_spec: JsonObject,
    *,
    changelog_entry: str = "",
) -> str:
    validated = validate_procedure_spec(updated_spec)
    pretty_json = json.dumps(validated, ensure_ascii=False, indent=2)
    replacement_block = f"```json armbackup-procedure\n{pretty_json}\n```"
    if _FENCED_PROC_RE.search(base_markdown):
        result = _FENCED_PROC_RE.sub(lambda _: replacement_block, base_markdown, count=1)
    elif len(list(_FENCED_JSON_FALLBACK_RE.finditer(base_markdown))) == 1:
        result = _FENCED_JSON_FALLBACK_RE.sub(lambda _: replacement_block, base_markdown, count=1)
    else:
        result = base_markdown.rstrip() + f"\n\n## 실행 절차 명세\n\n{replacement_block}\n"

    if changelog_entry.strip():
        bullet = f"- `v{validated['revision']}` ({validated.get('updatedAt') or utc_now()} · {validated.get('updatedBy', 'system')}): {changelog_entry.strip()}"
        if "## 진화 이력" in result or "## 4. 진화 이력" in result:
            result = result.rstrip() + "\n" + bullet + "\n"
        else:
            result = result.rstrip() + f"\n\n## 진화 이력 (Evolution Changelog)\n\n{bullet}\n"
    return result


def _merge_with_defaults(defaults_spec: JsonObject | None, specific_spec: JsonObject) -> JsonObject:
    if not defaults_spec or specific_spec.get("resourceType") == DEFAULTS_SLUG:
        return deepcopy(specific_spec)
    merged = deepcopy(specific_spec)
    own_scenarios = {item["id"] for item in merged.get("cloneScenarios", [])}
    merged["cloneScenarios"] = [
        *[deepcopy(item) for item in defaults_spec.get("cloneScenarios", []) if item["id"] not in own_scenarios],
        *merged.get("cloneScenarios", []),
    ]
    def_strips = defaults_spec.get("projection", {}).get("stripPaths") or []
    own_strips = merged["projection"]["stripPaths"]
    merged["projection"]["stripPaths"] = list(dict.fromkeys([*def_strips, *own_strips]))

    existing_imm_paths = {item["path"] for item in merged["projection"]["immutablePaths"]}
    merged["projection"]["immutablePaths"] = [
        *[
            deepcopy(item)
            for item in (defaults_spec.get("projection", {}).get("immutablePaths") or [])
            if item.get("path") not in existing_imm_paths
        ],
        *merged["projection"]["immutablePaths"],
    ]

    existing_rem_ids = {item["id"] for item in merged["knownRemediations"]}
    merged["knownRemediations"] = [
        *merged["knownRemediations"],
        *[
            deepcopy(item)
            for item in (defaults_spec.get("knownRemediations") or [])
            if item.get("id") not in existing_rem_ids
        ],
    ]
    return merged


# ---------------------------------------------------------------------------
# Safe Wildcard / Keyed Path Read & Mutation Helpers
# ---------------------------------------------------------------------------


def _walk_delete(node: Any, parts: list[str]) -> bool:
    if not parts:
        return False
    m = _SAFE_SEGMENT_KEY_RE.fullmatch(parts[0])
    if not m or not isinstance(node, dict):
        return False
    field, star, idx_txt, item_name = m.group(1), m.group(2), m.group(3), m.group(4)
    if field not in node:
        return False
    if len(parts) == 1 and star is None and idx_txt is None and item_name is None:
        node.pop(field, None)
        return True
    child = node.get(field)
    if star is not None:
        if not isinstance(child, list):
            return False
        if len(parts) == 1:
            node[field] = []
            return True
        changed = False
        for elem in child:
            if _walk_delete(elem, parts[1:]):
                changed = True
        return changed
    if idx_txt is not None:
        idx = int(idx_txt)
        if not isinstance(child, list) or not (0 <= idx < len(child)):
            return False
        if len(parts) == 1:
            child.pop(idx)
            return True
        return _walk_delete(child[idx], parts[1:])
    if item_name is not None:
        if not isinstance(child, list):
            return False
        target_low = item_name.lower()
        for pos, elem in enumerate(child):
            if isinstance(elem, dict) and str(elem.get("name") or "").lower() == target_low:
                if len(parts) == 1:
                    child.pop(pos)
                    return True
                return _walk_delete(elem, parts[1:])
        return False
    return _walk_delete(child, parts[1:])


def read_path_value(body: JsonObject, path: str) -> tuple[bool, Any]:
    found, value = _locate(body, path)
    return found, deepcopy(value)


def _locate(body: Any, path: str) -> tuple[bool, Any]:
    parts = [p for p in path.strip().split(".") if p]
    cur: Any = body
    for part in parts:
        m = _SAFE_SEGMENT_KEY_RE.fullmatch(part)
        if not m or not isinstance(cur, dict):
            return False, None
        field, star, idx_txt, item_name = m.group(1), m.group(2), m.group(3), m.group(4)
        if field not in cur:
            return False, None
        cur = cur[field]
        if star is not None:
            if not isinstance(cur, list) or not cur:
                return False, None
            cur = cur[0]
        elif idx_txt is not None:
            idx = int(idx_txt)
            if not isinstance(cur, list) or not (0 <= idx < len(cur)):
                return False, None
            cur = cur[idx]
        elif item_name is not None:
            if not isinstance(cur, list):
                return False, None
            t_low = item_name.lower()
            found = next((x for x in cur if isinstance(x, dict) and str(x.get("name") or "").lower() == t_low), None)
            if found is None:
                return False, None
            cur = found
    return True, cur


def _kept_places(body: Any, live: Any, path: str) -> Iterator[tuple[str, Any, Any, str]]:
    """Every place ``path`` means, in the body and in the live resource.

    ``items[*]`` pairs list entries by name, so each entry keeps its own value. An entry that is
    missing on one side has nothing to keep.
    """
    head, wildcard, tail = path.partition("[*].")
    if not wildcard:
        yield path, body, live, path
        return
    sides: list[dict[str, JsonObject]] = []
    for side in (body, live):
        entries = _locate(side, head)[1] or []
        named = {
            str(entry["name"]).lower(): entry
            for entry in (entries if isinstance(entries, list) else [])
            if isinstance(entry, dict) and entry.get("name")
        }
        if not isinstance(entries, list) or len(named) != len(entries):
            raise BackupError(f"{path}: 항목을 이름으로 구분할 수 없는 목록이라 현재 값을 유지할 수 없습니다. 절차 문서의 경로를 확인하세요.")
        sides.append(named)
    for name, entry in sides[0].items():
        if name in sides[1]:
            for place, target, current, rest in _kept_places(entry, sides[1][name], tail):
                yield f"{head}[name={entry['name']}].{place}", target, current, rest


def write_path_value(body: JsonObject, path: str, value: Any) -> bool:
    if not safe_override_path(path):
        return False
    parts = [p for p in path.strip().split(".") if p]
    cur: Any = body
    for idx, part in enumerate(parts):
        m = _SAFE_SEGMENT_KEY_RE.fullmatch(part)
        if not m or not isinstance(cur, dict):
            return False
        field, star, idx_txt, item_name = m.group(1), m.group(2), m.group(3), m.group(4)
        last = idx == len(parts) - 1
        if star is not None:
            entries = cur.get(field)
            rest = ".".join(parts[idx + 1:])
            return isinstance(entries, list) and any([
                isinstance(entry, dict) and write_path_value(entry, rest, value) for entry in entries
            ])
        if idx_txt is None and item_name is None:
            if last:
                cur[field] = deepcopy(value)
                return True
            nxt = cur.get(field)
            if nxt is None:
                nxt = cur[field] = {}
            if not isinstance(nxt, dict):
                return False
            cur = nxt
            continue
        arr = cur.get(field)
        if not isinstance(arr, list):
            return False
        target_elem: Any = None
        if idx_txt is not None:
            pos = int(idx_txt)
            if not (0 <= pos < len(arr)):
                return False
            if last:
                arr[pos] = deepcopy(value)
                return True
            target_elem = arr[pos]
        elif item_name is not None:
            t_low = item_name.lower()
            for pos, elem in enumerate(arr):
                if isinstance(elem, dict) and str(elem.get("name") or "").lower() == t_low:
                    if last:
                        arr[pos] = deepcopy(value)
                        return True
                    target_elem = elem
                    break
        if not isinstance(target_elem, dict):
            return False
        cur = target_elem
    return False


def delete_path_value(body: JsonObject, path: str) -> bool:
    if not _is_safe_wildcard_path(path):
        return False
    parts = [p for p in path.strip().split(".") if p]
    return _walk_delete(body, parts)


# ---------------------------------------------------------------------------
# ProcedureStore (Seed + Storage Blob Overlay + Version History / Rollback)
# ---------------------------------------------------------------------------


_PROCEDURE_SCOPE_CACHE: ContextVar[dict[int, dict[str, list[str]]] | None] = ContextVar(
    "armbackup_procedure_scope_cache",
    default=None,
)
_BUNDLED_SEEDS_LOCK = threading.Lock()
_BUNDLED_SEEDS_CACHE: dict[str, tuple[str, JsonObject]] | None = None
_BUNDLED_MERGED_SEEDS_CACHE: dict[str, JsonObject] = {}


def _load_bundled_seeds() -> dict[str, tuple[str, JsonObject]]:
    global _BUNDLED_SEEDS_CACHE
    with _BUNDLED_SEEDS_LOCK:
        if _BUNDLED_SEEDS_CACHE is not None:
            return _BUNDLED_SEEDS_CACHE
        loaded: dict[str, tuple[str, JsonObject]] = {}
        pkg = files("armbackup.procedures")
        for entry in pkg.iterdir():
            name = entry.name
            if not name.endswith(".md"):
                continue
            slug = name[:-3].lower()
            md_text = entry.read_text(encoding="utf-8")
            spec = parse_procedure_markdown(md_text)
            loaded[slug] = (md_text, spec)
        _BUNDLED_SEEDS_CACHE = loaded
        return loaded


class ProcedureStore:
    """Manages Markdown + structured Runbook procedures across bundled seeds and Blob archive."""

    def __init__(self, archive: BrowseArchive) -> None:
        self.archive = archive
        self._lock = threading.Lock()
        self._active_blob_cache: dict[str, tuple[str, str, JsonObject]] = {}

    @contextmanager
    def read_scope(self) -> Iterator[None]:
        """Cache procedure blob listing across a bounded operation scope."""
        current = _PROCEDURE_SCOPE_CACHE.get()
        if current is not None:
            yield
            return
        token = _PROCEDURE_SCOPE_CACHE.set({})
        try:
            yield
        finally:
            _PROCEDURE_SCOPE_CACHE.reset(token)

    def _invalidate_scope_cache(self) -> None:
        scope_map = _PROCEDURE_SCOPE_CACHE.get()
        if scope_map is not None:
            scope_map.pop(id(self), None)

    def _scan_procedure_blobs(self) -> dict[str, list[str]]:
        """List all procedure blobs once and map each slug to [latest_rev_blob, direct_blob]."""
        scope_map = _PROCEDURE_SCOPE_CACHE.get()
        store_key = id(self)
        if scope_map is not None and store_key in scope_map:
            return scope_map[store_key]

        rev_by_slug: dict[str, list[str]] = {}
        direct_by_slug: dict[str, str] = {}
        active_prefix = PROCEDURES_ACTIVE_PREFIX + "/"
        revisions_prefix = PROCEDURES_REVISIONS_PREFIX + "/"
        try:
            all_blobs = self.archive.names(PROCEDURES_PREFIX, limit=1000)
        except Exception:
            all_blobs = []

        for bname in all_blobs:
            if not bname.endswith(".md"):
                continue
            if bname.startswith(active_prefix):
                slug_key = bname.rsplit("/", 1)[-1][:-3].lower()
                direct_by_slug[slug_key] = bname
            elif bname.startswith(revisions_prefix):
                parts = bname[len(revisions_prefix) :].split("/", 1)
                if len(parts) == 2 and "/" not in parts[1]:
                    slug_key = parts[0].lower()
                    rev_by_slug.setdefault(slug_key, []).append(bname)

        candidates_by_slug: dict[str, list[str]] = {}
        for slug_key in set(rev_by_slug) | set(direct_by_slug):
            revs = sorted(rev_by_slug.get(slug_key) or ())
            latest_rev = revs[-1] if revs else ""
            direct = direct_by_slug.get(slug_key, "")
            cands = [b for b in (latest_rev, direct) if b]
            if cands:
                candidates_by_slug[slug_key] = cands

        if scope_map is not None:
            scope_map[store_key] = candidates_by_slug
        return candidates_by_slug

    def _load_seeds(self) -> dict[str, tuple[str, JsonObject]]:
        return _load_bundled_seeds()

    def _read_active_blob(
        self,
        slug: str,
        *,
        candidates_map: dict[str, list[str]] | None = None,
    ) -> tuple[str, JsonObject, str] | None:
        resolved_map = self._scan_procedure_blobs() if candidates_map is None else candidates_map
        candidates = resolved_map.get(slug) or []
        if not candidates:
            return None

        revisions_prefix = PROCEDURES_REVISIONS_PREFIX + "/"
        best: tuple[int, str, JsonObject, str, str] | None = None
        for cand_blob in candidates:
            cache_key = f"{slug}::{cand_blob}"
            is_immutable_rev = cand_blob.startswith(revisions_prefix)
            try:
                if is_immutable_rev:
                    with self._lock:
                        imm_cached = self._active_blob_cache.get(cache_key)
                    if imm_cached is not None:
                        sha, md_text, cached_spec = imm_cached
                        spec = deepcopy(cached_spec)
                        cand_rev = int(spec.get("revision") or 1)
                        if best is None or cand_rev > best[0]:
                            best = (cand_rev, md_text, spec, cand_blob, sha)
                        continue
                raw_bytes = self.archive.get(cand_blob)
                sha = hashlib.sha256(raw_bytes).hexdigest()[:24]
                with self._lock:
                    cached = self._active_blob_cache.get(cache_key)
                if cached is not None and cached[0] == sha:
                    md_text, spec = cached[1], deepcopy(cached[2])
                else:
                    md_text = raw_bytes.decode("utf-8")
                    spec = parse_procedure_markdown(md_text)
                    with self._lock:
                        self._active_blob_cache[cache_key] = (sha, md_text, deepcopy(spec))
                cand_rev = int(spec.get("revision") or 1)
                if best is None or cand_rev > best[0]:
                    best = (cand_rev, md_text, spec, cand_blob, sha)
            except Exception:
                continue

        if best is None:
            return None
        _, md_text, spec, chosen_blob, _ = best
        return md_text, spec, chosen_blob

    def _defaults_spec(
        self,
        *,
        candidates_map: dict[str, list[str]] | None = None,
    ) -> tuple[JsonObject | None, bool]:
        active = self._read_active_blob(DEFAULTS_SLUG, candidates_map=candidates_map)
        if active is not None:
            return active[1], True
        seeds = self._load_seeds()
        if DEFAULTS_SLUG in seeds:
            return seeds[DEFAULTS_SLUG][1], False
        return None, False

    def get_procedure(self, resource_type: str) -> JsonObject:
        """Resolve effective merged ProcedureSpec for any Azure resourceType."""
        rtype = resource_type.strip().lower()
        candidates_map = self._scan_procedure_blobs()
        defaults, defaults_customized = self._defaults_spec(candidates_map=candidates_map)
        slug = resource_type_to_slug(rtype)
        seeds = self._load_seeds()

        active = self._read_active_blob(slug, candidates_map=candidates_map)
        if active is not None:
            _, active_spec, _ = active
            seed_pair = seeds.get(slug)
            if seed_pair is not None:
                active_spec = self._merge_seed_updates(seed_pair[1], active_spec)
            return _merge_with_defaults(defaults, active_spec)

        if slug in seeds:
            if not defaults_customized:
                with _BUNDLED_SEEDS_LOCK:
                    cached_seed = _BUNDLED_MERGED_SEEDS_CACHE.get(slug)
                if cached_seed is not None:
                    return deepcopy(cached_seed)
                merged_seed = _merge_with_defaults(defaults, seeds[slug][1])
                with _BUNDLED_SEEDS_LOCK:
                    _BUNDLED_MERGED_SEEDS_CACHE[slug] = deepcopy(merged_seed)
                return merged_seed
            return _merge_with_defaults(defaults, seeds[slug][1])

        # Check parent runbook's subresourceProcedures for contained child types
        if "/" in rtype:
            parts = rtype.split("/")
            if len(parts) >= 3:
                parent_type = f"{parts[0]}/{parts[1]}"
                parent_slug = resource_type_to_slug(parent_type)
                parent_active = self._read_active_blob(parent_slug, candidates_map=candidates_map)
                parent_spec = parent_active[1] if parent_active is not None else (seeds.get(parent_slug, ("", {}))[1])
                sub_map = parent_spec.get("subresourceProcedures") if isinstance(parent_spec, dict) else None
                if isinstance(sub_map, dict) and rtype in sub_map:
                    return _merge_with_defaults(defaults, sub_map[rtype])

        # Fallback synthesized procedure for a newly encountered resource type
        synthesized = validate_procedure_spec({
            "procedureId": rtype,
            "resourceType": rtype,
            "title": f"{rtype} 기본 복원·복제 절차",
            "revision": 1,
            "updatedBy": "synthesized-default",
            "apiPolicy": {"preferredApiVersion": ""},
            "relations": {"exposure": "top-level"},
            "projection": {},
            "options": [],
            "execution": {},
            "knownRemediations": [],
        })
        return _merge_with_defaults(defaults, synthesized)

    def has_explicit_procedure(self, resource_type: str) -> bool:
        rtype = resource_type.strip().lower()
        slug = resource_type_to_slug(rtype)
        seeds = self._load_seeds()
        if slug in seeds:
            return True
        candidates_map = self._scan_procedure_blobs()
        if self._read_active_blob(slug, candidates_map=candidates_map) is not None:
            return True
        parts = rtype.split("/")
        if len(parts) >= 3:
            parent_slug = resource_type_to_slug(f"{parts[0]}/{parts[1]}")
            parent_active = self._read_active_blob(parent_slug, candidates_map=candidates_map)
            parent_spec = parent_active[1] if parent_active is not None else (seeds.get(parent_slug, ("", {}))[1])
            sub_map = parent_spec.get("subresourceProcedures") if isinstance(parent_spec, dict) else None
            if isinstance(sub_map, dict) and rtype in sub_map:
                return True
        return False

    @staticmethod
    def _merge_seed_updates(seed_spec: JsonObject, active_spec: JsonObject) -> JsonObject:
        """Preserve runtime operator/AI evolutions while inheriting newly shipped seed defaults."""
        merged = deepcopy(active_spec)
        seed_rev = int(seed_spec.get("revision") or 1)
        base_rev = int(active_spec.get("baseSeedRevision") or 1)
        if seed_rev <= base_rev:
            return merged
        existing_rem = {r["id"] for r in merged.get("knownRemediations") or []}
        for s_rem in seed_spec.get("knownRemediations") or []:
            if s_rem["id"] not in existing_rem:
                merged["knownRemediations"].append(deepcopy(s_rem))
        existing_strips = set(merged.get("projection", {}).get("stripPaths") or [])
        for sp in seed_spec.get("projection", {}).get("stripPaths") or []:
            if sp not in existing_strips:
                merged["projection"]["stripPaths"].append(sp)
        return merged

    def preferred_api_version(self, resource_type: str) -> str:
        spec = self.get_procedure(resource_type)
        return str(spec.get("apiPolicy", {}).get("preferredApiVersion") or "")

    def compiled_active_rules(self) -> JsonObject:
        """Compile active procedure overrides (API versions & strip paths) for global projection context."""
        candidates_map = self._scan_procedure_blobs()
        if not candidates_map:
            return {"apiVersions": {}, "dropPaths": {}}
        seeds = self._load_seeds()
        defaults, _ = self._defaults_spec(candidates_map=candidates_map)
        api_versions: dict[str, str] = {}
        drop_paths: dict[str, dict[str, str]] = {}
        for slug in sorted(candidates_map):
            if slug == DEFAULTS_SLUG:
                continue
            rtype = slug_to_resource_type(slug)
            active = self._read_active_blob(slug, candidates_map=candidates_map)
            if active is None:
                continue
            _, active_spec, _ = active
            seed_pair = seeds.get(slug)
            if seed_pair is not None:
                active_spec = self._merge_seed_updates(seed_pair[1], active_spec)
            spec = _merge_with_defaults(defaults, active_spec)
            is_customized = str(spec.get("updatedBy") or "seed") != "seed"
            pref_api = str(spec.get("apiPolicy", {}).get("preferredApiVersion") or "")
            if pref_api and is_customized:
                api_versions[rtype] = pref_api
            strips = spec.get("projection", {}).get("stripPaths") or []
            if strips and is_customized:
                drop_paths[rtype] = {
                    p: f"절차 Runbook({spec['title']} v{spec['revision']}) stripPaths 규칙"
                    for p in strips
                }
            for sub_type, sub_spec in (spec.get("subresourceProcedures") or {}).items():
                s_api = str(sub_spec.get("apiPolicy", {}).get("preferredApiVersion") or "")
                if s_api and is_customized:
                    api_versions[sub_type] = s_api
                s_strips = sub_spec.get("projection", {}).get("stripPaths") or []
                if s_strips and is_customized:
                    drop_paths[sub_type] = {
                        p: f"절차 Runbook({sub_spec['title']} v{sub_spec['revision']}) stripPaths 규칙"
                        for p in s_strips
                    }
        return {"apiVersions": api_versions, "dropPaths": drop_paths}

    def list_procedures(self) -> list[JsonObject]:
        seeds = self._load_seeds()
        active_slugs: set[str] = set()
        history_counts: dict[str, int] = {}
        candidates_map: dict[str, list[str]] = {}
        rev_by_slug: dict[str, list[str]] = {}
        direct_by_slug: dict[str, str] = {}
        try:
            for bname in self.archive.names(PROCEDURES_PREFIX, limit=1000):
                if bname.startswith(PROCEDURES_ACTIVE_PREFIX + "/") and bname.endswith(".md"):
                    s_key = bname.rsplit("/", 1)[-1][:-3].lower()
                    active_slugs.add(s_key)
                    direct_by_slug[s_key] = bname
                elif bname.startswith(PROCEDURES_REVISIONS_PREFIX + "/") and bname.endswith(".md"):
                    parts = bname[len(PROCEDURES_REVISIONS_PREFIX) + 1 :].split("/", 1)
                    if len(parts) == 2 and "/" not in parts[1]:
                        s_key = parts[0].lower()
                        active_slugs.add(s_key)
                        rev_by_slug.setdefault(s_key, []).append(bname)
                        history_counts[s_key] = history_counts.get(s_key, 0) + 1
        except Exception:
            pass

        for s_key in active_slugs:
            revs = sorted(rev_by_slug.get(s_key) or ())
            cands = [b for b in (revs[-1] if revs else "", direct_by_slug.get(s_key, "")) if b]
            if cands:
                candidates_map[s_key] = cands

        all_slugs = sorted(
            set(seeds.keys()) | active_slugs,
            key=lambda s: (0 if s == DEFAULTS_SLUG else 1, s),
        )
        items: list[JsonObject] = []
        for slug in all_slugs:
            active_info = self._read_active_blob(slug, candidates_map=candidates_map) if slug in active_slugs else None
            if active_info is not None:
                _, spec, _ = active_info
                upd_by = str(spec.get("updatedBy") or "")
                source = "seed" if upd_by == "seed" else ("ai-evolved" if upd_by == "ai-agent" else "operator")
                is_custom = upd_by != "seed"
            elif slug in seeds:
                _, spec = seeds[slug]
                source = "seed"
                is_custom = False
            else:
                continue
            items.append({
                "slug": slug,
                "resourceType": spec["resourceType"],
                "title": spec["title"],
                "revision": spec["revision"],
                "source": source,
                "updatedBy": spec.get("updatedBy", "seed"),
                "updatedAt": spec.get("updatedAt", ""),
                "preferredApiVersion": spec.get("apiPolicy", {}).get("preferredApiVersion", ""),
                "stripPathCount": len(spec.get("projection", {}).get("stripPaths") or []),
                "immutableCount": len(spec.get("projection", {}).get("immutablePaths") or []),
                "remediationCount": len(spec.get("knownRemediations") or []),
                "optionCount": len(spec.get("options") or []),
                "historyCount": history_counts.get(slug, 0),
                "hasSeed": slug in seeds,
                "customized": is_custom,
            })
        return items

    def get_procedure_detail(self, slug_or_type: str) -> JsonObject:
        raw_key = slug_or_type.strip().lower()
        if raw_key.endswith(".md"):
            raw_key = raw_key[:-3]
        slug = raw_key if ("__" in raw_key or raw_key == DEFAULTS_SLUG or "/" not in raw_key) else resource_type_to_slug(raw_key)
        if not _SAFE_SLUG_RE.fullmatch(slug):
            raise BackupError("유효하지 않은 절차 문서 식별자입니다.")
        seeds = self._load_seeds()
        active_info = self._read_active_blob(slug)
        if active_info is None and slug not in seeds:
            raise BackupError(f"절차 문서를 찾을 수 없습니다: {slug}")

        seed_md = seeds[slug][0] if slug in seeds else ""
        if active_info is not None:
            md_text, spec, blob_name = active_info
            upd_by = str(spec.get("updatedBy") or "")
            source = "seed" if upd_by == "seed" else ("ai-evolved" if upd_by == "ai-agent" else "operator")
        else:
            md_text = seeds[slug][0]
            spec = deepcopy(seeds[slug][1])
            blob_name = ""
            source = "seed"

        history_items: list[JsonObject] = []
        rev_prefix = f"{PROCEDURES_REVISIONS_PREFIX}/{slug}"
        try:
            r_names = sorted(self.archive.names(rev_prefix, limit=100), reverse=True)
            for r_blob in r_names[:30]:
                if not r_blob.endswith(".md"):
                    continue
                fname = r_blob.rsplit("/", 1)[-1][:-3]
                parts = fname.split("-", 3)
                rev_label = parts[0] if parts else fname
                stamp = parts[1] if len(parts) > 1 else ""
                actor = parts[3] if len(parts) > 3 else (parts[2] if len(parts) > 2 else "")
                history_items.append({
                    "blobName": r_blob,
                    "versionLabel": rev_label,
                    "timestamp": stamp,
                    "actor": actor,
                    "isCurrent": r_blob == blob_name,
                })
        except Exception:
            pass

        return {
            "slug": slug,
            "resourceType": spec["resourceType"],
            "title": spec["title"],
            "revision": spec["revision"],
            "source": source,
            "blobName": blob_name,
            "hasSeed": slug in seeds,
            "markdown": md_text,
            "seedMarkdown": seed_md,
            "spec": spec,
            "history": history_items,
        }

    @staticmethod
    def validate_markdown(markdown_text: str) -> JsonObject:
        spec = parse_procedure_markdown(markdown_text)
        return {
            "valid": True,
            "procedureId": spec["procedureId"],
            "resourceType": spec["resourceType"],
            "title": spec["title"],
            "revision": spec["revision"],
            "preferredApiVersion": spec["apiPolicy"]["preferredApiVersion"],
            "remediationCount": len(spec["knownRemediations"]),
            "stripPathCount": len(spec["projection"]["stripPaths"]),
            "immutableCount": len(spec["projection"]["immutablePaths"]),
            "optionCount": len(spec["options"]),
        }

    def _write_immutable_revision(self, slug: str, markdown_text: str, spec: JsonObject) -> str:
        rev = int(spec.get("revision") or 1)
        actor = re.sub(r"[^a-z0-9_-]+", "", str(spec.get("updatedBy") or "operator").lower())[:24] or "operator"
        stamp = utc_now().replace("-", "").replace(":", "").replace(".", "")
        uid = uuid.uuid4().hex[:8]
        # Seed baseline snapshot if this is the first customization on top of a seed
        seeds = self._load_seeds()
        rev_prefix = f"{PROCEDURES_REVISIONS_PREFIX}/{slug}"
        existing_revs = []
        try:
            existing_revs = [n for n in self.archive.names(rev_prefix, limit=5) if n.endswith(".md")]
        except Exception:
            existing_revs = []
        if not existing_revs and slug in seeds:
            seed_md, seed_spec = seeds[slug]
            s_rev = int(seed_spec.get("revision") or 1)
            seed_blob = f"{PROCEDURES_REVISIONS_PREFIX}/{slug}/r{s_rev:04d}-00000000T000000000Z-seed0000-seed.md"
            try:
                self.archive.put(seed_blob, seed_md.encode("utf-8"))
            except Exception:
                pass

        rev_blob = f"{PROCEDURES_REVISIONS_PREFIX}/{slug}/r{rev:04d}-{stamp}-{uid}-{actor}.md"
        raw_bytes = markdown_text.encode("utf-8")
        self.archive.put(rev_blob, raw_bytes)
        sha = hashlib.sha256(raw_bytes).hexdigest()[:24]
        with self._lock:
            self._active_blob_cache[f"{slug}::{rev_blob}"] = (sha, markdown_text, deepcopy(spec))
        self._invalidate_scope_cache()
        return rev_blob

    def save_operator_markdown(
        self,
        slug_or_type: str,
        markdown_text: str,
        *,
        summary: str = "운영자가 웹 콘솔에서 절차 Runbook을 수정했습니다.",
    ) -> JsonObject:
        spec = parse_procedure_markdown(markdown_text)
        raw_key = slug_or_type.strip().lower()
        expected_slug = raw_key if ("__" in raw_key or raw_key == DEFAULTS_SLUG or "/" not in raw_key) else resource_type_to_slug(raw_key)
        actual_slug = DEFAULTS_SLUG if spec["resourceType"] == DEFAULTS_SLUG else resource_type_to_slug(spec["resourceType"])
        if expected_slug and expected_slug != actual_slug:
            raise BackupError(
                f"선택한 대상({expected_slug})과 문서 내 resourceType({spec['resourceType']})이 일치하지 않습니다."
            )

        current_detail = None
        try:
            current_detail = self.get_procedure_detail(actual_slug)
        except BackupError:
            current_detail = None
        prev_rev = int(current_detail["revision"]) if current_detail else 0
        next_rev = max(int(spec["revision"]), prev_rev + 1)
        now = utc_now()
        spec["revision"] = next_rev
        spec["updatedBy"] = "operator"
        spec["updatedAt"] = now

        final_md = render_updated_procedure_markdown(
            markdown_text,
            spec,
            changelog_entry=summary[:240],
        )
        self._write_immutable_revision(actual_slug, final_md, spec)
        return self.get_procedure_detail(actual_slug)

    def rollback_procedure(
        self,
        slug_or_type: str,
        *,
        target_history_blob: str = "",
        reset_to_seed: bool = False,
    ) -> JsonObject:
        detail = self.get_procedure_detail(slug_or_type)
        slug = str(detail["slug"])
        seeds = self._load_seeds()
        next_rev = int(detail["revision"]) + 1

        if reset_to_seed:
            if slug not in seeds:
                raise BackupError(f"{slug} 절차 문서에는 초기 내장 Seed가 없습니다.")
            seed_md, seed_spec = seeds[slug]
            restored_spec = deepcopy(seed_spec)
            restored_spec["revision"] = next_rev
            restored_spec["updatedBy"] = "seed"
            restored_spec["updatedAt"] = utc_now()
            restored_md = render_updated_procedure_markdown(
                seed_md, restored_spec, changelog_entry="초기 내장 Seed 절차로 복원",
            )
            self._write_immutable_revision(slug, restored_md, restored_spec)
            return self.get_procedure_detail(slug)

        expected_prefix = f"{PROCEDURES_REVISIONS_PREFIX}/{slug}/"
        if not target_history_blob.startswith(expected_prefix) or not target_history_blob.endswith(".md"):
            raise BackupError("유효하지 않은 버전 이력 경로입니다.")
        hist_md = self.archive.get(target_history_blob).decode("utf-8")
        hist_spec = parse_procedure_markdown(hist_md)
        hist_spec["revision"] = next_rev
        hist_spec["updatedBy"] = "operator-rollback"
        hist_spec["updatedAt"] = utc_now()
        final_md = render_updated_procedure_markdown(
            hist_md,
            hist_spec,
            changelog_entry=f"이전 이력({target_history_blob.rsplit('/', 1)[-1]})으로부터 롤백 복원",
        )
        self._write_immutable_revision(slug, final_md, hist_spec)
        return self.get_procedure_detail(slug)

    def promote_evolved_patch(
        self,
        resource_type: str,
        patch: JsonObject,
        *,
        job_id: str = "",
        error_code: str = "",
        reason: str = "",
    ) -> JsonObject | None:
        """Apply a verified AI evolution patch to the resource's Markdown Runbook and promote to active."""
        rtype = resource_type.strip().lower()
        if not rtype or rtype == DEFAULTS_SLUG:
            return None
        slug = resource_type_to_slug(rtype)
        seeds = self._load_seeds()
        active_info = self._read_active_blob(slug)
        if active_info is not None:
            base_md, spec, _ = active_info
            spec = deepcopy(spec)
        elif slug in seeds:
            base_md, seed_spec = seeds[slug]
            spec = deepcopy(seed_spec)
        else:
            spec = validate_procedure_spec({
                "procedureId": rtype,
                "resourceType": rtype,
                "title": f"{rtype} 복원·복제 절차",
                "revision": 1,
                "updatedBy": "ai-agent",
            })
            base_md = f"# {spec['title']}\n\n## 실행 절차 명세\n\n```json armbackup-procedure\n{json.dumps(spec, ensure_ascii=False, indent=2)}\n```\n"

        changed_notes: list[str] = []

        # 1. Preferred API version upgrade + deprecation tracking
        new_api = str(patch.get("preferredApiVersion") or "").strip()
        if new_api and DATE_GA_API_RE.fullmatch(new_api):
            old_api = str(spec["apiPolicy"].get("preferredApiVersion") or "")
            if new_api != old_api:
                if old_api and old_api not in spec["apiPolicy"]["deprecatedApiVersions"]:
                    spec["apiPolicy"]["deprecatedApiVersions"].append(old_api)
                spec["apiPolicy"]["preferredApiVersion"] = new_api
                changed_notes.append(f"preferredApiVersion {old_api or 'default'} → {new_api}")
        for dep_v in patch.get("deprecatedApiVersions") or []:
            if isinstance(dep_v, str) and dep_v not in spec["apiPolicy"]["deprecatedApiVersions"]:
                spec["apiPolicy"]["deprecatedApiVersions"].append(dep_v)

        # 2. Strip paths (read-only / rejected fields)
        for sp in patch.get("addStripPaths") or []:
            if isinstance(sp, str) and _is_safe_wildcard_path(sp) and sp not in spec["projection"]["stripPaths"]:
                spec["projection"]["stripPaths"].append(sp)
                changed_notes.append(f"stripPaths 추가({sp})")

        # 3. Immutable paths (keep live value on update)
        existing_imm = {item["path"] for item in spec["projection"]["immutablePaths"]}
        for imm_item in patch.get("addImmutablePaths") or []:
            ipath = imm_item.get("path") if isinstance(imm_item, dict) else imm_item
            ireason = imm_item.get("reason") if isinstance(imm_item, dict) else reason
            if isinstance(ipath, str) and _is_safe_wildcard_path(ipath) and ipath not in existing_imm:
                spec["projection"]["immutablePaths"].append({
                    "path": ipath,
                    "grade": "M2",
                    "keepCurrentOnUpdate": True,
                    "reason": str(ireason or f"실행 검증으로 확인된 불변 속성({ipath})")[:240],
                })
                existing_imm.add(ipath)
                changed_notes.append(f"immutablePaths 추가({ipath})")

        # 4. API Migration rule
        add_mig = patch.get("addApiMigration")
        if isinstance(add_mig, dict):
            spec["apiPolicy"]["apiMigrations"].append(add_mig)
            changed_notes.append("apiMigrations 규칙 추가")

        # 5. Known Remediation rule
        add_rem = patch.get("addKnownRemediation")
        if isinstance(add_rem, dict) and isinstance(add_rem.get("id"), str):
            existing_rem_ids = {r["id"] for r in spec["knownRemediations"]}
            if add_rem["id"] not in existing_rem_ids:
                spec["knownRemediations"].append(add_rem)
                changed_notes.append(f"knownRemediations 추가({add_rem['id']})")

        # 6. Discovered Option rule
        for add_opt in patch.get("addOptions") or []:
            if isinstance(add_opt, dict) and isinstance(add_opt.get("id"), str) and safe_override_path(str(add_opt.get("path") or "")):
                existing_opt_ids = {o["id"] for o in spec["options"]}
                existing_opt_paths = {o["path"] for o in spec["options"]}
                if add_opt["id"] not in existing_opt_ids and add_opt["path"] not in existing_opt_paths:
                    spec["options"].append(add_opt)
                    changed_notes.append(f"options 추가({add_opt['path']})")

        # 7. Stabilization delay
        stab = patch.get("stabilizationDelaySeconds")
        if isinstance(stab, int | float) and not isinstance(stab, bool) and 0 < float(stab) <= 60:
            cur_stab = float(spec["execution"].get("stabilizationDelaySeconds") or 0)
            if float(stab) > cur_stab:
                spec["execution"]["stabilizationDelaySeconds"] = float(stab)
                changed_notes.append(f"안정화 대기 {stab}s 반영")

        if not changed_notes:
            return None

        prev_rev = int(spec.get("revision") or 1)
        spec["revision"] = prev_rev + 1
        spec["updatedBy"] = "ai-agent"
        spec["updatedAt"] = utc_now()
        validated = validate_procedure_spec(spec)

        log_parts = [
            f"[자동 검증 승격{f' · 작업 {job_id[:8]}' if job_id else ''}{f' · {error_code}' if error_code else ''}]",
            ", ".join(changed_notes),
        ]
        if reason:
            log_parts.append(f"— {reason[:160]}")
        final_md = render_updated_procedure_markdown(
            base_md,
            validated,
            changelog_entry=" ".join(log_parts),
        )
        rev_blob = self._write_immutable_revision(slug, final_md, validated)
        return {
            "slug": slug,
            "resourceType": rtype,
            "fromRevision": prev_rev,
            "toRevision": validated["revision"],
            "changes": changed_notes,
            "blobName": rev_blob,
        }


# ---------------------------------------------------------------------------
# Deterministic Zero-LLM Procedure Engine
# ---------------------------------------------------------------------------


class ProcedureEngine:
    """Executes declarative Markdown Runbook specifications with zero LLM dependency."""

    def __init__(self, store: ProcedureStore) -> None:
        self.store = store

    def resolve_api_version(
        self,
        *,
        resource_type: str,
        capture_api: str,
        configured_api: str,
        explicit_api_configured: bool,
        api_resolver: Any = None,
        subscription_id: str = "",
    ) -> tuple[str, list[JsonObject]]:
        """API Version-Aware resolver: reconciles snapshot captureApiVersion with active GA policy."""
        spec = self.store.get_procedure(resource_type)
        policy = spec["apiPolicy"]
        pref_api = str(policy.get("preferredApiVersion") or configured_api or "").strip()
        deprecated = set(policy.get("deprecatedApiVersions") or [])
        adjustments: list[JsonObject] = []

        # Check live Azure provider supported GA versions when capture_api is deprecated or customized
        chosen_api = capture_api or pref_api or configured_api
        if capture_api in deprecated and pref_api and pref_api not in deprecated:
            chosen_api = pref_api
            adjustments.append({
                "path": "apiVersion",
                "change": "overridden",
                "reason": (
                    f"절차 Runbook({spec['title']} v{spec['revision']})에 따라 폐기된 API 버전({capture_api})을 "
                    f"검증된 정식(GA) 버전({chosen_api})으로 자동 전환합니다."
                ),
            })
        elif spec.get("updatedBy") in {"operator", "ai-agent", "operator-rollback"} and pref_api and pref_api != capture_api and not explicit_api_configured:
            # An operator or verified AI evolution explicitly updated preferredApiVersion in the Runbook!
            chosen_api = pref_api
            adjustments.append({
                "path": "apiVersion",
                "change": "overridden",
                "reason": (
                    f"절차 Runbook({spec['title']} v{spec['revision']})의 활성 API 정책에 따라 "
                    f"API 버전을 {capture_api or 'default'} → {chosen_api}(으)로 적용합니다."
                ),
            })

        if api_resolver is not None and subscription_id and chosen_api in deprecated:
            resolved = api_resolver.resolve_latest(subscription_id, resource_type, exclude={chosen_api, *deprecated})
            if resolved and DATE_GA_API_RE.fullmatch(resolved):
                prev = chosen_api
                chosen_api = resolved
                adjustments.append({
                    "path": "apiVersion",
                    "change": "overridden",
                    "reason": f"프로바이더 실시간 지원 목록을 조회하여 폐기 API({prev})를 최신 GA({chosen_api})로 승격합니다.",
                })
        return chosen_api, adjustments

    def apply_projection_and_migrations(
        self,
        *,
        resource_type: str,
        body: JsonObject,
        mode: str,
        capture_api: str,
        target_api: str,
        live_body: JsonObject | None = None,
        immutable_policy: str = "keep-current",
        user_overridden_paths: set[str] | None = None,
    ) -> tuple[list[JsonObject], list[str]]:
        """Mutate ``body`` in-place according to the Runbook's apiMigrations, stripPaths, customOverrides, and immutablePaths."""
        spec = self.store.get_procedure(resource_type)
        adjustments: list[JsonObject] = []
        warnings: list[str] = []
        overridden = user_overridden_paths or set()

        # 1. API version schema migrations when target_api differs from capture_api
        if capture_api and target_api and capture_api != target_api:
            for mig in spec["apiPolicy"].get("apiMigrations") or []:
                before_ver = str(mig.get("whenSourceApiBefore") or "")
                src_apis = set(mig.get("whenSourceApis") or [])
                applies = (bool(src_apis) and capture_api in src_apis) or (bool(before_ver) and capture_api < before_ver)
                if not applies:
                    continue
                m_reason = str(mig.get("reason") or f"API {capture_api} → {target_api} 스키마 변환")
                for old_p, new_p in (mig.get("renamePaths") or {}).items():
                    found, val = read_path_value(body, old_p)
                    if found:
                        delete_path_value(body, old_p)
                        has_new, _ = read_path_value(body, new_p)
                        if not has_new:
                            write_path_value(body, new_p, val)
                        adjustments.append({
                            "path": new_p,
                            "change": "migrated",
                            "reason": f"{m_reason} ({old_p} → {new_p})",
                        })
                for dp in mig.get("dropPaths") or []:
                    if delete_path_value(body, dp):
                        adjustments.append({"path": dp, "change": "dropped", "reason": m_reason})
                for def_p, def_v in (mig.get("defaultValues") or {}).items():
                    has_cur, _ = read_path_value(body, def_p)
                    if not has_cur and def_p not in overridden:
                        if write_path_value(body, def_p, def_v):
                            adjustments.append({"path": def_p, "change": "defaulted", "reason": m_reason})

        # 2. Strip paths declared in Runbook projection
        for sp in spec["projection"].get("stripPaths") or []:
            if sp in overridden:
                continue
            if delete_path_value(body, sp):
                adjustments.append({
                    "path": sp,
                    "change": "dropped",
                    "reason": f"절차 Runbook({spec['title']} v{spec['revision']})에 정의된 서버 전용·제외 속성({sp})을 제거합니다.",
                })

        # 3. Mode-specific custom overrides declared in Runbook projection
        for cov in spec["projection"].get("customOverrides") or []:
            if mode not in (cov.get("whenModes") or []):
                continue
            cpath = str(cov["path"])
            if cpath in overridden:
                continue
            op = cov["op"]
            creason = str(cov.get("reason") or f"절차 Runbook 규칙({op}) 적용")
            if op == "drop-path":
                if delete_path_value(body, cpath):
                    adjustments.append({"path": cpath, "change": "dropped", "reason": creason})
            elif op == "set-value":
                if write_path_value(body, cpath, cov.get("value")):
                    adjustments.append({"path": cpath, "change": "overridden", "reason": creason})
            elif op == "set-if-missing":
                exists, _ = read_path_value(body, cpath)
                if not exists and write_path_value(body, cpath, cov.get("value")):
                    adjustments.append({"path": cpath, "change": "defaulted", "reason": creason})

        # 4. Runbook immutablePaths enforcement on update mode
        if mode == "update" and isinstance(live_body, dict):
            for imm in spec["projection"].get("immutablePaths") or []:
                for ipath, target, current, rest in _kept_places(body, live_body, str(imm["path"])):
                    has_snap, snap_val = read_path_value(target, rest)
                    has_live, live_val = read_path_value(current, rest)
                    if (has_snap or has_live) and snap_val != live_val:
                        ireason = str(imm.get("reason") or f"생성 후 불변 속성({ipath})입니다.")
                        if imm.get("grade") == "M1" or not imm.get("keepCurrentOnUpdate", True) or immutable_policy == "block":
                            raise BackupError(ireason)
                        if has_live:
                            write_path_value(target, rest, live_val)
                        else:
                            delete_path_value(target, rest)
                        adjustments.append({
                            "path": ipath,
                            "change": "kept-current",
                            "reason": f"{ireason} 현재 리소스의 값을 그대로 유지하고 나머지 설정을 복원합니다.",
                        })

        return adjustments, warnings

    def collect_runbook_options(
        self,
        *,
        resource_id: str,
        resource_type: str,
        step: int,
        body: JsonObject,
        mode: str,
        clone_prefix: str = "",
    ) -> list[JsonObject]:
        """Return Step 03 customizable options declared in the resource's Markdown Runbook."""
        spec = self.store.get_procedure(resource_type)
        discovered: list[JsonObject] = []
        for opt in spec.get("options") or []:
            if mode not in (opt.get("whenModes") or []):
                continue
            opath = str(opt["path"])
            exists, cur_val = read_path_value(body, opath)
            if opt.get("whenPresentOnly", True) and not exists:
                continue
            cur_str = str(cur_val) if isinstance(cur_val, str | int | float | bool) else ""
            suggested = str(opt.get("defaultValue") or "")
            if not suggested and cur_str and mode == "clone":
                pfx = str(opt.get("suggestedPrefix") or clone_prefix or "copy").strip("-")
                suggested = f"{pfx}-{cur_str}"[:63]
            discovered.append({
                "id": f"proc-{opt['id']}",
                "resourceId": resource_id,
                "step": step,
                "path": opath,
                "title": str(opt["title"]),
                "currentValue": cur_str,
                "suggestedValue": suggested or cur_str,
                "reason": str(opt["reason"]),
                "deferredHint": str(opt["portalGuide"]),
                "defaultMode": str(opt.get("defaultMode") or "input"),
                "source": "procedure-runbook",
            })
        return discovered

    def apply_deferred_runbook_options(
        self,
        *,
        resource_type: str,
        body: JsonObject,
        mode: str,
        live_body: JsonObject | None,
        deferred_targets: set[str],
    ) -> list[JsonObject]:
        """Apply Runbook deferredStrategy when operator unchecks an option for post-completion Portal setup."""
        if not deferred_targets:
            return []
        spec = self.store.get_procedure(resource_type)
        adjustments: list[JsonObject] = []
        for opt in spec.get("options") or []:
            opath = str(opt["path"])
            opt_keys = {opath.lower(), f"proc-{opt['id']}".lower(), str(opt["id"]).lower()}
            if not (opt_keys & deferred_targets):
                continue
            strat = str(opt.get("deferredStrategy") or "drop")
            guide = str(opt.get("portalGuide") or "완료 후 Azure 포털에서 직접 설정합니다.")
            if strat == "keep-current" and mode == "update" and isinstance(live_body, dict):
                has_live, live_val = read_path_value(live_body, opath)
                if has_live:
                    write_path_value(body, opath, live_val)
                else:
                    delete_path_value(body, opath)
                adjustments.append({
                    "path": opath,
                    "change": "kept-current",
                    "portalTodo": True,
                    "reason": f"{guide} (현재 설정 유지)",
                })
            elif strat == "placeholder" and opt.get("placeholderValue") is not None:
                write_path_value(body, opath, opt["placeholderValue"])
                adjustments.append({
                    "path": opath,
                    "change": "deferred-portal",
                    "portalTodo": True,
                    "reason": f"{guide} (임시 초기값 적용)",
                })
            else:
                delete_path_value(body, opath)
                adjustments.append({
                    "path": opath,
                    "change": "deferred-portal",
                    "portalTodo": True,
                    "reason": guide,
                })
        return adjustments

    def try_known_remediation(
        self,
        *,
        action: JsonObject,
        exc: ArmHttpError,
        mode: str,
        subscription_id: str,
        api_resolver: Any = None,
        live_body_fn: Any = None,
        live_situation: JsonObject | None = None,
        tried_rule_ids: set[str],
    ) -> JsonObject | None:
        """Attempt deterministic zero-LLM error remediation using ``knownRemediations`` from the Runbook."""
        rtype = str(action.get("resourceType") or "").lower()
        spec = self.store.get_procedure(rtype)
        err_code = (exc.code or "").strip()
        err_code_low = err_code.lower()
        err_target = (exc.target or "").strip()
        err_msg_low = f"{exc.code} {getattr(exc, 'error_message', '')} {' '.join(exc.sub_codes)}".lower()

        for rem in spec.get("knownRemediations") or []:
            rid = str(rem["id"])
            if rid in tried_rule_ids:
                continue
            if mode not in (rem.get("whenModes") or ["create", "update", "clone"]):
                continue
            m_codes = [c.lower() for c in (rem.get("matchErrorCodes") or [])]
            m_subs = [s.lower() for s in (rem.get("matchMessageContains") or [])]
            code_hit = any(mc == err_code_low or mc in err_code_low for mc in m_codes)
            sub_hit = any(ms in err_msg_low for ms in m_subs)
            if not (code_hit or sub_hit):
                continue
            req_target = str(rem.get("matchTarget") or "").strip().lower()
            if req_target and req_target not in err_target.lower():
                continue

            r_act = str(rem["action"])
            body = action.get("body")
            if not isinstance(body, dict):
                continue

            if r_act == "upgrade-to-latest-ga-api":
                cur_api = str(action.get("apiVersion") or "")
                candidates = [
                    v for v in exc.supported_api_versions
                    if DATE_GA_API_RE.fullmatch(v) and v != cur_api
                ]
                next_api = sorted(candidates, reverse=True)[0] if candidates else ""
                if not next_api and api_resolver is not None and subscription_id:
                    resolved = api_resolver.resolve_latest(subscription_id, rtype, exclude={cur_api})
                    if resolved and DATE_GA_API_RE.fullmatch(resolved):
                        next_api = resolved
                if next_api and next_api != cur_api:
                    tried_rule_ids.add(rid)
                    action["apiVersion"] = next_api
                    return {
                        "ruleId": rid,
                        "kind": "api-version-upgrade",
                        "apiVersion": next_api,
                        "previousApiVersion": cur_api,
                        "reason": f"[절차 Runbook 자동 대응: {rid}] {rem['description']} ({cur_api} → {next_api})",
                        "procedurePatch": {
                            "preferredApiVersion": next_api,
                            "deprecatedApiVersions": [cur_api] if cur_api else [],
                        },
                    }

            elif r_act == "upgrade-to-explicit-api":
                target_api = str(rem.get("targetApiVersion") or "")
                cur_api = str(action.get("apiVersion") or "")
                if target_api and target_api != cur_api:
                    tried_rule_ids.add(rid)
                    action["apiVersion"] = target_api
                    return {
                        "ruleId": rid,
                        "kind": "api-version-upgrade",
                        "apiVersion": target_api,
                        "previousApiVersion": cur_api,
                        "reason": f"[절차 Runbook 자동 대응: {rid}] {rem['description']} ({cur_api} → {target_api})",
                    }

            elif r_act == "drop-paths":
                dropped: list[str] = []
                for dp in rem.get("paths") or []:
                    if delete_path_value(body, dp):
                        dropped.append(dp)
                if dropped:
                    tried_rule_ids.add(rid)
                    return {
                        "ruleId": rid,
                        "kind": "drop-readonly-field",
                        "fieldPath": dropped[0],
                        "droppedPaths": dropped,
                        "reason": f"[절차 Runbook 자동 대응: {rid}] {rem['description']} ({', '.join(dropped)})",
                    }

            elif r_act in {"drop-target-field", "keep-live-field", "keep-live-or-drop-target"}:
                cand_paths: list[str] = []
                if err_target:
                    clean_t = err_target.lstrip("/.")
                    cand_paths.extend([clean_t, f"properties.{clean_t}" if not clean_t.startswith("properties.") else clean_t])
                for cp in cand_paths:
                    if not _is_safe_wildcard_path(cp):
                        continue
                    exists_in_body, _ = read_path_value(body, cp)
                    if not exists_in_body and r_act == "drop-target-field":
                        continue
                    if mode == "update" and r_act in {"keep-live-field", "keep-live-or-drop-target"}:
                        live_doc = (
                            live_situation.get("targetLiveBody")
                            if isinstance(live_situation, dict) and isinstance(live_situation.get("targetLiveBody"), dict)
                            else (live_body_fn(str(action["resourceId"]), str(action["apiVersion"])) if callable(live_body_fn) else None)
                        )
                        if isinstance(live_doc, dict):
                            has_live, live_val = read_path_value(live_doc, cp)
                            if has_live:
                                write_path_value(body, cp, live_val)
                            else:
                                delete_path_value(body, cp)
                            tried_rule_ids.add(rid)
                            return {
                                "ruleId": rid,
                                "kind": "keep-immutable-field",
                                "fieldPath": cp,
                                "reason": f"[절차 Runbook 자동 대응: {rid}] {rem['description']} ({cp} 현재 값 유지)",
                                "procedurePatch": {
                                    "addImmutablePaths": [{"path": cp, "reason": rem["description"]}],
                                },
                            }
                    if r_act in {"drop-target-field", "keep-live-or-drop-target"} and delete_path_value(body, cp):
                        tried_rule_ids.add(rid)
                        return {
                            "ruleId": rid,
                            "kind": "drop-readonly-field",
                            "fieldPath": cp,
                            "reason": f"[절차 Runbook 자동 대응: {rid}] {rem['description']} ({cp} 제외)",
                            "procedurePatch": {"addStripPaths": [cp]},
                        }

            elif r_act == "set-field-value":
                spath = str(rem.get("path") or "")
                if spath and write_path_value(body, spath, rem.get("value")):
                    tried_rule_ids.add(rid)
                    return {
                        "ruleId": rid,
                        "kind": "patch-conflict-value",
                        "fieldPath": spath,
                        "reason": f"[절차 Runbook 자동 대응: {rid}] {rem['description']} ({spath})",
                    }

            elif r_act == "reallocate-subnet-ip":
                cidrs = list((live_situation or {}).get("subnetCidrs") or [])
                occupied = {str(x) for x in ((live_situation or {}).get("occupiedIps") or [])}
                new_ip, ip_path = _reallocate_free_private_ip(body, cidrs, occupied, exc.error_message)
                if new_ip and ip_path:
                    tried_rule_ids.add(rid)
                    return {
                        "ruleId": rid,
                        "kind": "patch-conflict-value",
                        "fieldPath": ip_path,
                        "patchedValue": new_ip,
                        "reason": f"[절차 Runbook 자동 대응: {rid}] {rem['description']} ({ip_path} → {new_ip})",
                    }

            elif r_act == "regenerate-clone-dns-label":
                if mode == "clone":
                    has_dns, cur_dns = read_path_value(body, "properties.dnsSettings.domainNameLabel")
                    if has_dns and isinstance(cur_dns, str) and cur_dns:
                        suffix = hashlib.sha256(f"{cur_dns}:{len(tried_rule_ids)}".encode()).hexdigest()[:4]
                        next_dns = f"{cur_dns[:57].rstrip('-')}-{suffix}"
                        if write_path_value(body, "properties.dnsSettings.domainNameLabel", next_dns):
                            tried_rule_ids.add(rid)
                            return {
                                "ruleId": rid,
                                "kind": "patch-conflict-value",
                                "fieldPath": "properties.dnsSettings.domainNameLabel",
                                "patchedValue": next_dns,
                                "reason": f"[절차 Runbook 자동 대응: {rid}] {rem['description']} ({cur_dns} → {next_dns})",
                            }

            elif r_act == "wait-and-retry":
                tried_rule_ids.add(rid)
                return {
                    "ruleId": rid,
                    "kind": "wait-and-retry",
                    "waitSeconds": float(rem.get("waitSeconds") or 5.0),
                    "reason": f"[절차 Runbook 자동 대응: {rid}] {rem['description']}",
                }

        return None


def _reallocate_free_private_ip(
    body: JsonObject,
    cidrs: list[str],
    occupied_ips: set[str],
    error_message: str = "",
) -> tuple[str, str]:
    props = body.get("properties")
    if not isinstance(props, dict):
        return "", ""
    found: list[tuple[str, JsonObject, str]] = []
    for col_name in ("frontendIPConfigurations", "ipConfigurations"):
        items = props.get(col_name)
        for idx, item in enumerate(items if isinstance(items, list) else []):
            if not isinstance(item, dict) or not isinstance(item.get("properties"), dict):
                continue
            cur_ip = str(item["properties"].get("privateIPAddress") or "").strip()
            if cur_ip:
                selector = f"[name={item['name']}]" if item.get("name") else f"[{idx}]"
                found.append((f"properties.{col_name}{selector}.properties.privateIPAddress", item["properties"], cur_ip))
    # Azure names the address it refused; with several front ends only that one has to move.
    refused = set(re.findall(r"\d+(?:\.\d+){3}", error_message))
    for path, iprops, cur_ip in sorted(found, key=lambda entry: entry[2] not in refused):
        candidate = _pick_unused_ip_in_cidrs(cidrs, cur_ip, {cur_ip, *(entry[2] for entry in found), *occupied_ips})
        if candidate:
            iprops["privateIPAddress"] = candidate
            return candidate, path
    return "", ""


def _pick_unused_ip_in_cidrs(cidrs: list[str], fallback_ip: str, avoid_ips: set[str]) -> str:
    networks: list[ipaddress.IPv4Network] = []
    for raw_cidr in cidrs:
        try:
            net = ipaddress.ip_network(raw_cidr, strict=False)
            if isinstance(net, ipaddress.IPv4Network) and net.prefixlen <= 29:
                networks.append(net)
        except ValueError:
            continue
    if not networks and fallback_ip:
        try:
            addr = ipaddress.ip_address(fallback_ip)
            if isinstance(addr, ipaddress.IPv4Address):
                networks.append(ipaddress.ip_network(f"{addr}/24", strict=False))  # type: ignore[arg-type]
        except ValueError:
            pass
    for net in networks:
        hosts = list(net.hosts())
        # Azure reserves first 4 host addresses (.1, .2, .3 in hosts()) — prefer upper range descending from .240
        usable = hosts[3:] if len(hosts) > 4 else hosts
        preferred = [ip for ip in reversed(usable) if ip.packed[-1] <= 240] + list(usable)
        for cand in preferred:
            cand_s = str(cand)
            if cand_s not in avoid_ips:
                return cand_s
    return ""
