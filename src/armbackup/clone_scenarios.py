"""Validated, code-decoupled clone scenario contracts."""
from __future__ import annotations

import ipaddress
import re
from copy import deepcopy
from typing import Any

from armbackup.agent_harness import safe_override_path
from armbackup.azure_semantics import apply_override
from armbackup.contracts import BackupError, JsonObject, digest, encode_json
from armbackup.resource_profiles import arm_identity

SCENARIO_ID = re.compile(r"^[a-z][a-z0-9-]{1,63}$")
SCENARIO_EFFECTS = {"includeRelated", "backendPoolMode", "overrides", "readdressVnet"}


def validate_clone_scenarios(raw: Any) -> list[JsonObject]:
    if not isinstance(raw, list) or len(raw) > 12:
        raise BackupError("cloneScenarios는 최대 12개의 시나리오 목록이어야 합니다.")
    result: list[JsonObject] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise BackupError("복제 시나리오는 객체여야 합니다.")
        sid = item.get("id")
        title = item.get("title")
        if not isinstance(sid, str) or not SCENARIO_ID.fullmatch(sid) or sid == "custom" or sid in seen:
            raise BackupError("복제 시나리오 id가 유효하지 않거나 중복되었습니다.")
        if not isinstance(title, str) or not 1 <= len(title) <= 100:
            raise BackupError("복제 시나리오 title은 1~100자여야 합니다.")
        seen.add(sid)
        effects = item.get("effects", {})
        if not isinstance(effects, dict) or set(effects) - SCENARIO_EFFECTS:
            raise BackupError("복제 시나리오에 허용되지 않는 실행 효과가 있습니다.")
        for flag in ("includeRelated", "readdressVnet"):
            if flag in effects and not isinstance(effects[flag], bool):
                raise BackupError(f"복제 시나리오 {flag}는 boolean이어야 합니다.")
        if ("backendPoolMode" in effects
                and (not isinstance(effects["backendPoolMode"], str)
                     or effects["backendPoolMode"] not in {"empty", "keep", "placeholder"})):
            raise BackupError("복제 시나리오 backendPoolMode가 유효하지 않습니다.")
        overrides = effects.get("overrides", [])
        if not isinstance(overrides, list) or len(overrides) > 20:
            raise BackupError("복제 시나리오 overrides는 최대 20개여야 합니다.")
        for override in overrides:
            if (not isinstance(override, dict) or set(override) != {"path", "value"}
                    or not isinstance(override["path"], str) or not safe_override_path(override["path"])):
                raise BackupError("복제 시나리오에 안전하지 않은 속성 변경이 있습니다.")
        todos = item.get("portalTodos", [])
        if (not isinstance(todos, list) or len(todos) > 10
                or any(not isinstance(t, str) or not 1 <= len(t) <= 500 for t in todos)):
            raise BackupError("복제 시나리오 portalTodos가 유효하지 않습니다.")
        result.append({
            "id": sid, "title": title,
            "description": str(item.get("description") or "")[:500],
            "effects": deepcopy(effects), "portalTodos": list(todos),
        })
    return result


def clone_scenario_catalog(spec: JsonObject, raw: JsonObject) -> JsonObject:
    scenarios = deepcopy(spec.get("cloneScenarios") or [])
    peerings = raw.get("properties", {}).get("virtualNetworkPeerings") or []
    role = ""
    if spec["resourceType"] == "microsoft.network/virtualnetworks":
        remote_gateway = any(
            isinstance(p, dict) and p.get("properties", {}).get("useRemoteGateways") is True
            for p in peerings
        )
        gateway_transit = any(
            isinstance(p, dict) and p.get("properties", {}).get("allowGatewayTransit") is True
            for p in peerings
        )
        role = (
            "unknown" if "virtualNetworkPeerings" not in raw.get("properties", {}) else
            "spoke-candidate" if remote_gateway else
            "hub-candidate" if gateway_transit else
            "connected" if peerings else "standalone"
        )
    return {
        "resourceType": spec["resourceType"], "revision": spec["revision"],
        "observedRole": role, "peeringCount": len(peerings), "scenarios": scenarios,
    }


def scenario_fingerprint(context: JsonObject | None) -> str:
    if context is None:
        return ""
    return digest(encode_json({
        key: context.get(key) for key in ("id", "inputs", "prompt", "procedureRevisions")
    }))[:24]


def readdress_vnet(body: JsonObject, prefix: str) -> list[JsonObject]:
    props = body.get("properties", {})
    old_prefixes = props.get("addressSpace", {}).get("addressPrefixes") or []
    try:
        new = ipaddress.ip_network(prefix, strict=True)
        old = ipaddress.ip_network(old_prefixes[0], strict=True) if len(old_prefixes) == 1 else None
    except (ValueError, TypeError) as exc:
        raise BackupError("새 VNet 주소 대역은 정렬된 CIDR 형식이어야 합니다.") from exc
    if old is None or old.version != new.version or old.prefixlen != new.prefixlen:
        raise BackupError("자동 주소 변환은 원본 단일 주소 공간과 같은 IP 버전·prefix 길이만 지원합니다.")

    def convert(value: str) -> str:
        try:
            subnet = ipaddress.ip_network(value, strict=True)
            if (subnet.version != old.version
                    or int(subnet.network_address) < int(old.network_address)
                    or int(subnet.broadcast_address) > int(old.broadcast_address)):
                raise ValueError("Subnet outside source address space")
            return str(type(new)(
                (int(new.network_address) + int(subnet.network_address) - int(old.network_address), subnet.prefixlen)
            ))
        except (ValueError, TypeError) as exc:
            raise BackupError("서브넷 주소를 새 VNet 주소 공간으로 변환할 수 없습니다.") from exc

    changes: list[JsonObject] = [{"path": "properties.addressSpace.addressPrefixes", "value": [str(new)]}]
    for subnet in props.get("subnets") or []:
        if not isinstance(subnet, dict) or not isinstance(subnet.get("name"), str):
            raise BackupError("주소 변환 대상 서브넷 형식이 올바르지 않습니다.")
        subprops = subnet.get("properties", {})
        base = f"properties.subnets[name={subnet['name']}].properties"
        if subprops.get("addressPrefix"):
            changes.append({"path": f"{base}.addressPrefix", "value": convert(subprops["addressPrefix"])})
        if subprops.get("addressPrefixes"):
            changes.append({"path": f"{base}.addressPrefixes",
                            "value": [convert(p) for p in subprops["addressPrefixes"]]})
    return changes


def validate_custom_scenario(doc: JsonObject, bodies: dict[str, JsonObject]) -> tuple[JsonObject, list[str]]:
    errors: list[str] = []
    if set(doc) - {"summary", "includeRelated", "backendPoolMode", "overrides", "portalTodos", "blockingReasons"}:
        errors.append("Unsupported scenario fields; return only the requested schema.")
    if not isinstance(doc.get("summary"), str) or not 1 <= len(doc["summary"]) <= 1000:
        errors.append("summary must describe the user's requested outcome in Korean.")
    if not isinstance(doc.get("includeRelated"), bool):
        errors.append("includeRelated must be boolean.")
    if (not isinstance(doc.get("backendPoolMode", "placeholder"), str)
            or doc.get("backendPoolMode", "placeholder") not in {"empty", "keep", "placeholder"}):
        errors.append("Invalid backendPoolMode.")
    overrides = doc.get("overrides", [])
    if not isinstance(overrides, list) or len(overrides) > 50:
        errors.append("overrides must contain at most 50 entries.")
    else:
        seen: set[tuple[str, str]] = set()
        for item in overrides:
            if not isinstance(item, dict) or set(item) != {"resourceId", "path", "value"}:
                errors.append("Each override requires exactly resourceId, path and value.")
                continue
            rid, path = item["resourceId"], item["path"]
            if not isinstance(rid, str) or rid.lower() not in bodies:
                errors.append("override resourceId must be an exact selected source resource.")
                continue
            if not isinstance(path, str) or not safe_override_path(path) or path in {"location", "identity"}:
                errors.append("override path must be an allowed mutable property path.")
                continue
            pair = (rid.lower(), path.lower())
            if pair in seen:
                errors.append("Duplicate override path.")
            seen.add(pair)
            try:
                apply_override(deepcopy(bodies[rid.lower()]), path, item["value"], arm_identity(rid)[0])
            except BackupError as exc:
                errors.append(str(exc))
    for field in ("portalTodos", "blockingReasons"):
        value = doc.get(field, [])
        if (not isinstance(value, list) or len(value) > 10
                or any(not isinstance(t, str) or not 1 <= len(t) <= 500 for t in value)):
            errors.append(f"{field} must be a bounded list of nonempty strings.")
    return deepcopy(doc), errors
