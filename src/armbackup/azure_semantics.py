"""Azure resource semantics that decide what a restore or clone may carry over.

A snapshot holds everything ARM returned. Replaying all of it is wrong in five ways, and each is
modelled declaratively here instead of being left to an ARM error after the safety backup:

* immutable fields (M1 family-immutable, M2 create-only immutable): set when the resource is created,
  so an update that changes them is refused or explicitly kept current;
* state-dependent fields (M3): blocked or warned depending on provisioningState, operationalState,
  attachment state (ipConfiguration, NIC pool membership), or compute power/deallocation state;
* identities that must stay unique (DNS labels, static private IPs, reverse FQDNs): a clone changes or
  drops them;
* relations that belong to another resource (VNet peerings, NIC pool backreferences): never replayed;
* attachments that only exist on one consumer (Public IP, future NIC/non-shared Disk): a clone must
  bring its own copy, while shared infrastructure (VNet/Subnet) can be validated or rebound.
"""
from __future__ import annotations

import ipaddress
import re
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal

from armbackup.contracts import BackupError, JsonObject
from armbackup.resource_profiles import (
    AFD,
    AFD_ENDPOINT,
    AFD_ORIGIN,
    AFD_ORIGIN_GROUP,
    AFD_ROUTE,
    AFD_RULE,
    AFD_RULESET,
    AFD_SECURITY,
    AGW,
    AKS,
    AZFW,
    CONTAINER_APP,
    CONTAINER_ENV,
    DISK,
    FW_POLICY,
    FW_RCG,
    KEY_VAULT,
    LB,
    LB_POOL,
    NAT_GW,
    NIC,
    PIP,
    PRIVATE_DNS,
    PRIVATE_DNS_LINK,
    STORAGE_ACCOUNT,
    STORAGE_BLOB_SERVICE,
    STORAGE_FILE_SERVICE,
    STORAGE_MANAGEMENT_POLICY,
    STORAGE_QUEUE_SERVICE,
    STORAGE_TABLE_SERVICE,
    UAMI,
    VM,
    VM_EXT,
    VMSS,
    VMSS_EXT,
    VNET,
    WAF,
    WEB_PLAN,
    WEB_SITE,
    WEB_SITE_CONFIG,
    arm_identity,
    references,
)
from armbackup.restore import NSG, ROUTES

SUBNET_TYPE = VNET + "/subnets"

RelationClass = Literal["inline", "contained", "exclusive", "shareable", "shared-infra", "excluded"]
ExposureKind = Literal["top-level", "parent-blade"]
SupportStage = Literal["official", "companion", "legacy", "roadmap"]


@dataclass(frozen=True)
class ResourceTypeSpec:
    resource_type: str
    category: Literal["network", "compute", "edge"]
    exposure: ExposureKind
    stage: SupportStage
    contained_types: tuple[str, ...] = ()
    exclusive_types: tuple[str, ...] = ()
    shareable_types: tuple[str, ...] = ()
    shared_infra_types: tuple[str, ...] = ()
    immutable_paths: tuple[tuple[str, str], ...] = ()


COMMON_IMMUTABLE: tuple[tuple[str, str], ...] = (
    ("location", "리소스 위치는 만든 뒤에 바꿀 수 없습니다."),
    ("extendedLocation.name", "엣지 영역(Extended Location)은 만든 뒤에 바꿀 수 없습니다."),
)

RESOURCE_SPECS: dict[str, ResourceTypeSpec] = {
    AGW: ResourceTypeSpec(
        resource_type=AGW, category="network", exposure="top-level", stage="official",
        exclusive_types=(PIP,), shareable_types=(WAF,), shared_infra_types=(SUBNET_TYPE,),
        immutable_paths=(
            ("zones", "Application Gateway의 가용성 영역 구성은 만든 뒤에 바꿀 수 없습니다. 새 게이트웨이로 배포해야 합니다."),
            ("properties.enableFips", "FIPS 모드를 바꾸면 모든 인스턴스를 15~60분 동안 다시 배포하므로 자동으로 바꾸지 않습니다. 필요하면 포털에서 직접 바꾸세요."),
        ),
    ),
    LB: ResourceTypeSpec(
        resource_type=LB, category="network", exposure="top-level", stage="official",
        contained_types=(LB_POOL,), exclusive_types=(PIP,), shared_infra_types=(VNET, SUBNET_TYPE),
        immutable_paths=(
            ("sku.name", "Load Balancer SKU는 제자리에서 바꿀 수 없습니다. 새로 만들어 이전해야 합니다."),
            ("sku.tier", "Load Balancer 계층(Regional/Global)은 제자리에서 바꿀 수 없습니다."),
        ),
    ),
    LB_POOL: ResourceTypeSpec(
        resource_type=LB_POOL, category="network", exposure="parent-blade", stage="companion",
        shared_infra_types=(VNET,),
    ),
    AZFW: ResourceTypeSpec(
        resource_type=AZFW, category="network", exposure="top-level", stage="official",
        exclusive_types=(PIP,), shareable_types=(FW_POLICY,), shared_infra_types=(SUBNET_TYPE,),
        immutable_paths=(
            ("zones", "Azure Firewall의 가용성 영역은 만든 뒤에 바꿀 수 없습니다."),
            ("properties.sku.tier", "Azure Firewall SKU 계층(Standard/Premium/Basic)은 제자리에서 바꿀 수 없습니다."),
        ),
    ),
    FW_POLICY: ResourceTypeSpec(
        resource_type=FW_POLICY, category="network", exposure="top-level", stage="official",
        contained_types=(FW_RCG,),
        immutable_paths=(
            ("properties.sku.tier", "Firewall Policy 계층은 만든 뒤에 다운그레이드할 수 없습니다."),
        ),
    ),
    FW_RCG: ResourceTypeSpec(
        resource_type=FW_RCG, category="network", exposure="parent-blade", stage="companion",
    ),
    PIP: ResourceTypeSpec(
        resource_type=PIP, category="network", exposure="top-level", stage="companion",
        immutable_paths=(
            ("zones", "공용 IP의 가용성 영역은 만든 뒤에 바꿀 수 없습니다."),
            ("properties.publicIPAddressVersion", "공용 IP의 IPv4/IPv6 종류는 만든 뒤에 바꿀 수 없습니다."),
            ("sku.tier", "공용 IP 계층(Regional/Global)은 만든 뒤에 바꿀 수 없습니다."),
            ("properties.publicIPPrefix.id", "공용 IP 접두사(Public IP Prefix) 연결은 만든 뒤에 바꿀 수 없습니다."),
            ("properties.ipTags", "공용 IP의 라우팅 선호도 및 IP 태그(ipTags)는 만든 뒤에 바꿀 수 없습니다."),
        ),
    ),
    WAF: ResourceTypeSpec(
        resource_type=WAF, category="network", exposure="top-level", stage="companion",
    ),
    VNET: ResourceTypeSpec(
        resource_type=VNET, category="network", exposure="top-level", stage="official",
        shareable_types=(NSG, ROUTES, NAT_GW),
    ),
    NSG: ResourceTypeSpec(
        resource_type=NSG, category="network", exposure="top-level", stage="official",
    ),
    ROUTES: ResourceTypeSpec(
        resource_type=ROUTES, category="network", exposure="top-level", stage="official",
    ),
    NAT_GW: ResourceTypeSpec(
        resource_type=NAT_GW, category="network", exposure="top-level", stage="official",
        exclusive_types=(PIP,),
        immutable_paths=(
            ("zones", "NAT Gateway의 가용성 영역은 만든 뒤에 바꿀 수 없습니다."),
        ),
    ),
    PRIVATE_DNS: ResourceTypeSpec(
        resource_type=PRIVATE_DNS, category="network", exposure="top-level", stage="official",
        contained_types=(PRIVATE_DNS_LINK,), shared_infra_types=(VNET,),
    ),
    PRIVATE_DNS_LINK: ResourceTypeSpec(
        resource_type=PRIVATE_DNS_LINK, category="network", exposure="parent-blade", stage="companion",
        shared_infra_types=(VNET,),
    ),
    AFD: ResourceTypeSpec(
        resource_type=AFD, category="edge", exposure="top-level", stage="official",
        contained_types=(AFD_ENDPOINT, AFD_ORIGIN_GROUP, AFD_ORIGIN, AFD_ROUTE, AFD_RULESET, AFD_RULE, AFD_SECURITY),
    ),
    VM: ResourceTypeSpec(
        resource_type=VM, category="compute", exposure="top-level", stage="official",
        contained_types=(VM_EXT,), exclusive_types=(NIC, DISK),
        shareable_types=(NSG, UAMI), shared_infra_types=(SUBNET_TYPE,),
        immutable_paths=(
            ("zones", "Virtual Machine의 가용성 영역은 일반 업데이트로 바꿀 수 없습니다."),
            ("properties.availabilitySet.id", "가용성 집합(Availability Set)은 VM 생성 시에만 지정할 수 있습니다."),
            ("properties.osProfile.computerName", "OS 호스트 이름(computerName)은 생성 이후 제어 평면에서 바꿀 수 없습니다."),
            ("properties.osProfile.adminUsername", "관리자 계정 이름(adminUsername)은 생성 이후 바꿀 수 없습니다."),
        ),
    ),
    VM_EXT: ResourceTypeSpec(
        resource_type=VM_EXT, category="compute", exposure="parent-blade", stage="companion",
    ),
    VMSS: ResourceTypeSpec(
        resource_type=VMSS, category="compute", exposure="top-level", stage="official",
        contained_types=(VMSS_EXT,), shareable_types=(NSG, UAMI), shared_infra_types=(SUBNET_TYPE, LB_POOL),
        immutable_paths=(
            ("properties.platformFaultDomainCount", "확장 집합의 장애 도메인 수(platformFaultDomainCount)는 만든 뒤에 바꿀 수 없습니다."),
        ),
    ),
    VMSS_EXT: ResourceTypeSpec(
        resource_type=VMSS_EXT, category="compute", exposure="parent-blade", stage="companion",
    ),
    NIC: ResourceTypeSpec(
        resource_type=NIC, category="network", exposure="top-level", stage="companion",
        exclusive_types=(PIP,), shareable_types=(NSG,), shared_infra_types=(SUBNET_TYPE, LB_POOL),
    ),
    DISK: ResourceTypeSpec(
        resource_type=DISK, category="compute", exposure="top-level", stage="companion",
        immutable_paths=(
            ("zones", "관리 디스크의 가용성 영역은 만든 뒤에 바꿀 수 없습니다."),
            ("properties.creationData.createOption", "디스크 생성 원본 옵션(createOption)은 만든 뒤에 바꿀 수 없습니다."),
        ),
    ),
    WEB_SITE: ResourceTypeSpec(
        resource_type=WEB_SITE, category="compute", exposure="top-level", stage="official",
        contained_types=(WEB_SITE_CONFIG,),
        shareable_types=(WEB_PLAN, UAMI), shared_infra_types=(SUBNET_TYPE,),
        immutable_paths=(
            ("kind", "App Service 종류(kind)는 만든 뒤에 바꿀 수 없습니다."),
        ),
    ),
    WEB_SITE_CONFIG: ResourceTypeSpec(
        resource_type=WEB_SITE_CONFIG, category="compute", exposure="parent-blade", stage="companion",
    ),
    WEB_PLAN: ResourceTypeSpec(
        resource_type=WEB_PLAN, category="compute", exposure="top-level", stage="companion",
        immutable_paths=(
            ("kind", "App Service Plan OS/종류(kind)는 만든 뒤에 바꿀 수 없습니다."),
            ("properties.reserved", "Linux 예약 플랜 여부(reserved)는 만든 뒤에 바꿀 수 없습니다."),
        ),
    ),
    CONTAINER_APP: ResourceTypeSpec(
        resource_type=CONTAINER_APP, category="compute", exposure="top-level", stage="official",
        shareable_types=(UAMI,), shared_infra_types=(CONTAINER_ENV,),
        immutable_paths=(
            ("properties.environmentId", "Container App이 속한 관리형 환경(environmentId)은 만든 뒤에 바꿀 수 없습니다."),
            ("properties.managedEnvironmentId", "Container App이 속한 관리형 환경(managedEnvironmentId)은 만든 뒤에 바꿀 수 없습니다."),
        ),
    ),
    CONTAINER_ENV: ResourceTypeSpec(
        resource_type=CONTAINER_ENV, category="compute", exposure="top-level", stage="companion",
        shared_infra_types=(SUBNET_TYPE,),
    ),
    AKS: ResourceTypeSpec(
        resource_type=AKS, category="compute", exposure="top-level", stage="official",
        shareable_types=(UAMI,), shared_infra_types=(SUBNET_TYPE,),
        immutable_paths=(
            ("properties.nodeResourceGroup", "AKS 노드 리소스 그룹(nodeResourceGroup) 이름은 만든 뒤에 바꿀 수 없습니다."),
            ("properties.networkProfile.networkPlugin", "AKS 네트워크 플러그인은 만든 뒤에 바꿀 수 없습니다."),
            ("properties.networkProfile.serviceCidr", "AKS 서비스 CIDR은 만든 뒤에 바꿀 수 없습니다."),
        ),
    ),
    KEY_VAULT: ResourceTypeSpec(
        resource_type=KEY_VAULT, category="network", exposure="top-level", stage="official",
        shared_infra_types=(SUBNET_TYPE,),
        immutable_paths=(
            ("properties.tenantId", "Key Vault의 Entra 테넌트 ID는 바꿀 수 없습니다."),
        ),
    ),
    STORAGE_ACCOUNT: ResourceTypeSpec(
        resource_type=STORAGE_ACCOUNT, category="network", exposure="top-level", stage="official",
        contained_types=(
            STORAGE_BLOB_SERVICE,
            STORAGE_FILE_SERVICE,
            STORAGE_QUEUE_SERVICE,
            STORAGE_TABLE_SERVICE,
            STORAGE_MANAGEMENT_POLICY,
        ),
        shared_infra_types=(SUBNET_TYPE,),
        immutable_paths=(
            ("properties.isHnsEnabled", "Storage Account의 계층적 네임스페이스(Data Lake Gen2) 설정은 만든 뒤에 바꿀 수 없습니다."),
        ),
    ),
    STORAGE_BLOB_SERVICE: ResourceTypeSpec(
        resource_type=STORAGE_BLOB_SERVICE, category="network", exposure="parent-blade", stage="companion",
    ),
    STORAGE_FILE_SERVICE: ResourceTypeSpec(
        resource_type=STORAGE_FILE_SERVICE, category="network", exposure="parent-blade", stage="companion",
    ),
    STORAGE_QUEUE_SERVICE: ResourceTypeSpec(
        resource_type=STORAGE_QUEUE_SERVICE, category="network", exposure="parent-blade", stage="companion",
    ),
    STORAGE_TABLE_SERVICE: ResourceTypeSpec(
        resource_type=STORAGE_TABLE_SERVICE, category="network", exposure="parent-blade", stage="companion",
    ),
    STORAGE_MANAGEMENT_POLICY: ResourceTypeSpec(
        resource_type=STORAGE_MANAGEMENT_POLICY, category="network", exposure="parent-blade", stage="companion",
    ),
    UAMI: ResourceTypeSpec(
        resource_type=UAMI, category="compute", exposure="top-level", stage="companion",
    ),
}

EXCLUSIVE_TARGETS = {PIP, NIC, DISK}
REBINDABLE_SHARED_TYPES = {
    VNET, SUBNET_TYPE, WAF, NSG, ROUTES, NAT_GW, FW_POLICY, WEB_PLAN, CONTAINER_ENV, UAMI,
}
IMMUTABLE_PATHS: dict[str, tuple[tuple[str, str], ...]] = {
    "*": COMMON_IMMUTABLE,
    **{kind: spec.immutable_paths for kind, spec in RESOURCE_SPECS.items() if spec.immutable_paths},
}
FORBIDDEN_SEGMENTS = {"id", "etag", "type", "systemData", "provisioningState", "resourceGuid", "operationalState"}
AZURE_ASSIGNED_PIP = {"ipAddress", "fqdn", "ipConfiguration", "natGateway", "linkedPublicIPAddress",
                      "servicePublicIPAddress", "migrationPhase"}
PEERING_REASON = ("피어링은 상대 VNet과 양방향으로 맺는 관계이고 두 VNet의 주소 공간이 겹치면 만들 수 없습니다. "
                  "상대 VNet을 끌어오지 않도록 복원·복제 대상에서 제외합니다.")
ATTACHMENT_REASON = "NIC·프라이빗 엔드포인트 같은 연결은 VNet이 소유하지 않아 함께 복원하지 않습니다."
POOL_MEMBERS_REASON = ("풀에 속한 NIC는 NIC 쪽 설정이라 풀을 복원·복제해도 따라오지 않습니다. "
                       "복제본의 새 풀에는 멤버를 따로 연결해야 합니다.")
BACKREFERENCES = ("ipConfigurations", "privateEndpoints", "resourceNavigationLinks",
                  "serviceAssociationLinks", "ipConfigurationProfiles")
LABEL = re.compile(r"^[a-z][a-z0-9-]{0,61}[a-z0-9]$")
LOCATION_NAME = re.compile(r"^[a-z0-9][a-z0-9 -]{1,48}[a-z0-9]$", re.IGNORECASE)
RESOURCE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
SEGMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)((?:\[[^\]\[]+\])*)$")
IN_PROGRESS_PROVISIONING = {"Updating", "Deleting", "Creating", "Moving"}
RECOVERABLE_FAILED_PROVISIONING = {"Failed", "Canceled"}


def exposure_of(kind: str) -> ExposureKind:
    spec = RESOURCE_SPECS.get(kind.lower())
    if spec is not None:
        return spec.exposure
    parts = kind.lower().split("/")
    return "parent-blade" if len(parts) > 2 else "top-level"


def relation_class_of(source_kind: str, target_id: str, *, in_inventory: bool, contained: bool = False) -> RelationClass:
    if contained:
        return "contained"
    try:
        target_kind = arm_identity(target_id)[0]
    except BackupError:
        return "shared-infra"
    if target_kind in EXCLUSIVE_TARGETS:
        return "exclusive"
    spec = RESOURCE_SPECS.get(source_kind.lower())
    if spec and target_kind in spec.shared_infra_types and not in_inventory:
        return "shared-infra"
    return "shareable" if in_inventory else "shared-infra"


def _norm(value: Any) -> Any:
    return value.replace(" ", "").lower() if isinstance(value, str) else value


def _get(body: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(body, dict) or part not in body:
            return None
        body = body[part]
    return body


def _put(body: JsonObject, path: str, value: Any) -> None:
    parts = path.split(".")
    for part in parts[:-1]:
        body = body.setdefault(part, {})
    body[parts[-1]] = deepcopy(value)


def _agw_sku(body: JsonObject) -> tuple[str, str | None]:
    nested = _get(body, "properties.sku.name")
    if isinstance(nested, str):
        return "properties.sku.name", nested
    top = _get(body, "sku.name")
    return "sku.name", top if isinstance(top, str) else None


def _family(body: JsonObject) -> str | None:
    _, name = _agw_sku(body)
    return None if not isinstance(name, str) else "v2" if name.lower().endswith("_v2") else "v1"


def _same_immutable_value(path: str, before: Any, now: Any) -> bool:
    if path == "zones":
        left = sorted(str(item) for item in (before or [])) if isinstance(before, list) or before is None else [str(before)]
        right = sorted(str(item) for item in (now or [])) if isinstance(now, list) or now is None else [str(now)]
        return left == right
    if path == "properties.ipTags":
        def norm_tags(items: Any) -> list[tuple[str, str]]:
            if not items:
                return []
            if not isinstance(items, list):
                return [(str(items), "")]
            return sorted((str(tag.get("ipTagType", "")).lower(), str(tag.get("tag", "")))
                          for tag in items if isinstance(tag, dict))
        return norm_tags(before) == norm_tags(now)
    if path.endswith(".id"):
        return str(before or "").lower() == str(now or "").lower()
    return bool(_norm(before) == _norm(now))


def _has_static_private_frontend(body: JsonObject) -> bool:
    for item in _get(body, "properties.frontendIPConfigurations") or []:
        if isinstance(item, dict):
            props = item.get("properties", {})
            if isinstance(props, dict) and _norm(props.get("privateIPAllocationMethod")) == "static" and props.get("privateIPAddress"):
                return True
    return False


def immutable_conflicts(
    kind: str, snapshot: JsonObject, live: JsonObject, live_raw: JsonObject | None = None,
) -> list[JsonObject]:
    """Fields that an update cannot change (create-only M1/M2 or attachment/state-locked M3)."""
    conflicts: list[JsonObject] = []
    seen_paths: set[str] = set()

    def add_conflict(path: str, before: Any, now: Any, reason: str, *, keepable: bool) -> None:
        if path in seen_paths:
            return
        seen_paths.add(path)
        conflicts.append({"path": path, "backup": before, "current": now, "reason": reason,
                          "keepable": keepable})

    for path, reason in (*IMMUTABLE_PATHS["*"], *IMMUTABLE_PATHS.get(kind, ())):
        before, now = _get(snapshot, path), _get(live, path)
        if before is None and now is None:
            continue
        if not _same_immutable_value(path, before, now):
            add_conflict(path, before, now, reason, keepable=True)

    if kind == AGW:
        snap_path, snap_sku = _agw_sku(snapshot)
        live_path, live_sku = _agw_sku(live)
        if snap_sku is not None and live_sku is not None and _family(snapshot) != _family(live):
            path = snap_path if snap_path == live_path else "properties.sku.name"
            add_conflict(
                path, snap_sku, live_sku, keepable=False,
                reason="Application Gateway v1과 v2는 서로 바꿀 수 없습니다. 새 게이트웨이로 이전해야 합니다.",
            )
        live_gw_ips = {str(item.get("name", "")).lower(): _get(item, "properties.subnet.id")
                       for item in _get(live, "properties.gatewayIPConfigurations") or [] if isinstance(item, dict)}
        for item in _get(snapshot, "properties.gatewayIPConfigurations") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", ""))
            snap_sub = _get(item, "properties.subnet.id")
            live_sub = live_gw_ips.get(name.lower())
            if not isinstance(snap_sub, str) or not isinstance(live_sub, str) or snap_sub.lower() == live_sub.lower():
                continue
            gw_path = f"properties.gatewayIPConfigurations[name={name}].properties.subnet.id"
            snap_vnet = snap_sub.rsplit("/subnets/", 1)[0].lower()
            live_vnet = live_sub.rsplit("/subnets/", 1)[0].lower()
            if snap_vnet != live_vnet:
                add_conflict(gw_path, snap_sub, live_sub, keepable=False,
                             reason="Application Gateway가 연결된 가상 네트워크(VNet)는 만든 뒤에 바꿀 수 없습니다.")
            elif _has_static_private_frontend(snapshot) or _has_static_private_frontend(live):
                add_conflict(gw_path, snap_sub, live_sub, keepable=False,
                             reason="정적 사설 프런트엔드 IP를 사용하는 Application Gateway는 다른 서브넷으로 이동할 수 없습니다.")
            elif _norm(_get(live_raw or {}, "properties.operationalState")) == "running":
                add_conflict(
                    gw_path, snap_sub, live_sub, keepable=False,
                    reason="실행 중(Running)인 Application Gateway는 서브넷을 변경할 수 없습니다. 게이트웨이를 중지(Stopped)한 뒤 다시 검토하세요.",
                )

    if kind == PIP:
        attached = bool(_get(live_raw or {}, "properties.ipConfiguration.id")
                        or _get(live_raw or {}, "properties.ipConfiguration"))
        snap_sku, live_sku = _get(snapshot, "sku.name"), _get(live, "sku.name")
        if isinstance(snap_sku, str) and isinstance(live_sku, str) and _norm(snap_sku) != _norm(live_sku):
            if _norm(live_sku) == "standard" and _norm(snap_sku) == "basic":
                add_conflict("sku.name", snap_sku, live_sku, keepable=True,
                             reason="Standard SKU 공용 IP는 Basic SKU로 되돌릴 수 없습니다.")
            elif "standardv2" in {_norm(snap_sku), _norm(live_sku)}:
                add_conflict("sku.name", snap_sku, live_sku, keepable=True,
                             reason="Standardv2 공용 IP SKU는 만든 뒤에 다른 SKU로 바꿀 수 없습니다.")
            elif attached:
                add_conflict("sku.name", snap_sku, live_sku, keepable=True,
                             reason="다른 리소스에 연결된 공용 IP는 연결을 해제하기 전까지 SKU를 변경할 수 없습니다.")
        snap_alloc = _get(snapshot, "properties.publicIPAllocationMethod")
        live_alloc = _get(live, "properties.publicIPAllocationMethod")
        if isinstance(snap_alloc, str) and isinstance(live_alloc, str) and _norm(snap_alloc) != _norm(live_alloc):
            if _norm(live_sku) in {"standard", "standardv2"} and _norm(snap_alloc) == "dynamic":
                add_conflict("properties.publicIPAllocationMethod", snap_alloc, live_alloc, keepable=True,
                             reason="Standard SKU 공용 IP는 정적(Static) 할당만 지원합니다.")
            elif attached:
                add_conflict(
                    "properties.publicIPAllocationMethod", snap_alloc, live_alloc, keepable=True,
                    reason="현재 프런트엔드나 NIC에 연결된 공용 IP는 연결을 해제하기 전까지 할당 방식(Static/Dynamic)을 바꿀 수 없습니다.",
                )

    if kind == LB:
        live_fes = {str(item.get("name", "")).lower(): item
                    for item in _get(live, "properties.frontendIPConfigurations") or [] if isinstance(item, dict)}
        for item in _get(snapshot, "properties.frontendIPConfigurations") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", ""))
            live_fe = live_fes.get(name.lower())
            if not live_fe:
                continue
            for ref_field in ("publicIPAddress", "subnet"):
                snap_ref = _get(item, f"properties.{ref_field}.id")
                live_ref = _get(live_fe, f"properties.{ref_field}.id")
                if isinstance(snap_ref, str) and isinstance(live_ref, str):
                    snap_parts, live_parts = snap_ref.split("/"), live_ref.split("/")
                    if len(snap_parts) > 2 and len(live_parts) > 2 and snap_parts[2].lower() != live_parts[2].lower():
                        add_conflict(
                            f"properties.frontendIPConfigurations[name={name}].properties.{ref_field}.id",
                            snap_ref, live_ref, keepable=False,
                            reason="Load Balancer 프런트엔드 IP 구성의 참조 구독은 만든 뒤에 바꿀 수 없습니다.",
                        )

    if kind == VMSS:
        snap_mode, live_mode = _get(snapshot, "properties.orchestrationMode"), _get(live, "properties.orchestrationMode")
        if snap_mode is not None and live_mode is not None and _norm(snap_mode) != _norm(live_mode):
            add_conflict("properties.orchestrationMode", snap_mode, live_mode, keepable=False,
                         reason="Virtual Machine Scale Set의 오케스트레이션 모드(Uniform/Flexible)는 만든 뒤에 바꿀 수 없습니다.")
        snap_spg, live_spg = _get(snapshot, "properties.singlePlacementGroup"), _get(live, "properties.singlePlacementGroup")
        if live_spg is False and snap_spg is True:
            add_conflict("properties.singlePlacementGroup", snap_spg, live_spg, keepable=True,
                         reason="다중 배치 그룹(singlePlacementGroup=false) 확장 집합은 단일 배치 그룹(true)으로 되돌릴 수 없습니다.")

    if kind == KEY_VAULT:
        if _get(live, "properties.enablePurgeProtection") is True and not _get(snapshot, "properties.enablePurgeProtection"):
            add_conflict(
                "properties.enablePurgeProtection",
                _get(snapshot, "properties.enablePurgeProtection"),
                True,
                keepable=True,
                reason="Key Vault의 삭제 보호(enablePurgeProtection)는 한 번 켜면 끌 수 없습니다.",
            )

    return conflicts


def inspect_runtime_state(kind: str, live_raw: JsonObject, mode: str,
                          snapshot: JsonObject | None = None) -> tuple[str | None, list[str]]:
    """Evaluate control-plane and operational state before preparing an update/restore."""
    warnings: list[str] = []
    props = live_raw.get("properties", {}) if isinstance(live_raw.get("properties"), dict) else {}
    provisioning = props.get("provisioningState")
    if provisioning not in {None, "Succeeded"}:
        if provisioning in RECOVERABLE_FAILED_PROVISIONING and mode == "update":
            warnings.append(
                f"현재 리소스의 프로비저닝 상태가 {provisioning}입니다. 검증된 백업 형상을 다시 적용해 목표 상태 복구를 시도합니다."
            )
        else:
            return f"wait for stable provisioning ({provisioning})", []
    if kind == AGW:
        op_state = props.get("operationalState")
        if op_state in {"Starting", "Stopping"}:
            return f"wait for stable provisioning: Application Gateway가 {op_state} 전이 중입니다.", []
        if mode == "update" and op_state == "Stopped":
            warnings.append(
                "현재 중지(Stopped) 상태인 Application Gateway입니다. 복원(PUT)을 실행하면 Azure 동작에 의해 게이트웨이가 자동으로 시작(Running)됩니다."
            )
    if kind == VM and mode == "update" and snapshot is not None:
        statuses = [str(s.get("code", "")).lower()
                    for s in _get(live_raw, "properties.instanceView.statuses") or [] if isinstance(s, dict)]
        running = any(code == "powerstate/running" or code == "powerstate/stopped" for code in statuses)
        deallocated = any(code == "powerstate/deallocated" for code in statuses)
        if running and not deallocated:
            if _norm(_get(snapshot, "properties.hardwareProfile.vmSize")) != _norm(_get(live_raw, "properties.hardwareProfile.vmSize")):
                warnings.append("실행 중인 Virtual Machine의 크기(vmSize)를 변경하면 재부팅이 발생하며, 현재 클러스터가 지원하지 않는 크기는 할당 해제(Deallocate)가 필요합니다.")
            for host_field in ("properties.host.id", "properties.hostGroup.id", "properties.proximityPlacementGroup.id"):
                if str(_get(snapshot, host_field) or "").lower() != str(_get(live_raw, host_field) or "").lower():
                    return "Virtual Machine의 호스트·근접 배치 그룹을 변경하려면 먼저 할당 해제(Stopped deallocated) 상태여야 합니다.", []
    return None, warnings


def keep_current(body: JsonObject, live: JsonObject, conflicts: list[JsonObject]) -> list[JsonObject]:
    """Resolve immutable conflicts by leaving the live value in place and saying so."""
    if any(not item["keepable"] for item in conflicts):
        raise BackupError("바꿀 수 없는 필드 중 현재 값을 유지할 수 없는 항목이 있습니다: "
                          + ", ".join(item["path"] for item in conflicts if not item["keepable"]))
    report = []
    for item in conflicts:
        current = _get(live, item["path"])
        if current is None:
            parts = item["path"].split(".")
            parent = _get(body, ".".join(parts[:-1])) if len(parts) > 1 else body
            if isinstance(parent, dict):
                parent.pop(parts[-1], None)
        else:
            _put(body, item["path"], current)
        report.append({"path": item["path"], "change": "kept-current",
                       "reason": item["reason"] + " 현재 값을 그대로 둡니다."})
    return report


def immutable_message(conflicts: list[JsonObject]) -> str:
    return "바꿀 수 없는 필드가 백업과 다릅니다: " + "; ".join(
        f"{item['path']} (백업 {item['backup']!r} / 현재 {item['current']!r})" for item in conflicts
    ) + ". 현재 값 유지를 선택하거나 복제·재생성을 사용하세요."


def destructive_changes(
    kind: str, snapshot: JsonObject, live: JsonObject, live_raw: JsonObject | None = None,
) -> list[str]:
    """A PUT replaces whole collections; name what the backup would silently delete or break."""
    if kind == VNET:
        kept = {str(item.get("name", "")).lower() for item in _get(snapshot, "properties.subnets") or []
                if isinstance(item, dict)}
        return sorted(str(item.get("name")) for item in _get(live, "properties.subnets") or []
                      if isinstance(item, dict) and str(item.get("name", "")).lower() not in kept)
    if kind == LB and live_raw is not None:
        kept_pools = {str(item.get("name", "")).lower()
                      for item in _get(snapshot, "properties.backendAddressPools") or []
                      if isinstance(item, dict)}
        in_use_lost: list[str] = []
        for pool in _get(live_raw, "properties.backendAddressPools") or []:
            if not isinstance(pool, dict):
                continue
            pname = str(pool.get("name", ""))
            if pname.lower() in kept_pools:
                continue
            pprops = pool.get("properties", {}) if isinstance(pool.get("properties"), dict) else {}
            has_nics = bool(pprops.get("backendIPConfigurations")) or any(
                isinstance(addr, dict) and _get(addr, "properties.networkInterfaceIPConfiguration")
                for addr in pprops.get("loadBalancerBackendAddresses") or []
            )
            if has_nics:
                in_use_lost.append(pname)
        return sorted(in_use_lost)
    return []


def destructive_message(kind: str, lost: list[str]) -> str:
    joined = ", ".join(lost)
    if kind == LB:
        return (f"이 복원은 현재 NIC가 연결된 백엔드 풀을 삭제하려 하므로 안전하지 않습니다 ({joined}). "
                "연결된 NIC를 먼저 분리하거나 해당 풀이 포함된 백업을 선택하세요.")
    return (f"이 복원은 백업에 없는 서브넷을 삭제합니다 ({joined}). "
            "백업 이후 만든 서브넷을 먼저 정리하거나 새 백업을 사용하세요.")


def excluded_relations(kind: str, raw: JsonObject) -> list[JsonObject]:
    """What the snapshot contains but a restore or clone deliberately does not replay."""
    props = raw.get("properties", {}) if isinstance(raw.get("properties"), dict) else {}
    if kind == LB_POOL:
        listed = [item for item in props.get("loadBalancerBackendAddresses") or []
                  if isinstance(item, dict) and _get(item, "properties.networkInterfaceIPConfiguration")]
        nics = max(len(props.get("backendIPConfigurations") or []), len(listed))
        return [{"kind": "members", "path": "properties.backendIPConfigurations", "name": str(raw.get("name", "")),
                 "count": nics, "reason": POOL_MEMBERS_REASON}] if nics else []
    if kind != VNET:
        return []
    found: list[JsonObject] = []
    for index, peering in enumerate(props.get("virtualNetworkPeerings") or []):
        if not isinstance(peering, dict):
            continue
        remote = _get(peering, "properties.remoteVirtualNetwork.id")
        found.append({"kind": "peering", "path": f"properties.virtualNetworkPeerings[{index}]",
                      "name": str(peering.get("name", "")), "target": remote if isinstance(remote, str) else "",
                      "reason": PEERING_REASON})
    for subnet in props.get("subnets") or []:
        sprops = subnet.get("properties", {}) if isinstance(subnet, dict) else {}
        count = sum(len(sprops.get(field) or []) for field in BACKREFERENCES)
        if count:
            found.append({"kind": "attachment", "path": f"subnet:{subnet.get('name', '')}",
                          "name": str(subnet.get("name", "")), "count": count, "reason": ATTACHMENT_REASON})
    return found


def relation_of(target_id: str) -> str:
    """`required` targets cannot be shared between the original and a copy; the rest are optional."""
    try:
        return "required" if arm_identity(target_id)[0] in EXCLUSIVE_TARGETS else "optional"
    except BackupError:
        return "optional"


def exclusive_reference(body: object, copies: set[str]) -> str | None:
    """An ARM ID of a resource that only one consumer may hold, still referenced by a copy.

    ``copies`` are the lower-cased IDs of the clones themselves; references to those are fine.
    """
    for item in references(body):
        if str(item.get("path", "")).endswith("creationData.sourceResourceId"):
            continue
        if item["id"].lower() in copies:
            continue
        try:
            if arm_identity(item["id"])[0] in EXCLUSIVE_TARGETS:
                return str(item["id"])
        except BackupError:
            continue
    return None


def parse_path(path: object) -> list[tuple[str, Any]]:
    if not isinstance(path, str) or not path or len(path) > 200:
        raise BackupError("변경 경로가 올바르지 않습니다.")
    tokens: list[tuple[str, Any]] = []
    for part in path.split("."):
        match = SEGMENT.fullmatch(part)
        if not match:
            raise BackupError(f"변경 경로를 해석할 수 없습니다: {path}")
        tokens.append(("key", match[1]))
        for selector in re.findall(r"\[([^\]]+)\]", match[2]):
            if selector.isdigit():
                tokens.append(("index", int(selector)))
            elif selector.startswith("name="):
                tokens.append(("name", selector[5:].lower()))
            else:
                raise BackupError(f"목록 선택자는 [0] 또는 [name=이름] 형식이어야 합니다: {path}")
    return tokens


def _walk(node: Any, tokens: list[tuple[str, Any]], path: str, *, create: bool) -> tuple[Any, tuple[str, Any]]:
    for position, (kind, value) in enumerate(tokens[:-1]):
        node = _step(node, kind, value, path, create=create and tokens[position + 1][0] == "key")
    return node, tokens[-1]


def _step(node: Any, kind: str, value: Any, path: str, *, create: bool = False) -> Any:
    if kind == "key":
        if not isinstance(node, dict):
            raise BackupError(f"변경 경로가 객체가 아닌 값을 지나갑니다: {path}")
        if value not in node:
            if not create:
                raise BackupError(f"백업 형상에 없는 경로입니다: {path}")
            node[value] = {}
        return node[value]
    if not isinstance(node, list):
        raise BackupError(f"변경 경로가 목록이 아닌 값을 선택합니다: {path}")
    if kind == "index":
        if value >= len(node):
            raise BackupError(f"목록 범위를 벗어났습니다: {path}")
        return node[value]
    matches = [item for item in node if isinstance(item, dict) and str(item.get("name", "")).lower() == value]
    if len(matches) != 1:
        raise BackupError(f"이름으로 항목을 하나 선택하지 못했습니다: {path}")
    return matches[0]


def _check_value(value: Any, path: str) -> None:
    if isinstance(value, str) and value.lower().startswith("/subscriptions/"):
        raise BackupError(f"ARM 참조는 직접 바꿀 수 없습니다. 참조 자원을 함께 복제하세요: {path}")
    if isinstance(value, dict):
        for child in value.values():
            _check_value(child, path)
    if isinstance(value, list):
        for child in value:
            _check_value(child, path)


def _check_domain(tokens: list[tuple[str, Any]], value: Any, path: str) -> None:
    last = tokens[-1][1] if tokens[-1][0] == "key" else tokens[-2][1]
    items = value if isinstance(value, list) else [value]
    try:
        if last == "domainNameLabel" and value is not None and not LABEL.fullmatch(str(value)):
            raise ValueError
        if last in {"addressPrefix", "addressPrefixes"}:
            for item in items:
                ipaddress.ip_network(item, strict=True)
        if last == "privateIPAddress" and value is not None:
            ipaddress.ip_address(value)
        if last == "keyVaultSecretId" and value is not None:
            if not isinstance(value, str) or not re.fullmatch(
                r"https://[A-Za-z0-9.-]+/secrets/[A-Za-z0-9-]+(?:/[A-Za-z0-9]+)?", value.strip()
            ):
                raise ValueError
        if last == "backendAddresses" and value is not None:
            if not isinstance(value, list) or len(value) > 100:
                raise ValueError
            for entry in value:
                if not isinstance(entry, dict) or not set(entry) or set(entry) - {"ipAddress", "fqdn"} or len(entry) != 1:
                    raise ValueError
                if "ipAddress" in entry:
                    if not isinstance(entry["ipAddress"], str):
                        raise ValueError
                    ipaddress.ip_address(entry["ipAddress"].strip())
                elif "fqdn" in entry:
                    fqdn = entry["fqdn"]
                    if not isinstance(fqdn, str) or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?", fqdn.strip()):
                        raise ValueError
    except (ValueError, TypeError):
        raise BackupError(f"값 형식이 올바르지 않습니다 ({last}): {path}") from None


def apply_override(body: JsonObject, path: object, value: Any, kind: str = "") -> str:
    """Set (or, with ``None``, remove) one field of a clone body; returns the normalised path."""
    tokens = parse_path(path)
    text = str(path)
    if any(name in FORBIDDEN_SEGMENTS for part, name in tokens if part == "key"):
        raise BackupError(f"서버가 관리하는 필드는 바꿀 수 없습니다: {text}")
    if kind == PIP and any(name in AZURE_ASSIGNED_PIP for part, name in tokens if part == "key"):
        raise BackupError(f"Azure가 배정하거나 계산하는 값이라 지정할 수 없습니다: {text}")
    if any(kind == "key" and name == "name" for kind, name in tokens):
        raise BackupError(f"자원 이름은 path가 아니라 이름 변경 항목으로 지정하세요: {text}")
    _check_value(value, text)
    _check_domain(tokens, value, text)
    node, (kind, key) = _walk(body, tokens, text, create=value is not None)
    if kind != "key":
        raise BackupError(f"변경 경로는 필드 이름으로 끝나야 합니다: {text}")
    if not isinstance(node, dict):
        raise BackupError(f"변경 경로가 객체가 아닌 값을 지나갑니다: {text}")
    if value is None:
        node.pop(key, None)
    else:
        node[key] = deepcopy(value)
    return text


def validate_name(name: object) -> str:
    if not isinstance(name, str) or not RESOURCE_NAME.fullmatch(name):
        raise BackupError("새 이름은 영문·숫자로 시작하는 1~80자 (영문·숫자·_.-)여야 합니다.")
    return name


def normalize_clone_resource_name(
    kind: str,
    source_name: str,
    prefix: str | None,
    *,
    explicit_name: object = None,
) -> tuple[str, JsonObject | None]:
    """Validate or auto-sanitize clone resource names for Azure services with strict naming rules."""
    import hashlib

    low_kind = kind.lower()
    if explicit_name is not None:
        cleaned = validate_name(explicit_name)
        if low_kind == STORAGE_ACCOUNT and not re.fullmatch(r"^[a-z0-9]{3,24}$", cleaned):
            raise BackupError("Storage Account 이름은 하이픈 없이 영문 소문자와 숫자만 사용한 3~24자여야 합니다.")
        if low_kind == KEY_VAULT and (
            not re.fullmatch(r"^[a-zA-Z][a-zA-Z0-9-]{1,22}[a-zA-Z0-9]$", cleaned) or "--" in cleaned
        ):
            raise BackupError("Key Vault 이름은 영문자로 시작하는 3~24자(영문·숫자·단일 하이픈)여야 합니다.")
        return cleaned, None

    default_name = f"{prefix}-{source_name}" if prefix else source_name
    if low_kind == STORAGE_ACCOUNT:
        alnum = re.sub(r"[^a-z0-9]", "", default_name.lower())
        suffix = hashlib.sha256(f"{prefix or ''}:{source_name}".encode()).hexdigest()[:6]
        if len(alnum) > 24:
            sanitized = alnum[:18] + suffix
        elif len(alnum) < 3:
            sanitized = (alnum + "sa" + suffix)[:8]
        elif sanitized_needed := (alnum != default_name):
            sanitized = alnum if prefix else (alnum[:18] + suffix)
            _ = sanitized_needed
        else:
            sanitized = alnum
        if sanitized != default_name:
            return sanitized, {
                "path": "name",
                "change": "renamed",
                "reason": f"Storage Account 이름 제약(소문자·숫자 3~24자, 하이픈 불가)에 맞춰 '{sanitized}'(으)로 자동 정규화합니다.",
            }
        return sanitized, None

    if low_kind == KEY_VAULT:
        candidate = re.sub(r"-{2,}", "-", re.sub(r"[^a-zA-Z0-9-]", "-", default_name)).strip("-")
        if not candidate or not candidate[0].isalpha():
            candidate = "kv-" + candidate
        if len(candidate) > 24 or len(candidate) < 3:
            suffix = hashlib.sha256(f"{prefix or ''}:{source_name}".encode()).hexdigest()[:5]
            base = candidate[:18].rstrip("-")
            candidate = f"{base}-{suffix}"
        if candidate != default_name:
            return candidate, {
                "path": "name",
                "change": "renamed",
                "reason": f"Key Vault 이름 제약(3~24자 전역 고유 규칙)에 맞춰 '{candidate}'(으)로 자동 정규화합니다.",
            }
        return candidate, None

    if len(default_name) > 60:
        raise BackupError("Expanded clone resource name exceeds the reviewed 60-character bound")
    return default_name, None


def validate_location(location: object) -> str:
    if not isinstance(location, str) or not LOCATION_NAME.fullmatch(location.strip()):
        raise BackupError("대상 리전 형식이 올바르지 않습니다 (예: koreacentral, koreasouth).")
    return location.strip().replace(" ", "").lower()


def normalize_reference_bindings(items: object) -> dict[str, str]:
    """Validate explicit shared-infrastructure rebindings for clone mode."""
    if items is None:
        return {}
    if not isinstance(items, list) or len(items) > 50:
        raise BackupError("공유 리소스 연결 매핑(referenceBindings)은 최대 50개 목록이어야 합니다.")
    bindings: dict[str, str] = {}
    for entry in items:
        if not isinstance(entry, dict) or set(entry) - {"sourceId", "targetId"}:
            raise BackupError("공유 리소스 연결 매핑에는 sourceId와 targetId가 필요합니다.")
        source_id, target_id = entry.get("sourceId"), entry.get("targetId")
        if not isinstance(source_id, str) or not isinstance(target_id, str) or not source_id or not target_id:
            raise BackupError("공유 리소스 연결 매핑의 ARM 리소스 ID가 비어 있습니다.")
        source_kind, _, _ = arm_identity(source_id)
        target_kind, _, _ = arm_identity(target_id)
        if source_kind != target_kind:
            raise BackupError(f"공유 리소스 연결 매핑의 종류가 서로 다릅니다: {source_kind} -> {target_kind}")
        if source_kind in EXCLUSIVE_TARGETS:
            raise BackupError("1:1 전용 리소스(공용 IP 등)는 기존 리소스로 공유 연결할 수 없습니다. 함께 복제하세요.")
        if source_kind not in REBINDABLE_SHARED_TYPES:
            raise BackupError(f"지원하지 않는 공유 리소스 바인딩 종류입니다: {source_kind}")
        key = source_id.lower()
        if key in bindings and bindings[key].lower() != target_id.lower():
            raise BackupError(f"동일한 원본 참조에 서로 다른 대상이 중복 지정되었습니다: {source_id}")
        if key != target_id.lower():
            bindings[key] = target_id
    return bindings


RESERVED_SUBNET_NAMES = {
    "gatewaysubnet", "azurefirewallsubnet", "azurefirewallmanagementsubnet",
    "azurebastionsubnet", "routeserversubnet",
}
POOL_MODES = {"empty", "placeholder", "keep"}


def suggest_placeholder_ip(
    cidrs: list[str] | tuple[str, ...] = (),
    sample_ips: list[str] | tuple[str, ...] = (),
    avoid_ips: set[str] | None = None,
) -> str:
    """Pick a deterministic non-reserved private IP near the top of a subnet/VNet CIDR."""
    avoid = {ip.strip().lower() for ip in (avoid_ips or set()) if isinstance(ip, str) and ip.strip()}
    avoid.add("168.63.129.16")
    candidate_cidrs = list(cidrs)
    if not candidate_cidrs:
        for raw_ip in sample_ips:
            try:
                addr = ipaddress.ip_address(raw_ip)
            except ValueError:
                continue
            prefix = 24 if addr.version == 4 else 120
            candidate_cidrs.append(str(ipaddress.ip_network(f"{addr}/{prefix}", strict=False)))
            break
    elif sample_ips:
        parsed_samples = []
        for raw_ip in sample_ips:
            try:
                parsed_samples.append(ipaddress.ip_address(raw_ip))
            except ValueError:
                continue
        if parsed_samples:
            def _matches_sample(raw_cidr: str) -> int:
                try:
                    cnet = ipaddress.ip_network(raw_cidr, strict=False)
                except ValueError:
                    return 1
                return 0 if any(s.version == cnet.version and s in cnet for s in parsed_samples) else 1
            candidate_cidrs.sort(key=_matches_sample)
    for raw_cidr in candidate_cidrs:
        try:
            net = ipaddress.ip_network(raw_cidr, strict=False)
        except ValueError:
            continue
        if net.version == 4:
            target_net: ipaddress.IPv4Network = net
            if net.prefixlen < 24:
                matched_sub: ipaddress.IPv4Network | None = None
                for raw_ip in sample_ips:
                    try:
                        s_addr = ipaddress.ip_address(raw_ip)
                    except ValueError:
                        continue
                    if s_addr.version == 4 and s_addr in net:
                        matched_sub = ipaddress.IPv4Network(f"{s_addr}/24", strict=False)
                        break
                target_net = matched_sub or ipaddress.IPv4Network(f"{net.network_address}/24", strict=False)
            first_usable = int(target_net.network_address) + (4 if target_net.prefixlen <= 29 else 1)
            last_usable = int(target_net.broadcast_address) - (1 if target_net.prefixlen <= 30 else 0)
            if first_usable > last_usable:
                continue
            preferred_top = max(first_usable, int(target_net.broadcast_address) - 5)
            probe_order = [*range(preferred_top, first_usable - 1, -1),
                           *range(last_usable, preferred_top, -1)]
            for num in probe_order:
                cand = str(ipaddress.IPv4Address(num))
                if cand.lower() not in avoid:
                    return cand
        else:
            base_num = int(net.network_address)
            for offset in range(250, 270):
                cand6 = str(ipaddress.IPv6Address(base_num + offset))
                if ipaddress.IPv6Address(base_num + offset) in net and cand6.lower() not in avoid:
                    return cand6
    return ""


DEFERRED_PORTAL_KINDS = {
    "private-ip", "dns-label", "ssl-cert", "lb-pool", "agw-pool", "subnet-binding", "companion", "dynamic-option",
}


def normalize_deferred_portal(items: object) -> list[JsonObject]:
    """Validate explicit items whose configuration is deferred to Azure Portal after restore/clone."""
    if items is None:
        return []
    if not isinstance(items, list) or len(items) > 100:
        raise BackupError("포털 후속 설정 항목(deferredPortal)은 최대 100개 목록이어야 합니다.")
    seen: set[tuple[str, str, str]] = set()
    normalized: list[JsonObject] = []
    for entry in items:
        if not isinstance(entry, dict) or set(entry) - {"resourceId", "kind", "target"}:
            raise BackupError("포털 후속 설정 항목에는 resourceId와 kind가 필요합니다.")
        rid = entry.get("resourceId")
        kind = entry.get("kind")
        target = entry.get("target", "")
        if not isinstance(rid, str) or not rid.strip() or kind not in DEFERRED_PORTAL_KINDS or not isinstance(target, str):
            raise BackupError("포털 후속 설정 항목의 형식(resourceId, kind, target)이 올바르지 않습니다.")
        arm_identity(rid.strip())
        dedupe_key = (rid.strip().lower(), str(kind), target.strip().lower())
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        normalized.append({
            "resourceId": rid.strip(),
            "kind": str(kind),
            "target": target.strip(),
        })
    return normalized


def normalize_placeholder_ips(items: object) -> dict[str, str]:
    if items is None:
        return {}
    if not isinstance(items, dict) or len(items) > 50:
        raise BackupError("임시 백엔드 사설 IP 지정(placeholderIps)은 최대 50개 항목 객체여야 합니다.")
    normalized: dict[str, str] = {}
    for raw_key, raw_val in items.items():
        if not isinstance(raw_key, str) or not isinstance(raw_val, str):
            raise BackupError("임시 백엔드 사설 IP 지정의 키와 값은 문자열이어야 합니다.")
        parts = [part.strip() for part in raw_val.split(",") if part.strip()]
        if not parts:
            continue
        if len(parts) > 20:
            raise BackupError("백엔드 풀당 사설 IP는 최대 20개까지 지정할 수 있습니다.")
        deduped: list[str] = []
        seen_ips: set[str] = set()
        for part in parts:
            try:
                parsed = str(ipaddress.ip_address(part))
            except ValueError:
                raise BackupError(f"임시 백엔드 사설 IP 형식이 올바르지 않습니다: {part}") from None
            if parsed.lower() not in seen_ips:
                seen_ips.add(parsed.lower())
                deduped.append(parsed)
        normalized[raw_key.strip().lower()] = ", ".join(deduped)
    return normalized


def clone_hints(kind: str, body: JsonObject | None, raw: JsonObject | None = None) -> JsonObject:
    """Structured non-secret hints so the UI can surface contextual clone fields without raw JSON paths."""
    if not isinstance(body, dict):
        return {}
    hints: JsonObject = {}
    if kind == PIP:
        label = _get(body, "properties.dnsSettings.domainNameLabel")
        if isinstance(label, str) and label:
            hints["dnsLabel"] = label
    if kind in {AGW, LB}:
        frontends: list[JsonObject] = []
        frontend_ips: set[str] = set()
        first_fe_subnet = ""
        for item in _get(body, "properties.frontendIPConfigurations") or []:
            if not isinstance(item, dict) or not isinstance(item.get("properties"), dict):
                continue
            fprops = item["properties"]
            fe_sub = str(_get(fprops, "subnet.id") or "")
            if fe_sub and not first_fe_subnet:
                first_fe_subnet = fe_sub
            if isinstance(fprops.get("privateIPAddress"), str) and fprops["privateIPAddress"]:
                frontend_ips.add(fprops["privateIPAddress"])
            if (_norm(fprops.get("privateIPAllocationMethod")) == "static"
                    and isinstance(fprops.get("privateIPAddress"), str) and fprops["privateIPAddress"]):
                frontends.append({
                    "name": str(item.get("name", "")),
                    "privateIPAddress": fprops["privateIPAddress"],
                    "subnetId": fe_sub,
                    "requiresStatic": kind == AGW,
                })
        if frontends:
            for fe_entry in frontends:
                fe_entry["suggestedPrivateIp"] = suggest_placeholder_ip(
                    (), [str(fe_entry["privateIPAddress"])], avoid_ips=frontend_ips,
                )
            hints["staticFrontends"] = frontends
        if kind == LB:
            raw_pools = {
                str(p.get("name", "")).lower(): p
                for p in (_get(raw, "properties.backendAddressPools") or [] if isinstance(raw, dict) else [])
                if isinstance(p, dict)
            }
            pools_hint: list[JsonObject] = []
            for pool in _get(body, "properties.backendAddressPools") or []:
                if not isinstance(pool, dict):
                    continue
                pname = str(pool.get("name", ""))
                raw_pprops = pool.get("properties")
                pprops: JsonObject = raw_pprops if isinstance(raw_pprops, dict) else {}
                ip_members = [m for m in (pprops.get("loadBalancerBackendAddresses") or []) if isinstance(m, dict)]
                sample_ips = [
                    str(_get(m, "properties.ipAddress"))
                    for m in ip_members
                    if isinstance(_get(m, "properties.ipAddress"), str) and _get(m, "properties.ipAddress")
                ]
                rpool = raw_pools.get(pname.lower(), {})
                raw_rpprops = rpool.get("properties")
                rpprops: JsonObject = raw_rpprops if isinstance(raw_rpprops, dict) else {}
                listed_nics = [
                    a for a in (rpprops.get("loadBalancerBackendAddresses") or [])
                    if isinstance(a, dict) and _get(a, "properties.networkInterfaceIPConfiguration")
                ]
                nic_count = max(len(rpprops.get("backendIPConfigurations") or []), len(listed_nics))
                if not ip_members and not nic_count:
                    continue
                vnet_id = str(_get(pprops, "virtualNetwork.id") or "")
                subnet_id = ""
                for m in ip_members:
                    if not vnet_id and isinstance(_get(m, "properties.virtualNetwork.id"), str):
                        vnet_id = str(_get(m, "properties.virtualNetwork.id"))
                    if not subnet_id and isinstance(_get(m, "properties.subnet.id"), str):
                        subnet_id = str(_get(m, "properties.subnet.id"))
                if not subnet_id and first_fe_subnet:
                    subnet_id = first_fe_subnet
                if not vnet_id and "/subnets/" in subnet_id.lower():
                    vnet_id = subnet_id[:subnet_id.lower().index("/subnets/")]
                suggested_ip = suggest_placeholder_ip((), sample_ips, avoid_ips=frontend_ips | set(sample_ips))
                pools_hint.append({
                    "name": pname,
                    "ipCount": len(ip_members),
                    "nicCount": nic_count,
                    "sampleIps": sample_ips[:4],
                    "vnetId": vnet_id,
                    "subnetId": subnet_id,
                    "suggestedPlaceholderIp": suggested_ip,
                })
            if pools_hint:
                hints["backendPools"] = pools_hint
        if kind == AGW:
            pfx_certs = [
                str(c.get("name", ""))
                for c in (_get(body, "properties.sslCertificates") or [])
                if isinstance(c, dict)
                and not (isinstance(c.get("properties"), dict)
                         and (c["properties"].get("keyVaultSecretId") or c["properties"].get("data")))
            ]
            if pfx_certs:
                hints["pfxCertificates"] = pfx_certs
            gw_subs = [
                {"name": str(g.get("name", "")), "subnetId": str(_get(g, "properties.subnet.id") or "")}
                for g in (_get(body, "properties.gatewayIPConfigurations") or [])
                if isinstance(g, dict) and isinstance(_get(g, "properties.subnet.id"), str)
            ]
            if gw_subs:
                hints["gatewaySubnets"] = gw_subs
            agw_pools: list[JsonObject] = []
            for pool in _get(body, "properties.backendAddressPools") or []:
                if not isinstance(pool, dict) or not isinstance(pool.get("name"), str) or not pool["name"]:
                    continue
                raw_pprops = pool.get("properties")
                pprops_agw: JsonObject = raw_pprops if isinstance(raw_pprops, dict) else {}
                targets: list[str] = []
                for addr in pprops_agw.get("backendAddresses") or []:
                    if not isinstance(addr, dict):
                        continue
                    if isinstance(addr.get("ipAddress"), str) and addr["ipAddress"]:
                        targets.append(addr["ipAddress"])
                    elif isinstance(addr.get("fqdn"), str) and addr["fqdn"]:
                        targets.append(addr["fqdn"])
                if targets:
                    agw_pools.append({"name": pool["name"], "targets": targets})
            if agw_pools:
                hints["agwBackendPools"] = agw_pools
    if kind == NIC:
        nic_frontends: list[JsonObject] = []
        nic_ips: set[str] = set()
        for item in _get(body, "properties.ipConfigurations") or []:
            if not isinstance(item, dict) or not isinstance(item.get("properties"), dict):
                continue
            ip_props = item["properties"]
            raw_ip = ip_props.get("privateIPAddress")
            if isinstance(raw_ip, str) and raw_ip:
                nic_ips.add(raw_ip)
            if _norm(ip_props.get("privateIPAllocationMethod")) == "static" and isinstance(raw_ip, str) and raw_ip:
                nic_frontends.append({
                    "name": str(item.get("name", "")),
                    "privateIPAddress": raw_ip,
                    "subnetId": str(_get(ip_props, "subnet.id") or ""),
                    "requiresStatic": False,
                    "collectionField": "ipConfigurations",
                })
        if nic_frontends:
            for entry in nic_frontends:
                entry["suggestedPrivateIp"] = suggest_placeholder_ip(
                    (), [str(entry["privateIPAddress"])], avoid_ips=nic_ips,
                )
            hints["staticFrontends"] = nic_frontends
    if kind == VM:
        admin_user = _get(body, "properties.osProfile.adminUsername")
        if isinstance(admin_user, str) and admin_user:
            hints["vmAdminUsername"] = admin_user
    if kind == AKS:
        node_rg = _get(body, "properties.nodeResourceGroup")
        if isinstance(node_rg, str) and node_rg:
            hints["aksNodeResourceGroup"] = node_rg
    if kind == STORAGE_ACCOUNT:
        hints["globalUniqueNaming"] = {
            "domainSuffix": ".blob.core.windows.net",
            "rule": "Azure 전체에서 유일해야 하며 영문 소문자·숫자 3~24자만 허용됩니다(하이픈 자동 제거).",
        }
    elif kind == KEY_VAULT:
        hints["globalUniqueNaming"] = {
            "domainSuffix": ".vault.azure.net",
            "rule": "Azure 전체에서 유일해야 하며 영문으로 시작하는 3~24자(영문·숫자·단일 하이픈)여야 합니다.",
        }
    elif kind == WEB_SITE:
        hints["globalUniqueNaming"] = {
            "domainSuffix": ".azurewebsites.net",
            "rule": "전역 기본 호스트명(*.azurewebsites.net) 충돌을 피하기 위해 고유한 웹 앱 이름이 필요합니다.",
        }
    return hints


def reconcile_clone_subnet_ips(
    kind: str, body: JsonObject, subnet_prefixes: dict[str, list[str]],
    overridden: set[str], adjustments: list[JsonObject],
) -> None:
    """Reconcile LB/AGW static frontend IPs against live bound/shared subnet CIDRs."""
    if kind not in {LB, AGW}:
        return
    used_ips = {
        str(_get(item, "properties.privateIPAddress")).lower()
        for item in (_get(body, "properties.frontendIPConfigurations") or [])
        if isinstance(item, dict) and isinstance(_get(item, "properties.privateIPAddress"), str)
    }
    for adj in adjustments:
        if not adj.get("autoFrontendIp"):
            continue
        adj.pop("autoFrontendIp", None)
        orig_ip = str(adj.pop("origIp", "") or "")
        sub_id = str(adj.pop("subnetId", "") or "").lower()
        fe_name = str(adj.pop("frontendName", "") or "")
        cidrs = subnet_prefixes.get(sub_id) or []
        if not cidrs:
            continue
        for item in _get(body, "properties.frontendIPConfigurations") or []:
            if not isinstance(item, dict) or str(item.get("name", "")).lower() != fe_name.lower():
                continue
            fprops = item.get("properties")
            if not isinstance(fprops, dict):
                continue
            current_temp = str(fprops.get("privateIPAddress") or "")
            avoid = (used_ips - {current_temp.lower()}) | ({orig_ip.lower()} if orig_ip else set())
            refined = suggest_placeholder_ip(cidrs, [orig_ip] if orig_ip else (), avoid_ips=avoid)
            if refined:
                used_ips.discard(current_temp.lower())
                used_ips.add(refined.lower())
                fprops["privateIPAddress"] = refined
                adj["reason"] = (
                    f"복원·복제 완료 후 Azure 포털(프런트엔드 IP 구성 '{item.get('name')}')에서 직접 변경하도록 "
                    f"대상 서브넷 대역 내 임시 정적 사설 IP({refined})로 먼저 생성합니다."
                )
    if kind != LB:
        return
    for item in _get(body, "properties.frontendIPConfigurations") or []:
        if not isinstance(item, dict) or not isinstance(item.get("properties"), dict):
            continue
        fprops = item["properties"]
        if _norm(fprops.get("privateIPAllocationMethod")) != "static":
            continue
        name = str(item.get("name", ""))
        ip_path = f"properties.frontendIPConfigurations[name={name}].properties.privateIPAddress"
        if ip_path in overridden:
            continue
        raw_ip = fprops.get("privateIPAddress")
        subnet_id = str(_get(fprops, "subnet.id") or "").lower()
        cidrs = subnet_prefixes.get(subnet_id) or []
        if not isinstance(raw_ip, str) or not cidrs:
            continue
        try:
            addr = ipaddress.ip_address(raw_ip)
            networks = [ipaddress.ip_network(cidr, strict=False) for cidr in cidrs]
        except ValueError:
            continue
        if not any(addr.version == net.version and addr in net for net in networks):
            fprops["privateIPAllocationMethod"] = "Dynamic"
            fprops.pop("privateIPAddress", None)
            adjustments.append({
                "path": ip_path,
                "change": "dynamic",
                "reason": f"원본 정적 사설 IP({raw_ip})가 연결할 대상 서브넷 대역({', '.join(cidrs)}) 밖이어서 동적 배정으로 자동 전환합니다.",
            })


def validate_subnet_ips(kind: str, body: JsonObject, subnet_prefixes: dict[str, list[str]]) -> None:
    """Verify static frontend private IPs belong to the bound/shared subnet CIDR when known."""
    if kind not in {AGW, LB}:
        return
    for item in _get(body, "properties.frontendIPConfigurations") or []:
        if not isinstance(item, dict) or not isinstance(item.get("properties"), dict):
            continue
        fprops = item["properties"]
        if _norm(fprops.get("privateIPAllocationMethod")) != "static":
            continue
        raw_ip = fprops.get("privateIPAddress")
        subnet_id = str(_get(fprops, "subnet.id") or "").lower()
        cidrs = subnet_prefixes.get(subnet_id)
        if not isinstance(raw_ip, str) or not cidrs:
            continue
        addr = ipaddress.ip_address(raw_ip)
        networks = [ipaddress.ip_network(cidr, strict=False) for cidr in cidrs]
        matching = [net for net in networks if addr.version == net.version and addr in net]
        if not matching:
            raise BackupError(
                f"프런트엔드 '{item.get('name')}'의 정적 사설 IP({raw_ip})가 대상 서브넷 대역({', '.join(cidrs)}) 밖에 있습니다."
            )
        for net in matching:
            if net.version == 4 and net.prefixlen <= 29 and addr in {net.network_address, net.broadcast_address}:
                raise BackupError(
                    f"프런트엔드 '{item.get('name')}'의 정적 사설 IP({raw_ip})는 서브넷 예약 주소(네트워크/브로드캐스트)여서 사용할 수 없습니다."
                )


def drop_cross_boundary_pool_vnet(
    kind: str, body: JsonObject, *, target_subscription: str, target_location: str,
    cloned_or_rebound: set[str], adjustments: list[JsonObject], source_location: str = "",
) -> None:
    """An empty cloned LB backend pool should not retain an un-rebound foreign-subscription/region VNet."""
    if kind not in {LB, LB_POOL}:
        return
    pools = [(pool, f"properties.backendAddressPools[name={pool.get('name', '')}]")
             for pool in _get(body, "properties.backendAddressPools") or [] if isinstance(pool, dict)
             ] if kind == LB else [(body, "")]
    location_moved = bool(source_location and target_location and _norm(source_location) != _norm(target_location))
    for pool, base in pools:
        pprops = pool.get("properties")
        if not isinstance(pprops, dict) or pprops.get("loadBalancerBackendAddresses"):
            continue
        vnet_id = _get(pprops, "virtualNetwork.id")
        if not isinstance(vnet_id, str) or vnet_id.lower() in cloned_or_rebound:
            continue
        parts = vnet_id.split("/")
        vnet_sub = parts[2].lower() if len(parts) > 2 else ""
        if (target_subscription and vnet_sub and vnet_sub != target_subscription.lower()) or location_moved:
            pprops.pop("virtualNetwork", None)
            path = (base + "." if base else "") + "properties.virtualNetwork"
            adjustments.append({
                "path": path, "change": "dropped",
                "reason": "비어 있는 새 백엔드 풀이 원본 구독·리전의 VNet에 묶이지 않도록 기존 VNet 참조를 제외합니다.",
            })


def adjust_clone(
    kind: str, source: JsonObject, body: JsonObject, overridden: set[str], *,
    backend_pool_mode: str = "empty",
    placeholder_ips: dict[str, str] | None = None,
    owner_key: str = "",
    resource_name: str = "",
    fallback_vnet_id: str = "",
    effective_location: str = "",
    target_subscription: str = "",
    source_location: str = "",
    source_id: str = "",
    cloned_or_rebound: set[str] | None = None,
    deferred_private_ips: set[tuple[str, str]] | None = None,
    deferred_lb_pools: set[tuple[str, str]] | None = None,
    deferred_agw_pools: set[tuple[str, str]] | None = None,
) -> tuple[list[JsonObject], list[str]]:
    """Drop or reshape values that would collide with the original; returns (adjustments, warnings)."""
    adjustments: list[JsonObject] = []
    warnings: list[str] = []
    props = body.get("properties")
    if not isinstance(props, dict):
        return adjustments, warnings
    if (kind == PIP and isinstance(props.get("dnsSettings"), dict) and "reverseFqdn" in props["dnsSettings"]
            and "properties.dnsSettings.reverseFqdn" not in overridden):
        props["dnsSettings"].pop("reverseFqdn")
        if not props["dnsSettings"]:
            props.pop("dnsSettings", None)
        adjustments.append({"path": "properties.dnsSettings.reverseFqdn", "change": "dropped",
                            "reason": "역방향 FQDN은 원본 FQDN을 가리켜 복제본에서는 확인에 실패합니다."})
    if kind == AFD_ENDPOINT and "properties.autoGeneratedDomainNameLabelScope" not in overridden:
        # By default a tenant derives the host name from the endpoint name, so the original's name is already taken.
        props["autoGeneratedDomainNameLabelScope"] = "NoReuse"
        adjustments.append({"path": "properties.hostName", "change": "renamed",
                            "reason": "기본 도메인(azurefd.net)은 원본과 함께 쓸 수 없어 새 호스트 이름을 발급받습니다."})
    if kind in {LB, AGW}:
        _adjust_frontends(
            kind, source, body, overridden, adjustments,
            owner_key=owner_key, deferred_private_ips=deferred_private_ips or set(),
        )
    if kind == NIC:
        nic_sources = {
            str(item.get("name", "")).lower(): item
            for item in (_get(source, "properties.ipConfigurations") or [])
            if isinstance(item, dict)
        }
        deferred_set = deferred_private_ips or set()
        for ip_cfg in props.get("ipConfigurations") or []:
            if not isinstance(ip_cfg, dict) or not isinstance(ip_cfg.get("properties"), dict):
                continue
            ip_props = ip_cfg["properties"]
            cname = str(ip_cfg.get("name", ""))
            cpath = f"properties.ipConfigurations[name={cname}].properties"
            if "privateIPAddress" not in ip_props:
                continue
            origin_props = nic_sources.get(cname.lower(), {}).get("properties", {})
            static = _norm(ip_props.get("privateIPAllocationMethod")) == "static"
            shared_subnet = (
                str(_get(ip_props, "subnet.id") or "").lower()
                == str(_get(origin_props, "subnet.id") or "").lower()
            )
            is_deferred = (owner_key, cname.lower()) in deferred_set or (owner_key, "*") in deferred_set
            if not static:
                ip_props.pop("privateIPAddress", None)
                adjustments.append({
                    "path": cpath + ".privateIPAddress",
                    "change": "dropped",
                    "reason": "동적 사설 IP의 현재 주소는 Azure가 배정한 값이라 복제 NIC에서 새로 배정받습니다.",
                })
            elif is_deferred:
                ip_props["privateIPAllocationMethod"] = "Dynamic"
                ip_props.pop("privateIPAddress", None)
                adjustments.append({
                    "path": cpath + ".privateIPAddress",
                    "change": "deferred-portal",
                    "portalTodo": True,
                    "reason": f"복제 완료 후 Azure 포털(네트워크 인터페이스 IP 구성 '{cname}')에서 정적 사설 IP를 직접 설정하도록 동적 배정으로 먼저 생성합니다.",
                })
            elif shared_subnet and ip_props.get("privateIPAddress") == origin_props.get("privateIPAddress"):
                if cpath + ".privateIPAddress" in overridden:
                    raise BackupError(
                        f"{cpath}: 지정한 정적 사설 IP({ip_props.get('privateIPAddress')})가 원본과 같은 서브넷에서 겹칩니다."
                    )
                ip_props["privateIPAllocationMethod"] = "Dynamic"
                ip_props.pop("privateIPAddress", None)
                adjustments.append({
                    "path": cpath + ".privateIPAddress",
                    "change": "dynamic",
                    "reason": "같은 서브넷에서 원본 NIC의 정적 사설 IP와 겹치지 않도록 동적 배정으로 바꿉니다.",
                })
    if kind == DISK and "properties.creationData.createOption" not in overridden:
        creation = props.setdefault("creationData", {})
        if isinstance(creation, dict):
            source_parts = source_id.split("/") if source_id else []
            source_sub = source_parts[2].lower() if len(source_parts) > 2 else ""
            same_sub = bool(source_sub and target_subscription and source_sub == target_subscription.lower())
            same_loc = not (source_location and effective_location and _norm(source_location) != _norm(effective_location))
            if source_id and same_sub and same_loc and _norm(creation.get("createOption")) != "empty":
                creation.clear()
                creation["createOption"] = "Copy"
                creation["sourceResourceId"] = source_id
                adjustments.append({
                    "path": "properties.creationData",
                    "change": "overridden",
                    "reason": "원본 관리 디스크의 복제본(Copy)으로 새 디스크를 생성하도록 creationData를 전환합니다.",
                })
            elif _norm(creation.get("createOption")) not in {"empty", ""}:
                creation.clear()
                creation["createOption"] = "Empty"
                adjustments.append({
                    "path": "properties.creationData.createOption",
                    "change": "overridden",
                    "reason": "구독·리전 경계를 넘는 복제에서는 디스크 스냅샷 내보내기 없이 직접 Copy할 수 없어 동일 크기의 빈 디스크(Empty)로 생성합니다.",
                })
                warnings.append("타 구독·리전 복제 디스크는 동일 용량의 빈 관리 디스크(Empty)로 생성됩니다.")
    if kind == VM:
        os_disk = _get(props, "storageProfile.osDisk")
        raw_managed_id = str(_get(os_disk, "managedDisk.id") or "") if isinstance(os_disk, dict) else ""
        managed_id = raw_managed_id.lower()
        has_pw = "properties.osProfile.adminPassword" in overridden or bool(_get(props, "osProfile.adminPassword"))
        if isinstance(os_disk, dict) and managed_id and managed_id in (cloned_or_rebound or set()) and not has_pw:
            os_disk["createOption"] = "Attach"
            os_disk["name"] = raw_managed_id.rsplit("/", 1)[-1]
            os_disk.pop("diskSizeGB", None)
            os_disk.pop("osDiskSizeGB", None)
            if isinstance(props.get("storageProfile"), dict):
                props["storageProfile"].pop("imageReference", None)
            if "osProfile" in props:
                props.pop("osProfile", None)
                adjustments.append({
                    "path": "properties.storageProfile.osDisk.createOption",
                    "change": "overridden",
                    "reason": "함께 복제된 OS 관리 디스크를 연결(Attach)해 부팅하므로 기존 OS 디스크 이미지를 그대로 사용하고 osProfile을 생략합니다.",
                })
    if kind == AKS and "properties.nodeResourceGroup" not in overridden and "nodeResourceGroup" in props:
        props.pop("nodeResourceGroup", None)
        adjustments.append({
            "path": "properties.nodeResourceGroup",
            "change": "dropped",
            "reason": "원본 AKS 클러스터의 노드 리소스 그룹과 충돌하지 않도록 Azure가 새 노드 리소스 그룹을 자동 생성하게 비워 둡니다.",
        })
    if kind == WEB_SITE and "properties.hostNameSslStates" not in overridden and "hostNameSslStates" in props:
        props.pop("hostNameSslStates", None)
        adjustments.append({
            "path": "properties.hostNameSslStates",
            "change": "dropped",
            "reason": "원본 웹 앱의 기본·사용자 지정 도메인 호스트명 충돌을 막기 위해 복제 웹 앱의 기본 호스트명으로 새로 구성합니다.",
        })
    if kind == AGW and deferred_agw_pools:
        for pool in props.get("backendAddressPools") or []:
            if not isinstance(pool, dict) or not isinstance(pool.get("properties"), dict):
                continue
            pname = str(pool.get("name", ""))
            if (owner_key, pname.lower()) in deferred_agw_pools or (owner_key, "*") in deferred_agw_pools:
                pool["properties"].pop("backendAddresses", None)
                adjustments.append({
                    "path": f"properties.backendAddressPools[name={pname}].properties.backendAddresses",
                    "change": "deferred-portal",
                    "portalTodo": True,
                    "reason": f"복제 완료 후 Azure 포털(백엔드 풀 '{pname}')에서 대상 서버 IP·FQDN을 직접 입력하도록 빈 백엔드 풀로 먼저 생성합니다.",
                })
    if kind in {LB, LB_POOL}:
        _new_pools(
            kind, body, adjustments, warnings,
            mode=backend_pool_mode,
            placeholder_ips=placeholder_ips or {},
            owner_key=owner_key,
            resource_name=resource_name,
            fallback_vnet_id=fallback_vnet_id,
            effective_location=effective_location,
            target_subscription=target_subscription,
            source_location=source_location,
            cloned_or_rebound=cloned_or_rebound or set(),
            deferred_lb_pools=deferred_lb_pools or set(),
        )
    if kind == VNET:
        _check_vnet(body)
        if _get(source, "properties.addressSpace.addressPrefixes") == _get(props, "addressSpace.addressPrefixes"):
            warnings.append("원본과 주소 공간이 같아 원본(및 원본과 연결된 네트워크)과는 피어링·연결할 수 없습니다. "
                            "필요하면 properties.addressSpace.addressPrefixes와 서브넷 주소를 바꾸세요.")
    return adjustments, warnings


POOL_REASON = ("백엔드 풀은 자기 Load Balancer 안에서만 존재하고 다른 Load Balancer와 공유되지 않으므로 복제본이 새 풀을 갖습니다. "
               "멤버(NIC·IP 주소)는 NIC 쪽 설정이고 원본 풀에 이미 연결돼 있어 따라오지 않으니, 새 풀은 비워 두고 필요한 멤버를 따로 연결하세요.")


def _resolve_pool_vnet(pprops: JsonObject, members: list[JsonObject], fallback_vnet_id: str) -> str:
    vnet_id = _get(pprops, "virtualNetwork.id")
    if isinstance(vnet_id, str) and vnet_id:
        return vnet_id
    for item in members:
        mvnet = _get(item, "properties.virtualNetwork.id")
        if isinstance(mvnet, str) and mvnet:
            return mvnet
        msub = _get(item, "properties.subnet.id")
        if isinstance(msub, str) and "/subnets/" in msub.lower():
            return msub[:msub.lower().index("/subnets/")]
    return fallback_vnet_id


def _new_pools(
    kind: str, body: JsonObject, adjustments: list[JsonObject], warnings: list[str] | None = None, *,
    mode: str = "empty", placeholder_ips: dict[str, str] | None = None,
    owner_key: str = "", resource_name: str = "", fallback_vnet_id: str = "", effective_location: str = "",
    target_subscription: str = "", source_location: str = "", cloned_or_rebound: set[str] | None = None,
    deferred_lb_pools: set[tuple[str, str]] | None = None,
) -> None:
    """Transform cloned backend pools according to ``mode`` ('empty', 'placeholder', or 'keep')."""
    if mode not in POOL_MODES:
        raise BackupError(f"지원하지 않는 백엔드 풀 복제 방식입니다: {mode}")
    custom_ips = placeholder_ips or {}
    bound_set = cloned_or_rebound or set()
    deferred_set = deferred_lb_pools or set()
    location_moved = bool(source_location and effective_location and _norm(source_location) != _norm(effective_location))
    fe_ips = {
        str(_get(fe, "properties.privateIPAddress"))
        for fe in (_get(body, "properties.frontendIPConfigurations") or [])
        if isinstance(fe, dict) and isinstance(_get(fe, "properties.privateIPAddress"), str)
    }
    if not fallback_vnet_id and kind == LB:
        for fe in _get(body, "properties.frontendIPConfigurations") or []:
            fe_sub = _get(fe, "properties.subnet.id") if isinstance(fe, dict) else None
            if isinstance(fe_sub, str) and "/subnets/" in fe_sub.lower():
                fallback_vnet_id = fe_sub[:fe_sub.lower().index("/subnets/")]
                break
    pools = [(pool, str(pool.get("name", "")), f"properties.backendAddressPools[name={pool.get('name', '')}]")
             for pool in _get(body, "properties.backendAddressPools") or [] if isinstance(pool, dict)
             ] if kind == LB else [(body, str(body.get("name") or resource_name or ""), "")]
    for pool, pool_name, base in pools:
        pprops = pool.get("properties")
        if not isinstance(pprops, dict):
            continue
        pprops.pop("backendIPConfigurations", None)
        if effective_location and isinstance(pprops.get("location"), str) and pprops["location"].lower() != "global":
            pprops["location"] = effective_location
        raw_members = pprops.get("loadBalancerBackendAddresses")
        members = [m for m in raw_members if isinstance(m, dict)] if isinstance(raw_members, list) else []
        path = (base + "." if base else "") + "properties.loadBalancerBackendAddresses"

        if (owner_key, pool_name.lower()) in deferred_set or (owner_key, "*") in deferred_set:
            pprops.pop("loadBalancerBackendAddresses", None)
            if not pprops.get("syncMode"):
                pprops.pop("location", None)
            adjustments.append({
                "path": path,
                "change": "deferred-portal",
                "portalTodo": True,
                "reason": f"복제 완료 후 Azure 포털(백엔드 풀 '{pool_name or 'backendPool'}')에서 대상 VM·NIC 또는 IP 주소를 직접 연결하도록 빈 백엔드 풀로 먼저 생성합니다.",
            })
            continue

        if mode == "keep":
            if members and warnings is not None:
                warnings.append(
                    f"{pool_name or 'backendPool'}: 원본 백엔드 IP 주소 {len(members)}개를 그대로 유지합니다. "
                    "해당 IP가 원본 Load Balancer의 NIC/VMSS에 이미 연결돼 있으면 Azure에서 중복 연결을 거부할 수 있습니다."
                )
            continue

        if mode == "placeholder":
            vnet_id = _resolve_pool_vnet(pprops, members, fallback_vnet_id)
            vnet_parts = vnet_id.split("/") if vnet_id else []
            vnet_sub = vnet_parts[2].lower() if len(vnet_parts) > 2 else ""
            cross_unrebound = bool(
                vnet_id
                and vnet_id.lower() not in bound_set
                and ((target_subscription and vnet_sub and vnet_sub != target_subscription.lower()) or location_moved)
            )
            orig_ips = [
                str(_get(m, "properties.ipAddress"))
                for m in members
                if isinstance(_get(m, "properties.ipAddress"), str) and _get(m, "properties.ipAddress")
            ]
            lookup_keys = [
                f"{owner_key}::{pool_name.lower()}" if owner_key and pool_name else "",
                owner_key if kind == LB_POOL else "",
                pool_name.lower(),
            ]
            explicit_ip = next((custom_ips[k] for k in lookup_keys if k and k in custom_ips), "")
            explicit_list = [part.strip() for part in explicit_ip.split(",") if part.strip()] if explicit_ip else []
            chosen_ip = (explicit_list[0] if explicit_list else "") or suggest_placeholder_ip((), orig_ips, avoid_ips=fe_ips | set(orig_ips))
            if vnet_id and not cross_unrebound and (explicit_list or members):
                ip_values = explicit_list or [chosen_ip or "10.0.0.250"]
                has_sync = bool(pprops.get("syncMode"))
                if not has_sync:
                    pprops.pop("virtualNetwork", None)
                pprops["loadBalancerBackendAddresses"] = [
                    {
                        "name": f"placeholder-{idx + 1}",
                        "properties": {
                            "ipAddress": ip_val,
                            **({} if has_sync else {"virtualNetwork": {"id": vnet_id}}),
                        },
                    }
                    for idx, ip_val in enumerate(ip_values)
                ]
                joined_ips = ", ".join(ip_values)
                adjustments.append({
                    "path": path,
                    "change": "overridden" if explicit_list and len(explicit_list) > 1 else "placeholder",
                    "autoPlaceholder": not bool(explicit_list),
                    "vnetId": vnet_id,
                    "avoidIps": sorted(fe_ips | set(orig_ips)),
                    "reason": (
                        f"복제 시 지정한 사설 IP({joined_ips}) {len(ip_values)}개로 백엔드 풀을 구성합니다."
                        if len(ip_values) > 1
                        else (
                            f"원본 백엔드 멤버({len(members)}개)와의 충돌 없이 복제가 완료되도록 "
                            f"임시 샘플 사설 IP({joined_ips}) 1개로 백엔드 풀을 채웁니다. 복제 후 실제 대상 IP·NIC로 교체하세요."
                        )
                    ),
                })
                continue

        pprops.pop("loadBalancerBackendAddresses", None)
        if not pprops.get("syncMode"):
            pprops.pop("location", None)
        if members:
            adjustments.append({"path": path, "change": "dropped", "reason":
                                f"IP 주소 멤버 {len(members)}개를 새 풀에 넣지 않습니다. " + POOL_REASON})


def refine_placeholder_pool_ips(
    actions: list[JsonObject], vnet_cidrs: dict[str, list[str]],
) -> None:
    """Validate or refine auto-generated placeholder backend pool IPs against live Azure VNet/Subnet CIDRs."""
    resolved_by_pool: dict[tuple[str, str], str] = {}
    for action in actions:
        kind = action.get("resourceType")
        if kind not in {LB, LB_POOL}:
            continue
        body = action.get("body")
        if not isinstance(body, dict):
            continue
        lb_id = (action["resourceId"] if kind == LB else action["resourceId"].rsplit("/backendAddressPools/", 1)[0]).lower()
        for adj in action.get("adjustments", []):
            if adj.get("change") not in {"placeholder", "overridden"} or "vnetId" not in adj:
                continue
            vnet_id = str(adj.pop("vnetId", "") or "").lower()
            auto_pick = bool(adj.pop("autoPlaceholder", False))
            avoid_ips = set(adj.pop("avoidIps", []) or [])
            cidrs = vnet_cidrs.get(vnet_id) or []
            path = str(adj.get("path", ""))
            if kind == LB and path.startswith("properties.backendAddressPools[name="):
                pname = path.split("[name=", 1)[1].split("]", 1)[0]
                pools = [p for p in (_get(body, "properties.backendAddressPools") or [])
                         if isinstance(p, dict) and str(p.get("name", "")).lower() == pname.lower()]
                pool = pools[0] if pools else None
            else:
                pname = action.get("name", "")
                pool = body
            if not isinstance(pool, dict):
                continue
            addrs = _get(pool, "properties.loadBalancerBackendAddresses")
            if not isinstance(addrs, list) or not addrs or not isinstance(addrs[0], dict):
                continue
            if not cidrs:
                continue
            nets = [ipaddress.ip_network(c, strict=False) for c in cidrs]
            if len(addrs) > 1:
                for addr_entry in addrs:
                    ep = addr_entry.get("properties") if isinstance(addr_entry, dict) else None
                    raw_member_ip = ep.get("ipAddress") if isinstance(ep, dict) else None
                    if not isinstance(raw_member_ip, str):
                        continue
                    m_obj = ipaddress.ip_address(raw_member_ip)
                    valid_member = any(
                        m_obj.version == n.version and m_obj in n
                        and not (n.version == 4 and n.prefixlen <= 29
                                 and int(m_obj) in {*range(int(n.network_address), int(n.network_address) + 4),
                                                    int(n.broadcast_address)})
                        for n in nets
                    )
                    if not valid_member:
                        raise BackupError(
                            f"백엔드 풀 '{pname}'의 지정 사설 IP({raw_member_ip})가 대상 가상 네트워크 사용 가능 대역({', '.join(cidrs)}) 밖에 있거나 예약 주소입니다."
                        )
                continue
            aprops = addrs[0].get("properties")
            if not isinstance(aprops, dict) or not isinstance(aprops.get("ipAddress"), str):
                continue
            current_ip = aprops["ipAddress"]
            addr_obj = ipaddress.ip_address(current_ip)
            in_range = any(
                addr_obj.version == n.version and addr_obj in n
                and not (n.version == 4 and n.prefixlen <= 29
                         and int(addr_obj) in {*range(int(n.network_address), int(n.network_address) + 4),
                                               int(n.broadcast_address)})
                for n in nets
            )
            pool_key = (lb_id, str(pname).lower())
            if pool_key in resolved_by_pool:
                new_ip = resolved_by_pool[pool_key]
                aprops["ipAddress"] = new_ip
                adj["reason"] = re.sub(r"\([0-9a-fA-F:.]+\)", f"({new_ip})", str(adj.get("reason", "")), count=1)
                continue
            if not in_range:
                if not auto_pick:
                    raise BackupError(
                        f"백엔드 풀 '{pname}'의 임시 사설 IP({current_ip})가 대상 가상 네트워크 사용 가능 대역({', '.join(cidrs)}) 밖에 있거나 예약 주소입니다."
                    )
                refined = suggest_placeholder_ip(cidrs, (), avoid_ips=avoid_ips)
                if not refined:
                    raise BackupError(
                        f"백엔드 풀 '{pname}'의 대상 가상 네트워크({', '.join(cidrs)})에서 사용할 수 있는 임시 사설 IP를 찾지 못했습니다. 빈 백엔드 풀 방식을 선택하거나 직접 IP를 지정하세요."
                    )
                aprops["ipAddress"] = refined
                resolved_by_pool[pool_key] = refined
                adj["reason"] = re.sub(r"\([0-9a-fA-F:.]+\)", f"({refined})", str(adj.get("reason", "")), count=1)
            else:
                resolved_by_pool[pool_key] = current_ip


def _adjust_frontends(
    kind: str, source: JsonObject, body: JsonObject, overridden: set[str],
    adjustments: list[JsonObject], *, owner_key: str = "",
    deferred_private_ips: set[tuple[str, str]] | None = None,
) -> None:
    deferred_set = deferred_private_ips or set()
    sources = {str(item.get("name", "")).lower(): item for item in _get(source, "properties.frontendIPConfigurations") or []
               if isinstance(item, dict)}
    all_fe_ips = {
        str(_get(item, "properties.privateIPAddress"))
        for item in (_get(body, "properties.frontendIPConfigurations") or [])
        if isinstance(item, dict) and isinstance(_get(item, "properties.privateIPAddress"), str)
    }
    for frontend in _get(body, "properties.frontendIPConfigurations") or []:
        if not isinstance(frontend, dict) or not isinstance(frontend.get("properties"), dict):
            continue
        fprops, name = frontend["properties"], str(frontend.get("name", ""))
        path = f"properties.frontendIPConfigurations[name={name}].properties"
        is_deferred = (owner_key, name.lower()) in deferred_set or (owner_key, "*") in deferred_set
        if "privateIPAddress" not in fprops:
            continue
        origin = sources.get(name.lower(), {}).get("properties", {})
        static = str(fprops.get("privateIPAllocationMethod", "")).lower() == "static"
        shared_subnet = (str(_get(fprops, "subnet.id") or "").lower()
                         == str(_get(origin, "subnet.id") or "").lower())
        if not static:
            fprops.pop("privateIPAddress")
            adjustments.append({"path": path + ".privateIPAddress", "change": "dropped",
                                "reason": "동적 사설 IP의 현재 주소는 Azure가 배정한 값이라 복제본에서 새로 배정받습니다."})
        elif is_deferred:
            orig_ip = str(fprops.get("privateIPAddress") or "")
            if kind == AGW:
                temp_ip = suggest_placeholder_ip((), [orig_ip] if orig_ip else (), avoid_ips=all_fe_ips | ({orig_ip} if orig_ip else set())) or "10.0.0.250"
                all_fe_ips.add(temp_ip)
                fprops["privateIPAddress"] = temp_ip
                adjustments.append({
                    "path": path + ".privateIPAddress",
                    "change": "deferred-portal",
                    "portalTodo": True,
                    "autoFrontendIp": True,
                    "origIp": orig_ip,
                    "frontendName": name,
                    "subnetId": str(_get(fprops, "subnet.id") or ""),
                    "reason": (
                        f"복원·복제 완료 후 Azure 포털(프런트엔드 IP 구성 '{name}')에서 직접 변경하도록 "
                        f"충돌 없는 임시 정적 사설 IP({temp_ip})로 먼저 생성합니다."
                    ),
                })
            else:
                fprops["privateIPAllocationMethod"] = "Dynamic"
                fprops.pop("privateIPAddress", None)
                adjustments.append({
                    "path": path + ".privateIPAddress",
                    "change": "deferred-portal",
                    "portalTodo": True,
                    "reason": f"복원·복제 완료 후 Azure 포털(프런트엔드 IP 구성 '{name}')에서 정적 사설 IP를 직접 설정하도록 동적 배정으로 먼저 생성합니다.",
                })
        elif shared_subnet and fprops.get("privateIPAddress") == origin.get("privateIPAddress"):
            if path + ".privateIPAddress" in overridden:
                raise BackupError(
                    f"{path}: 지정한 정적 사설 IP({fprops.get('privateIPAddress')})가 원본과 같은 서브넷에서 겹칩니다. 다른 주소를 지정하세요.")
            if kind == AGW:
                raise BackupError(
                    f"{path}: 정적 사설 IP가 원본과 같은 서브넷에서 겹칩니다. Application Gateway v2는 정적 주소가 필요하므로 "
                    f"새 주소를 {path}.privateIPAddress 변경 항목으로 지정하세요.")
            fprops["privateIPAllocationMethod"] = "Dynamic"
            fprops.pop("privateIPAddress")
            adjustments.append({"path": path + ".privateIPAddress", "change": "dynamic",
                                "reason": "정적 사설 IP는 서브넷 안에서 하나만 쓸 수 있어 원본과 겹칩니다. 동적 배정으로 바꿉니다."})


def preserve_in_use_children(kind: str, body: JsonObject, live: JsonObject, lost: list[str]) -> list[JsonObject]:
    """Keep post-backup live subnets or NIC-attached LB pools in place instead of deleting or blocking."""
    lost_keys = {name.lower() for name in lost}
    report: list[JsonObject] = []
    if kind == LB:
        live_pools = [deepcopy(pool) for pool in _get(live, "properties.backendAddressPools") or []
                      if isinstance(pool, dict) and str(pool.get("name", "")).lower() in lost_keys]
        if live_pools:
            pools = body.setdefault("properties", {}).setdefault("backendAddressPools", [])
            existing = {str(p.get("name", "")).lower() for p in pools if isinstance(p, dict)}
            for pool in live_pools:
                pname = str(pool.get("name", ""))
                if pname.lower() not in existing:
                    pool_props = pool.get("properties")
                    if not isinstance(pool_props, dict):
                        pool_props = {}
                        pool["properties"] = pool_props
                    pool_props.setdefault("loadBalancerBackendAddresses", [])
                    pools.append(pool)
                    report.append({
                        "path": f"properties.backendAddressPools[name={pname}]",
                        "change": "kept-current",
                        "reason": "현재 NIC가 연결되어 사용 중인 백엔드 풀은 삭제할 수 없어 현재 풀 구성을 그대로 유지합니다.",
                    })
    elif kind == VNET:
        live_subs = [deepcopy(sub) for sub in _get(live, "properties.subnets") or []
                     if isinstance(sub, dict) and str(sub.get("name", "")).lower() in lost_keys]
        if live_subs:
            subs = body.setdefault("properties", {}).setdefault("subnets", [])
            existing = {str(s.get("name", "")).lower() for s in subs if isinstance(s, dict)}
            for sub in live_subs:
                sname = str(sub.get("name", ""))
                if sname.lower() not in existing:
                    subs.append(sub)
                    report.append({
                        "path": f"properties.subnets[name={sname}]",
                        "change": "kept-current",
                        "reason": "백업 이후 추가된 현재 서브넷은 연결 리소스 보호를 위해 삭제하지 않고 현재 값을 유지합니다.",
                    })
    return report


def _ref_tail(ref_obj: object, segment: str) -> str:
    ref_id = _get(ref_obj, "id") if isinstance(ref_obj, dict) else None
    if not isinstance(ref_id, str):
        return ""
    marker = f"/{segment.lower()}/"
    low = ref_id.lower()
    return ref_id.rsplit("/", 1)[-1].lower() if marker in low else ""


def reconcile_gateway_secrets_and_identity(
    body: JsonObject, *, mode: str, live: JsonObject | None = None,
    conflict_policy: str = "keep-current", target_subscription: str = "",
) -> tuple[list[JsonObject], list[str]]:
    """Keep restorable Application Gateway properties while preserving or omitting non-replayable secrets."""
    adjustments: list[JsonObject] = []
    warnings: list[str] = []

    identity = body.get("identity")
    if isinstance(identity, dict):
        ua = identity.get("userAssignedIdentities")
        if mode == "clone" and target_subscription and isinstance(ua, dict) and ua:
            for uid in list(ua):
                parts = str(uid).split("/")
                if len(parts) > 2 and parts[2].lower() != target_subscription.lower():
                    ua.pop(uid, None)
                    adjustments.append({
                        "path": f"identity.userAssignedIdentities[{str(uid).rsplit('/', 1)[-1]}]",
                        "change": "dropped",
                        "reason": "다른 구독의 사용자 할당 관리 ID는 구독 경계를 넘어 연결할 수 없어 복제에서 제외합니다.",
                    })
            if not ua:
                identity.pop("userAssignedIdentities", None)
                if "systemassigned" in str(identity.get("type") or "").lower():
                    identity["type"] = "SystemAssigned"
                else:
                    body.pop("identity", None)
        current_identity = body.get("identity")
        if mode in {"create", "clone"} and isinstance(current_identity, dict):
            if "systemassigned" in str(current_identity.get("type") or "").lower():
                warnings.append(
                    "새로 생성되는 시스템 할당 관리 ID는 새 보안 주체(Principal ID)를 부여받으므로 Key Vault 등 외부 권한(RBAC)을 별도로 확인하세요."
                )

    props = body.get("properties")
    if not isinstance(props, dict):
        return adjustments, warnings
    certs = props.get("sslCertificates")
    if not isinstance(certs, list) or not certs:
        return adjustments, warnings

    live_certs = {
        str(cert.get("name", "")).lower(): cert
        for cert in (_get(live, "properties.sslCertificates") or [] if mode == "update" and isinstance(live, dict) else [])
        if isinstance(cert, dict)
    }
    has_user_identity = bool(_get(body, "identity.userAssignedIdentities"))
    kept_certs: list[JsonObject] = []
    dropped_certs: set[str] = set()
    for cert in certs:
        if not isinstance(cert, dict):
            continue
        cname = str(cert.get("name", ""))
        raw_cprops = cert.get("properties")
        cprops = raw_cprops if isinstance(raw_cprops, dict) else {}
        if cprops.get("keyVaultSecretId"):
            if mode == "clone" and target_subscription and not has_user_identity:
                dropped_certs.add(cname.lower())
                adjustments.append({
                    "path": f"properties.sslCertificates[name={cname}]",
                    "change": "dropped",
                    "reason": "타 구독 복제로 사용자 할당 관리 ID가 제외되어 Key Vault 참조 인증서를 연결할 수 없어 복제에서 제외합니다.",
                })
            else:
                kept_certs.append(cert)
        elif cprops.get("data"):
            kept_certs.append(cert)
        elif mode == "update" and cname.lower() in live_certs:
            kept_certs.append(deepcopy(live_certs[cname.lower()]))
            adjustments.append({
                "path": f"properties.sslCertificates[name={cname}]",
                "change": "kept-current",
                "reason": "업로드형 PFX 인증서 비밀값(개인키·암호)은 백업에 포함되지 않아 현재 게이트웨이에 등록된 인증서를 그대로 유지합니다.",
            })
        else:
            dropped_certs.add(cname.lower())
            adjustments.append({
                "path": f"properties.sslCertificates[name={cname}]",
                "change": "dropped",
                "reason": "업로드형 PFX 인증서 비밀값(개인키·암호)은 백업 원본에 포함되지 않아 복원 대상에서 제외합니다.",
            })

    if not dropped_certs:
        props["sslCertificates"] = kept_certs
        return adjustments, warnings

    had_listeners = bool(props.get("httpListeners") or props.get("listeners"))
    had_rules = bool(props.get("requestRoutingRules") or props.get("routingRules"))
    props["sslCertificates"] = kept_certs

    original_routing_snapshot = {
        field: deepcopy(props[field])
        for field in ("httpListeners", "listeners", "redirectConfigurations", "urlPathMaps", "requestRoutingRules", "routingRules")
        if field in props
    }
    pre_drop_adjustments_len = len(adjustments)

    dropped_listeners: set[tuple[str, str]] = set()
    for col, segment in (("httpListeners", "httpListeners"), ("listeners", "listeners")):
        items = props.get(col)
        if not isinstance(items, list):
            continue
        kept_listeners: list[JsonObject] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            lname = str(item.get("name", ""))
            cert_ref = _ref_tail(_get(item, "properties.sslCertificate"), "sslCertificates")
            if cert_ref and cert_ref in dropped_certs:
                dropped_listeners.add((segment.lower(), lname.lower()))
                adjustments.append({
                    "path": f"properties.{col}[name={lname}]",
                    "change": "dropped",
                    "reason": f"복원할 수 없는 인증서({cert_ref})를 사용하는 리스너여서 복원 대상에서 제외합니다.",
                })
            else:
                kept_listeners.append(item)
        props[col] = kept_listeners

    dropped_redirects: set[str] = set()
    if isinstance(props.get("redirectConfigurations"), list):
        kept_redirects: list[JsonObject] = []
        for redir in props["redirectConfigurations"]:
            if not isinstance(redir, dict):
                continue
            rname = str(redir.get("name", ""))
            target_http = _ref_tail(_get(redir, "properties.targetListener"), "httpListeners")
            target_tls = _ref_tail(_get(redir, "properties.targetListener"), "listeners")
            if (target_http and ("httplisteners", target_http) in dropped_listeners) or (
                    target_tls and ("listeners", target_tls) in dropped_listeners):
                dropped_redirects.add(rname.lower())
                adjustments.append({
                    "path": f"properties.redirectConfigurations[name={rname}]",
                    "change": "dropped",
                    "reason": "제외된 HTTPS/TLS 리스너로 리디렉션하는 구성이어서 복원 대상에서 제외합니다.",
                })
            else:
                kept_redirects.append(redir)
        props["redirectConfigurations"] = kept_redirects

    dropped_maps: set[str] = set()
    if isinstance(props.get("urlPathMaps"), list):
        kept_maps: list[JsonObject] = []
        for pmap in props["urlPathMaps"]:
            if not isinstance(pmap, dict):
                continue
            mname = str(pmap.get("name", ""))
            raw_mprops = pmap.get("properties")
            mprops = raw_mprops if isinstance(raw_mprops, dict) else {}
            def_redir = _ref_tail(mprops.get("defaultRedirectConfiguration"), "redirectConfigurations")
            path_rules = mprops.get("pathRules")
            if isinstance(path_rules, list):
                kept_prules = []
                for prule in path_rules:
                    if not isinstance(prule, dict):
                        continue
                    pr_redir = _ref_tail(_get(prule, "properties.redirectConfiguration"), "redirectConfigurations")
                    if pr_redir and pr_redir in dropped_redirects:
                        adjustments.append({
                            "path": f"properties.urlPathMaps[name={mname}].properties.pathRules[name={prule.get('name', '')}]",
                            "change": "dropped",
                            "reason": "제외된 리디렉션 구성을 참조하는 경로 규칙이어서 복원 대상에서 제외합니다.",
                        })
                    else:
                        kept_prules.append(prule)
                mprops["pathRules"] = kept_prules
            if (def_redir and def_redir in dropped_redirects) or (
                    "pathRules" in mprops and not mprops.get("pathRules")):
                dropped_maps.add(mname.lower())
                adjustments.append({
                    "path": f"properties.urlPathMaps[name={mname}]",
                    "change": "dropped",
                    "reason": "제외된 리디렉션 구성에 의존하는 URL 경로 맵이어서 복원 대상에서 제외합니다.",
                })
            else:
                kept_maps.append(pmap)
        props["urlPathMaps"] = kept_maps

    for rcol, lfield, lseg in (("requestRoutingRules", "httpListener", "httpListeners"),
                               ("routingRules", "listener", "listeners")):
        rules = props.get(rcol)
        if not isinstance(rules, list):
            continue
        kept_rules: list[JsonObject] = []
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            rname = str(rule.get("name", ""))
            lref = _ref_tail(_get(rule, f"properties.{lfield}"), lseg)
            redir_ref = _ref_tail(_get(rule, "properties.redirectConfiguration"), "redirectConfigurations")
            map_ref = _ref_tail(_get(rule, "properties.urlPathMap"), "urlPathMaps")
            if (lref and (lseg.lower(), lref) in dropped_listeners) or (
                    redir_ref and redir_ref in dropped_redirects) or (
                    map_ref and map_ref in dropped_maps):
                adjustments.append({
                    "path": f"properties.{rcol}[name={rname}]",
                    "change": "dropped",
                    "reason": "제외된 리스너·리디렉션 구성에 연결된 라우팅 규칙이어서 복원 대상에서 제외합니다.",
                })
            else:
                kept_rules.append(rule)
        props[rcol] = kept_rules

    rem_listeners = len(props.get("httpListeners") or []) + len(props.get("listeners") or [])
    rem_rules = len(props.get("requestRoutingRules") or []) + len(props.get("routingRules") or [])
    if (had_listeners and rem_listeners == 0) or (had_rules and rem_rules == 0):
        live_props = live.get("properties", {}) if mode == "update" and isinstance(live, dict) else {}
        live_has_valid = (
            isinstance(live_props, dict)
            and (len(live_props.get("httpListeners") or []) + len(live_props.get("listeners") or [])) > 0
            and (len(live_props.get("requestRoutingRules") or []) + len(live_props.get("routingRules") or [])) > 0
        )
        if mode == "update" and conflict_policy == "keep-current" and live_has_valid:
            for field in ("sslCertificates", "httpListeners", "listeners",
                          "redirectConfigurations", "urlPathMaps", "requestRoutingRules", "routingRules"):
                if field in live_props:
                    props[field] = deepcopy(live_props[field])
                else:
                    props.pop(field, None)
            adjustments.append({
                "path": "properties.httpListeners",
                "change": "kept-current",
                "reason": "백업의 모든 리스너가 비밀값 없는 PFX 인증서에 의존하고 현재 게이트웨이에 해당 인증서가 없어, 현재 리스너·라우팅 구성을 유지하고 나머지 설정만 복원합니다.",
            })
        elif mode in {"create", "clone"} and isinstance(original_routing_snapshot.get("httpListeners"), list) and original_routing_snapshot["httpListeners"]:
            # Instead of failing an HTTPS-only gateway clone/create, downgrade PFX-bound HTTP listeners to temporary HTTP.
            del adjustments[pre_drop_adjustments_len:]
            for field in ("httpListeners", "listeners", "redirectConfigurations", "urlPathMaps", "requestRoutingRules", "routingRules"):
                if field in original_routing_snapshot:
                    props[field] = deepcopy(original_routing_snapshot[field])
            for item in props.get("httpListeners") or []:
                if not isinstance(item, dict) or not isinstance(item.get("properties"), dict):
                    continue
                lname = str(item.get("name", ""))
                lprops = item["properties"]
                cert_ref = _ref_tail(lprops.get("sslCertificate"), "sslCertificates")
                if cert_ref and cert_ref in dropped_certs:
                    lprops["protocol"] = "Http"
                    lprops.pop("sslCertificate", None)
                    lprops.pop("sslProfile", None)
                    lprops.pop("requireServerNameIndication", None)
                    adjustments.append({
                        "path": f"properties.httpListeners[name={lname}].properties.protocol",
                        "change": "placeholder",
                        "reason": (
                            f"업로드형 PFX 인증서({cert_ref}) 비밀값이 백업에 없어 생성이 중단되지 않도록 "
                            "리스너를 임시 HTTP로 전환합니다. 생성 후 인증서를 등록하고 HTTPS로 변경하세요."
                        ),
                    })
        else:
            raise BackupError(
                "새 Application Gateway에는 최소 1개의 리스너와 라우팅 규칙이 필요하지만, 모든 리스너가 백업에 비밀값이 없는 "
                "업로드형 PFX 인증서에 의존해 생성 가능한 리스너가 남지 않습니다. Key Vault 참조 인증서를 사용하거나 기존 게이트웨이 업데이트 복원을 사용하세요."
            )
    return adjustments, warnings


def _check_vnet(body: JsonObject) -> None:
    spaces = [ipaddress.ip_network(item, strict=True)
              for item in _get(body, "properties.addressSpace.addressPrefixes") or []]
    seen: list[Any] = []
    for subnet in _get(body, "properties.subnets") or []:
        sprops = subnet.get("properties", {}) if isinstance(subnet, dict) else {}
        prefixes = [sprops["addressPrefix"]] if sprops.get("addressPrefix") else list(sprops.get("addressPrefixes") or [])
        for prefix in prefixes:
            network = ipaddress.ip_network(prefix, strict=True)
            if spaces and not any(network.network_address in space and network.broadcast_address in space
                                  for space in spaces):
                raise BackupError(f"서브넷 {subnet.get('name')} ({prefix})가 VNet 주소 공간 밖에 있습니다.")
            if any(network.version == other.version and network.overlaps(other) for other in seen):
                raise BackupError(f"서브넷 {subnet.get('name')} ({prefix})가 다른 서브넷과 겹칩니다.")
            seen.append(network)
