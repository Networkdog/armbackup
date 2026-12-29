from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import replace
from typing import Any
from unittest.mock import Mock, patch

import pytest
from conftest import SID, MemoryArchive, MemoryEvents

from armbackup.backup import Backup
from armbackup.clone_scenarios import (
    clone_scenario_catalog,
    readdress_vnet,
    scenario_fingerprint,
    validate_clone_scenarios,
)
from armbackup.console import ConsoleConfig, LiveConsole
from armbackup.contracts import ArmHttpError, BackupError, JsonObject
from armbackup.discovery import Resource
from armbackup.foundry_agent import FoundryAgentConfig
from armbackup.local_archive import LocalArchive
from armbackup.monitoring import LogsReader
from armbackup.plan_store import compute_blueprint_key, compute_plan_signature
from armbackup.resource_profiles import (
    AKS,
    DISK,
    FW_POLICY,
    FW_RCG,
    KEY_VAULT,
    NIC,
    STORAGE_ACCOUNT,
    STORAGE_BLOB_SERVICE,
    STORAGE_FILE_SERVICE,
    STORAGE_QUEUE_SERVICE,
    STORAGE_TABLE_SERVICE,
    VM,
    VM_EXT,
    VNET,
    WEB_PLAN,
    WEB_SITE,
    WEB_SITE_CONFIG,
    arm_identity,
    restore_projection,
)

GROUP = "rg-armbackup-unit"
SCOPE = f"/subscriptions/{SID}/resourceGroups/{GROUP}"


@pytest.fixture(autouse=True)
def legacy_profile_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise generic legacy profile/agent regressions independently of the release catalog."""
    from armbackup import bundle_console, console, support
    from armbackup.azure_semantics import RESOURCE_SPECS
    from armbackup.resource_profiles import PROFILE_APIS, SUPPORTED_TYPES

    roots = [
        {"type": kind, "apiVersion": PROFILE_APIS[kind],
         "relatedTypes": list(spec.exclusive_types + spec.shareable_types),
         "containedTypes": list(spec.contained_types)}
        for kind, spec in RESOURCE_SPECS.items() if spec.stage == "official"
    ]
    for module in (support, console, bundle_console):
        monkeypatch.setattr(module, "CATALOG", {**support.CATALOG, "resources": roots})
        monkeypatch.setattr(module, "OFFICIAL_TYPES", {entry["type"] for entry in roots})
    monkeypatch.setattr(support, "OFFICIAL_BUNDLE_TYPES", SUPPORTED_TYPES)
    monkeypatch.setattr(bundle_console, "OFFICIAL_BUNDLE_TYPES", SUPPORTED_TYPES)


class MultiTypeArm:
    def __init__(self) -> None:
        self.resources: dict[str, JsonObject] = {}
        self.calls: list[tuple[str, str, str | None, JsonObject | None]] = []

    def pages(self, path: str, api_version: str) -> Any:
        if path == "/subscriptions":
            yield {"subscriptionId": SID, "state": "Enabled", "displayName": "Unit Subscription"}
        elif path in {f"/subscriptions/{SID}/resources", f"/subscriptions/{SID}/resources?$expand=createdTime"}:
            for raw in list(self.resources.values()):
                if len(str(raw["id"]).split("/")) == 9:
                    yield copy.deepcopy(raw)
        elif path == f"/subscriptions/{SID}/resourcegroups":
            yield {"id": SCOPE, "name": GROUP, "location": "koreacentral", "properties": {"provisioningState": "Succeeded"}}
        elif "Microsoft.Insights/eventtypes/" in path:
            return
        else:
            for suffix, child_kind in (
                ("/extensions", VM_EXT),
                ("/rulecollectiongroups", FW_RCG),
                ("/blobservices", STORAGE_BLOB_SERVICE),
                ("/fileservices", STORAGE_FILE_SERVICE),
                ("/queueservices", STORAGE_QUEUE_SERVICE),
                ("/tableservices", STORAGE_TABLE_SERVICE),
            ):
                if path.lower().endswith(suffix):
                    parent_prefix = path[: -len(suffix)].lower() + suffix + "/"
                    for raw in list(self.resources.values()):
                        if str(raw["id"]).lower().startswith(parent_prefix) and str(raw["type"]).lower() == child_kind:
                            yield copy.deepcopy(raw)
                    return
            return

    def request(self, method: str, path: str, api_version: str | None = None, body: JsonObject | None = None) -> JsonObject:
        self.calls.append((method, path, api_version, copy.deepcopy(body)))
        if method == "GET" and path.lower() == f"/subscriptions/{SID}".lower():
            return {"subscriptionId": SID, "state": "Enabled", "displayName": "Unit Subscription"}
        if method == "GET" and path.lower() == SCOPE.lower():
            return {"id": SCOPE, "name": GROUP, "location": "koreacentral", "properties": {"provisioningState": "Succeeded"}}
        if method == "POST" and path.endswith("Microsoft.ResourceGraph/resources"):
            query = str((body or {}).get("query", ""))
            if "ancestors=" in query:
                return {"data": [{"id": f"/subscriptions/{SID}", "ancestors": []}], "totalRecords": 1}
            return {
                "data": [{"id": raw["id"], "type": raw["type"], "resourceGroup": GROUP} for raw in self.resources.values()],
                "totalRecords": len(self.resources),
                "resultTruncated": "false",
            }
        key = path.lower()
        if method == "GET":
            if key not in self.resources:
                raise ArmHttpError(404, "ResourceNotFound")
            return copy.deepcopy(self.resources[key])
        if method == "PUT":
            kind, name, _ = arm_identity(path)
            stored = {**copy.deepcopy(body or {}), "id": path, "name": name, "type": kind}
            stored.setdefault("properties", {})["provisioningState"] = "Succeeded"
            self.resources[key] = stored
            return copy.deepcopy(stored)
        raise AssertionError(f"Unexpected {method} {path}")


def make_console(
    tmp_path: Any,
    *,
    foundry: FoundryAgentConfig | None = None,
    reasoner: Any = None,
    archive: Any = None,
) -> LiveConsole:
    from armbackup.config import Config

    capture = Config(
        subscriptions=(SID,),
        tables=("Resources",),
        resource_groups=(GROUP,),
        exclude_types=(),
        api_versions={
            "microsoft.network/networksecuritygroups": "2024-05-01",
            "microsoft.network/routetables": "2024-05-01",
            "microsoft.network/virtualnetworks": "2024-05-01",
        },
        collections={},
        workers=2,
        retries=1,
        timeout=10,
        allow_preview=False,
        credential="cli",
        client_id=None,
        storage_url="https://armbackupunit01.blob.core.windows.net",
        container="armbackup",
        prefix="unit",
        require_private_storage=False,
        logs_endpoint="",
        logs_rule_id="",
        logs_stream="",
        workspace_id="",
        dcr_id="",
    )
    cfg = ConsoleConfig(
        capture=capture,
        workspace_name="Unit Console",
        subscription_name="Unit Subscription",
        lab_id="subscription",
        workspace_guid="",
        restore_enabled=True,
        activity_days=2,
        archive_mode="local",
        local_archive=tmp_path / "archive",
        inventory_scope="subscription",
        foundry=foundry or FoundryAgentConfig(),
    )
    arm = MultiTypeArm()
    archive = archive if archive is not None else LocalArchive(tmp_path / "archive")
    events = MemoryEvents()
    return LiveConsole(
        cfg,
        arm,
        archive,
        lambda _run_id: events,
        Mock(spec=LogsReader),
        agent_reasoner=reasoner,
    )


def test_vm_nic_disk_and_extension_bundle_clones_in_topological_order(tmp_path: Any) -> None:
    console = make_console(tmp_path)
    subnet_id = f"{SCOPE}/providers/Microsoft.Network/virtualNetworks/vnet-app/subnets/snet-vm"
    vnet = {
        "id": f"{SCOPE}/providers/Microsoft.Network/virtualNetworks/vnet-app",
        "name": "vnet-app",
        "type": "microsoft.network/virtualnetworks",
        "location": "koreacentral",
        "properties": {
            "provisioningState": "Succeeded",
            "addressSpace": {"addressPrefixes": ["10.20.0.0/16"]},
            "subnets": [{"id": subnet_id, "name": "snet-vm", "properties": {"addressPrefix": "10.20.1.0/24", "provisioningState": "Succeeded"}}],
        },
    }
    subnet_raw = {
        "id": subnet_id,
        "name": "snet-vm",
        "type": "microsoft.network/virtualnetworks/subnets",
        "location": "koreacentral",
        "properties": {"addressPrefix": "10.20.1.0/24", "provisioningState": "Succeeded"},
    }
    disk = {
        "id": f"{SCOPE}/providers/Microsoft.Compute/disks/vm-web-osdisk",
        "name": "vm-web-osdisk",
        "type": DISK,
        "location": "koreacentral",
        "sku": {"name": "Premium_LRS"},
        "properties": {
            "provisioningState": "Succeeded",
            "osType": "Linux",
            "diskSizeGB": 64,
            "diskState": "Attached",
            "managedBy": f"{SCOPE}/providers/Microsoft.Compute/virtualMachines/vm-web-01",
            "creationData": {"createOption": "FromImage"},
        },
    }
    nic = {
        "id": f"{SCOPE}/providers/Microsoft.Network/networkInterfaces/vm-web-nic",
        "name": "vm-web-nic",
        "type": NIC,
        "location": "koreacentral",
        "properties": {
            "provisioningState": "Succeeded",
            "macAddress": "00-0D-3A-11-22-33",
            "virtualMachine": {"id": f"{SCOPE}/providers/Microsoft.Compute/virtualMachines/vm-web-01"},
            "ipConfigurations": [
                {
                    "name": "ipconfig1",
                    "properties": {
                        "privateIPAllocationMethod": "Static",
                        "privateIPAddress": "10.20.1.10",
                        "subnet": {"id": subnet_id},
                    },
                }
            ],
        },
    }
    vm = {
        "id": f"{SCOPE}/providers/Microsoft.Compute/virtualMachines/vm-web-01",
        "name": "vm-web-01",
        "type": VM,
        "location": "koreacentral",
        "identity": {"type": "SystemAssigned", "principalId": "ro-principal", "tenantId": "ro-tenant"},
        "properties": {
            "provisioningState": "Succeeded",
            "vmId": "readonly-vm-guid",
            "hardwareProfile": {"vmSize": "Standard_D2s_v5"},
            "osProfile": {"computerName": "vm-web-01", "adminUsername": "azureuser"},
            "storageProfile": {
                "imageReference": {"publisher": "Canonical", "offer": "ubuntu-24_04-lts", "sku": "server", "version": "latest"},
                "osDisk": {
                    "osType": "Linux",
                    "createOption": "FromImage",
                    "managedDisk": {"id": disk["id"]},
                },
            },
            "networkProfile": {"networkInterfaces": [{"id": nic["id"], "properties": {"primary": True}}]},
        },
    }
    ext = {
        "id": f"{vm['id']}/extensions/ama-linux",
        "name": "ama-linux",
        "type": VM_EXT,
        "location": "koreacentral",
        "properties": {
            "provisioningState": "Succeeded",
            "publisher": "Microsoft.Azure.Monitor",
            "type": "AzureMonitorLinuxAgent",
            "typeHandlerVersion": "1.29",
            "autoUpgradeMinorVersion": True,
            "protectedSettings": {"secretToken": "do-not-replay"},
        },
    }
    for item in (vnet, subnet_raw, disk, nic, vm, ext):
        console.arm.resources[str(item["id"]).lower()] = copy.deepcopy(item)

    console.save_policy({"id": "vm-pol"}, {"policy": {"scopeIds": [vm["id"]], "types": [VM], "tags": []}})
    cap = console.backup({"id": "vm-cap"}, {})
    assert cap["capturedCount"] == 4  # VM + NIC + DISK + VM_EXT

    plan = console.bundle_review({
        "runId": cap["runId"],
        "resourceIds": [vm["id"]],
        "mode": "clone",
        "includeRelated": True,
        "clonePrefix": "dr",
        "acknowledgeExternal": True,
    })
    order_types = [act["resourceType"] for act in plan["actions"]]
    assert order_types.index(DISK) < order_types.index(VM)
    assert order_types.index(NIC) < order_types.index(VM)
    assert order_types.index(VM) < order_types.index(VM_EXT)
    assert plan["agentPlan"]["steps"] and len(plan["agentPlan"]["steps"]) == 4

    job: JsonObject = {"id": "vm-clone-job", "writeAttempted": False}
    result = console.bundle_restore(job, {
        "planId": plan["id"],
        "approvalSha256": plan["approvalSha256"],
        "confirmGroup": "",
    })
    assert result["status"] == "Succeeded"
    cloned_disk = console.arm.resources[f"{SCOPE}/providers/Microsoft.Compute/disks/dr-vm-web-osdisk".lower()]
    assert cloned_disk["properties"]["creationData"]["createOption"] == "Copy"
    assert cloned_disk["properties"]["creationData"]["sourceResourceId"] == disk["id"]
    cloned_vm = console.arm.resources[f"{SCOPE}/providers/Microsoft.Compute/virtualMachines/dr-vm-web-01".lower()]
    assert cloned_vm["properties"]["storageProfile"]["osDisk"]["createOption"] == "Attach"
    assert "osProfile" not in cloned_vm["properties"]
    assert "principalId" not in cloned_vm["identity"]
    cloned_nic = console.arm.resources[f"{SCOPE}/providers/Microsoft.Network/networkInterfaces/dr-vm-web-nic".lower()]
    assert cloned_nic["properties"]["ipConfigurations"][0]["properties"]["privateIPAllocationMethod"] == "Dynamic"


def test_storage_keyvault_aks_appservice_and_firewall_policy_semantics(tmp_path: Any) -> None:
    console = make_console(tmp_path)
    sa = {
        "id": f"{SCOPE}/providers/Microsoft.Storage/storageAccounts/stprodvault01",
        "name": "stprodvault01",
        "type": STORAGE_ACCOUNT,
        "location": "koreacentral",
        "sku": {"name": "Standard_LRS"},
        "kind": "StorageV2",
        "properties": {
            "provisioningState": "Succeeded",
            "minimumTlsVersion": "TLS1_2",
            "primaryEndpoints": {"blob": "https://stprodvault01.blob.core.windows.net/"},
            "isHnsEnabled": True,
        },
    }
    kv = {
        "id": f"{SCOPE}/providers/Microsoft.KeyVault/vaults/kv-prod-enterprise-vault",
        "name": "kv-prod-enterprise-vault",
        "type": KEY_VAULT,
        "location": "koreacentral",
        "properties": {
            "provisioningState": "Succeeded",
            "tenantId": "11111111-1111-1111-1111-111111111111",
            "sku": {"family": "A", "name": "standard"},
            "enableRbacAuthorization": True,
            "enablePurgeProtection": True,
            "vaultUri": "https://kv-prod-enterprise-vault.vault.azure.net/",
        },
    }
    aks = {
        "id": f"{SCOPE}/providers/Microsoft.ContainerService/managedClusters/aks-core",
        "name": "aks-core",
        "type": AKS,
        "location": "koreacentral",
        "properties": {
            "provisioningState": "Succeeded",
            "dnsPrefix": "aks-core",
            "fqdn": "aks-core-1234.hcp.koreacentral.azmk8s.io",
            "nodeResourceGroup": "MC_rg_aks-core_koreacentral",
            "agentPoolProfiles": [{"name": "systempool", "count": 2, "vmSize": "Standard_D4s_v5", "mode": "System"}],
        },
    }
    plan_asp = {
        "id": f"{SCOPE}/providers/Microsoft.Web/serverfarms/asp-prod",
        "name": "asp-prod",
        "type": WEB_PLAN,
        "location": "koreacentral",
        "sku": {"name": "P1v3", "tier": "PremiumV3"},
        "kind": "linux",
        "properties": {"provisioningState": "Succeeded", "reserved": True, "numberOfSites": 1},
    }
    site = {
        "id": f"{SCOPE}/providers/Microsoft.Web/sites/app-configvault-01",
        "name": "app-configvault-01",
        "type": WEB_SITE,
        "location": "koreacentral",
        "kind": "app,linux",
        "properties": {
            "provisioningState": "Succeeded",
            "serverFarmId": plan_asp["id"],
            "defaultHostName": "app-configvault-01.azurewebsites.net",
            "hostNameSslStates": [{"name": "app-configvault-01.azurewebsites.net", "sslState": "Disabled"}],
            "httpsOnly": True,
        },
    }
    fwp = {
        "id": f"{SCOPE}/providers/Microsoft.Network/firewallPolicies/fwp-hub",
        "name": "fwp-hub",
        "type": FW_POLICY,
        "location": "koreacentral",
        "properties": {
            "provisioningState": "Succeeded",
            "threatIntelMode": "Alert",
            "firewalls": [{"id": f"{SCOPE}/providers/Microsoft.Network/azureFirewalls/fw-hub"}],
        },
    }
    rcg = {
        "id": f"{fwp['id']}/ruleCollectionGroups/DefaultNetworkRuleCollectionGroup",
        "name": "DefaultNetworkRuleCollectionGroup",
        "type": FW_RCG,
        "properties": {"provisioningState": "Succeeded", "priority": 200, "ruleCollections": []},
    }

    aks_proj, _ = restore_projection(aks, AKS)
    assert "fqdn" not in aks_proj["properties"]

    for raw in (sa, kv, aks, plan_asp, site, fwp, rcg):
        console.arm.resources[str(raw["id"]).lower()] = copy.deepcopy(raw)

    console.save_policy(
        {"id": "multi-pol"},
        {"policy": {"scopeIds": [f"/subscriptions/{SID}"], "types": [STORAGE_ACCOUNT, KEY_VAULT, AKS, WEB_SITE, FW_POLICY], "tags": []}},
    )
    cap = console.backup({"id": "multi-cap"}, {})
    assert cap["capturedCount"] == 7  # 5 roots + WEB_PLAN + FW_RCG

    clone_plan = console.bundle_review({
        "runId": cap["runId"],
        "resourceIds": [sa["id"], kv["id"], aks["id"], site["id"], fwp["id"]],
        "mode": "clone",
        "includeRelated": True,
        "clonePrefix": "dr",
        "acknowledgeExternal": True,
    })
    actions_by_type = {act["resourceType"]: act for act in clone_plan["actions"]}
    # Storage Account clone name has no hyphens and is <= 24 lowercase alphanumeric
    assert actions_by_type[STORAGE_ACCOUNT]["name"].isalnum()
    assert actions_by_type[STORAGE_ACCOUNT]["name"].islower()
    assert len(actions_by_type[STORAGE_ACCOUNT]["name"]) <= 24
    # Key Vault clone name is <= 24 chars
    assert len(actions_by_type[KEY_VAULT]["name"]) <= 24
    # AKS clone drops nodeResourceGroup
    assert any(adj["path"] == "properties.nodeResourceGroup" for adj in actions_by_type[AKS]["adjustments"])

    job: JsonObject = {"id": "multi-clone-exec", "writeAttempted": False}
    outcome = console.bundle_restore(job, {
        "planId": clone_plan["id"],
        "approvalSha256": clone_plan["approvalSha256"],
        "confirmGroup": "",
    })
    assert outcome["status"] == "Succeeded"


class MockFoundryReasoner:
    def __init__(self) -> None:
        self.calls: list[tuple[str, JsonObject, str]] = []

    def ensure_agent(self) -> str:
        return "armbackup-restore-agent"

    def invoke_json(
        self,
        task: str,
        payload: JsonObject,
        *,
        previous_response_id: str = "",
    ) -> tuple[JsonObject, str]:
        self.calls.append((task, payload, previous_response_id))
        if task == "plan_restore_workflow":
            return {
                "strategy": "Foundry Agent가 리소스 특성 및 누적 진화 메모리를 반영해 단계별 복원 계획을 수립했습니다.",
                "stepNotes": [{"step": 1, "rationale": "Foundry Agent: Storage TLS 및 네트워크 ACL 우선 검증", "risk": "low"}],
            }, "resp_plan_001"
        if task == "diagnose_step_failure_and_revise_plan":
            code = str(payload.get("errorCode", ""))
            if "ApiVersion" in code:
                return {
                    "action": "upgrade_api_version",
                    "apiVersion": "2025-01-01",
                    "reason": "Foundry Agent 진단: Azure Storage API 버전이 2025-01-01로 업데이트되어 계획을 실시간 보정합니다.",
                }, "resp_rev_002"
            if "ReadOnly" in code:
                return {
                    "action": "drop_field",
                    "fieldPath": "properties.futureReadOnlyPreviewFlag",
                    "reason": "Foundry Agent 진단: 신규 Azure 업데이트로 읽기 전용 전환된 속성을 제외하고 재시도합니다.",
                }, "resp_rev_003"
        return {}, "resp_other"


def test_foundry_agent_dynamically_revises_plan_and_evolves_memory_for_azure_updates(tmp_path: Any) -> None:
    reasoner = MockFoundryReasoner()
    foundry_cfg = FoundryAgentConfig(
        project_endpoint="https://unit-foundry.services.ai.azure.com/api/projects/configvault",
        model_deployment="gpt-4.1",
        agent_name="armbackup-restore-agent",
    )
    console = make_console(tmp_path, foundry=foundry_cfg, reasoner=reasoner)

    sa = {
        "id": f"{SCOPE}/providers/Microsoft.Storage/storageAccounts/stevolve01",
        "name": "stevolve01",
        "type": STORAGE_ACCOUNT,
        "location": "koreacentral",
        "sku": {"name": "Standard_LRS"},
        "kind": "StorageV2",
        "properties": {
            "provisioningState": "Succeeded",
            "minimumTlsVersion": "TLS1_2",
            "futureReadOnlyPreviewFlag": "legacy-captured-value",
        },
    }
    console.arm.resources[sa["id"].lower()] = copy.deepcopy(sa)
    cap_cfg = replace(console.config.capture, api_versions={**console.config.capture.api_versions, STORAGE_ACCOUNT: "2023-05-01"})
    run_id = "20261115T010000Z-000000000001"
    Backup(cap_cfg, console.arm, console.archive, MemoryEvents()).run(
        run_id,
        inventory=[Resource(sa["id"], STORAGE_ACCOUNT, SID, GROUP)],
    )

    # Drift live resource
    console.arm.resources[sa["id"].lower()]["properties"]["minimumTlsVersion"] = "TLS1_0"

    # Plan 1: Normal restore planning uses Markdown Procedure Runbook (ZERO LLM calls!)
    plan1 = console.bundle_review({
        "runId": run_id,
        "resourceIds": [sa["id"]],
        "mode": "update",
        "includeRelated": True,
        "acknowledgeExternal": True,
    })
    assert plan1["agentPlan"]["engineMode"] == "procedure-runbook"
    assert plan1["agentPlan"]["llmInvoked"] is False
    assert len(reasoner.calls) == 0
    assert plan1["actions"][0]["apiVersion"] == "2023-05-01"

    # Simulate Azure update: PUT rejects 2023-05-01 (handled by Tier-1 Runbook rule)
    # AND rejects futureReadOnlyPreviewFlag (unhandled -> escalates to Tier-2 AI Evolver!)
    orig_request = console.arm.request

    def evolving_azure_request(method: str, path: str, api: str | None = None, body: JsonObject | None = None) -> JsonObject:
        if method == "PUT" and path.lower() == sa["id"].lower():
            if api == "2023-05-01":
                raise ArmHttpError(
                    400,
                    "InvalidApiVersionParameter",
                    supported_api_versions=("2024-01-01", "2025-01-01"),
                )
            if isinstance(body, dict) and "futureReadOnlyPreviewFlag" in body.get("properties", {}):
                raise ArmHttpError(
                    400,
                    "ReadOnlyProperty",
                    target="futureReadOnlyPreviewFlag",
                )
        return orig_request(method, path, api, body)

    console.arm.request = evolving_azure_request  # type: ignore[method-assign]

    job1: JsonObject = {"id": "evolve-job-1", "writeAttempted": False}
    res1 = console.bundle_restore(job1, {
        "planId": plan1["id"],
        "approvalSha256": plan1["approvalSha256"],
        "confirmGroup": SID,
    })
    assert res1["status"] == "Succeeded"
    # Tier 1 handled InvalidApiVersionParameter with 0 LLM calls; Tier 2 called LLM once for ReadOnlyProperty!
    diag_calls = [call for call in reasoner.calls if call[0] == "diagnose_step_failure_and_revise_plan"]
    assert len(diag_calls) == 1
    assert "flightRecorderTelemetry" in diag_calls[0][1]
    assert len(diag_calls[0][1]["flightRecorderTelemetry"]["currentJobRecentArmApiCalls"]) >= 1
    # Verify live plan revisions, promoted Markdown Runbook v2, Flight Recorder logs, and Blob memories!
    agent_out = res1["agent"]
    assert agent_out["planVersion"] == 3
    assert [rev["kind"] for rev in agent_out["revisions"]] == ["api-version-upgrade", "drop-readonly-field"]
    assert len(agent_out["promotedProcedures"]) >= 1
    assert console.procedure_detail(STORAGE_ACCOUNT)["revision"] >= 2
    assert console.procedure_detail(STORAGE_ACCOUNT)["spec"]["apiPolicy"]["preferredApiVersion"] == "2025-01-01"
    assert "properties.futureReadOnlyPreviewFlag" in console.procedure_detail(STORAGE_ACCOUNT)["spec"]["projection"]["stripPaths"]
    assert console.archive.names("console/feedback/executions")

    # Verify agent_status() reflects the evolved rules!
    status = console.agent_status()
    assert status["foundryConfigured"] is True
    assert status["learnedApiVersions"][STORAGE_ACCOUNT] == "2025-01-01"
    assert status["procedures"]["aiEvolvedCount"] >= 1

    # NEXT OPERATION (Self-Evolution Verification!):
    # Drift again and run bundle_review() — the evolved Markdown Runbook handles 2025-01-01
    # and strips futureReadOnlyPreviewFlag proactively with ZERO LLM calls!
    calls_before_plan2 = len(reasoner.calls)
    console.arm.resources[sa["id"].lower()]["properties"]["minimumTlsVersion"] = "TLS1_1"
    plan2 = console.bundle_review({
        "runId": run_id,
        "resourceIds": [sa["id"]],
        "mode": "update",
        "includeRelated": True,
        "acknowledgeExternal": True,
    })
    assert len(reasoner.calls) == calls_before_plan2
    assert plan2["actions"][0]["apiVersion"] == "2025-01-01"
    assert any(adj["path"] == "apiVersion" for adj in plan2["actions"][0]["adjustments"])
    assert any("futureReadOnlyPreviewFlag" in adj["path"] for adj in plan2["actions"][0]["adjustments"])

    # Executing plan2 succeeds on the FIRST PUT attempt with 0 retries needed!
    put_calls_before = len([c for c in console.arm.calls if c[0] == "PUT"])
    job2: JsonObject = {"id": "evolve-job-2", "writeAttempted": False}
    res2 = console.bundle_restore(job2, {
        "planId": plan2["id"],
        "approvalSha256": plan2["approvalSha256"],
        "confirmGroup": SID,
    })
    put_calls_after = len([c for c in console.arm.calls if c[0] == "PUT"])
    assert res2["status"] == "Succeeded"
    assert put_calls_after - put_calls_before == 1
    assert res2["agent"]["revisions"] == []


def test_ssh_vm_with_cloned_disk_uses_attach_and_ignores_platform_image_id(tmp_path: Any) -> None:
    console = make_console(tmp_path)
    vnet_id = f"{SCOPE}/providers/Microsoft.Network/virtualNetworks/vnet-e2e"
    subnet_id = f"{vnet_id}/subnets/snet-app"
    console.arm.resources[vnet_id.lower()] = {
        "id": vnet_id,
        "name": "vnet-e2e",
        "type": VNET,
        "location": "koreacentral",
        "properties": {
            "provisioningState": "Succeeded",
            "addressSpace": {"addressPrefixes": ["10.91.0.0/16"]},
            "subnets": [{"id": subnet_id, "name": "snet-app", "properties": {"addressPrefix": "10.91.1.0/24"}}],
            "virtualNetworkPeerings": [],
        },
    }
    disk = {
        "id": f"{SCOPE}/providers/Microsoft.Compute/disks/osdisk-ssh-vm",
        "name": "osdisk-ssh-vm",
        "type": DISK,
        "location": "koreacentral",
        "sku": {"name": "StandardSSD_LRS", "tier": "Standard"},
        "properties": {
            "provisioningState": "Succeeded",
            "osType": "Linux",
            "diskSizeGB": 30,
            "diskIOPSReadWrite": 500,
            "diskMBpsReadWrite": 60,
            "creationData": {
                "createOption": "FromImage",
                "sourceUniqueId": "deadbeef",
                "imageReference": {
                    "id": f"/Subscriptions/{SID}/Providers/Microsoft.Compute/Locations/koreacentral/Publishers/Canonical/ArtifactTypes/VMImage/Offers/ubuntu-24_04-lts/Skus/server/Versions/24.04.202501010",
                },
            },
        },
    }
    nic = {
        "id": f"{SCOPE}/providers/Microsoft.Network/networkInterfaces/nic-ssh-vm",
        "name": "nic-ssh-vm",
        "type": NIC,
        "location": "koreacentral",
        "properties": {
            "provisioningState": "Succeeded",
            "allowPort25Out": False,
            "defaultOutboundConnectivityEnabled": False,
            "vnetEncryptionSupported": False,
            "dnsSettings": {"dnsServers": [], "appliedDnsServers": [], "internalDomainNameSuffix": "internal.cloudapp.net"},
            "ipConfigurations": [{
                "name": "ipconfig1",
                "properties": {
                    "privateIPAllocationMethod": "Dynamic",
                    "privateIPAddress": "10.91.1.4",
                    "subnet": {"id": subnet_id},
                },
            }],
        },
    }
    vm = {
        "id": f"{SCOPE}/providers/Microsoft.Compute/virtualMachines/vm-ssh-01",
        "name": "vm-ssh-01",
        "type": VM,
        "location": "koreacentral",
        "properties": {
            "provisioningState": "Succeeded",
            "hardwareProfile": {"vmSize": "Standard_B2s"},
            "osProfile": {
                "computerName": "vm-ssh-01",
                "adminUsername": "azureuser",
                "linuxConfiguration": {
                    "disablePasswordAuthentication": True,
                    "ssh": {"publicKeys": [{"path": "/home/azureuser/.ssh/authorized_keys", "keyData": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey"}]},
                },
            },
            "storageProfile": {
                "imageReference": {"publisher": "Canonical", "offer": "ubuntu-24_04-lts", "sku": "server", "version": "latest", "exactVersion": "24.04.202501010"},
                "osDisk": {
                    "osType": "Linux",
                    "name": "osdisk-ssh-vm",
                    "createOption": "FromImage",
                    "diskSizeGB": 30,
                    "managedDisk": {"id": disk["id"], "storageAccountType": "StandardSSD_LRS"},
                },
            },
            "networkProfile": {"networkInterfaces": [{"id": nic["id"], "properties": {"primary": True}}]},
        },
    }
    console.arm.resources[subnet_id.lower()] = {
        "id": subnet_id,
        "name": "snet-app",
        "type": f"{VNET}/subnets",
        "location": "koreacentral",
        "properties": {"provisioningState": "Succeeded", "addressPrefix": "10.91.1.0/24"},
    }
    for item in (disk, nic, vm):
        console.arm.resources[str(item["id"]).lower()] = copy.deepcopy(item)

    console.save_policy({"id": "ssh-vm-pol"}, {"policy": {"scopeIds": [f"/subscriptions/{SID}"], "types": [VM], "tags": []}})
    cap = console.backup({"id": "ssh-vm-cap"}, {})
    assert cap["capturedCount"] == 3

    plan = console.bundle_review({
        "runId": cap["runId"],
        "resourceIds": [vm["id"]],
        "mode": "clone",
        "includeRelated": True,
        "clonePrefix": "drssh",
        "acknowledgeExternal": True,
    })
    assert len(plan["actions"]) == 3
    job: JsonObject = {"id": "ssh-vm-clone", "writeAttempted": False}
    res = console.bundle_restore(job, {"planId": plan["id"], "approvalSha256": plan["approvalSha256"], "confirmGroup": ""})
    assert res["status"] == "Succeeded"
    cloned_vm = console.arm.resources[f"{SCOPE}/providers/Microsoft.Compute/virtualMachines/drssh-vm-ssh-01".lower()]
    assert cloned_vm["properties"]["storageProfile"]["osDisk"]["createOption"] == "Attach"
    assert cloned_vm["properties"]["storageProfile"]["osDisk"]["name"] == "drssh-osdisk-ssh-vm"
    assert "osProfile" not in cloned_vm["properties"]


def test_failed_step_hypotheses_and_structural_reference_paths_never_poison_memory(tmp_path: Any) -> None:
    from armbackup.foundry_agent import _safe_drop_path

    assert _safe_drop_path("properties.futureReadOnlyPreviewFlag") is True
    assert _safe_drop_path("properties.storageProfile.osDisk.managedDisk.id") is False
    assert _safe_drop_path("properties.networkProfile") is False
    assert _safe_drop_path("properties.networkProfile.networkInterfaces[0].id") is False

    class BadDropReasoner:
        def ensure_agent(self) -> str:
            return "armbackup-restore-agent"

        def invoke_json(self, task: str, payload: JsonObject, *, previous_response_id: str = "") -> tuple[JsonObject, str]:
            if task == "diagnose_step_failure_and_revise_plan":
                return {"action": "drop_field", "fieldPath": "properties.extraFlag", "reason": "test hypothesis"}, "r2"
            return {"strategy": "test", "stepNotes": []}, "r1"

    foundry_cfg = FoundryAgentConfig(
        project_endpoint="https://unit-foundry.services.ai.azure.com/api/projects/configvault",
        model_deployment="gpt-4.1",
    )
    console = make_console(tmp_path, foundry=foundry_cfg, reasoner=BadDropReasoner())
    sa = {
        "id": f"{SCOPE}/providers/Microsoft.Storage/storageAccounts/stfailguard01",
        "name": "stfailguard01",
        "type": STORAGE_ACCOUNT,
        "location": "koreacentral",
        "sku": {"name": "Standard_LRS"},
        "kind": "StorageV2",
        "properties": {"provisioningState": "Succeeded", "minimumTlsVersion": "TLS1_2", "extraFlag": "v1"},
    }
    console.arm.resources[sa["id"].lower()] = copy.deepcopy(sa)
    console.save_policy({"id": "fg-pol"}, {"policy": {"scopeIds": [f"/subscriptions/{SID}"], "types": [STORAGE_ACCOUNT], "tags": []}})
    cap = console.backup({"id": "fg-cap"}, {})
    console.arm.resources[sa["id"].lower()]["properties"]["minimumTlsVersion"] = "TLS1_0"
    plan = console.bundle_review({"runId": cap["runId"], "resourceIds": [sa["id"]], "mode": "update", "includeRelated": True, "acknowledgeExternal": True})

    def always_fail_put(method: str, path: str, api: str | None = None, body: JsonObject | None = None) -> JsonObject:
        if method == "PUT":
            raise ArmHttpError(400, "InvalidParameter", target="extraFlag")
        return orig_req(method, path, api, body)

    orig_req = console.arm.request
    console.arm.request = always_fail_put  # type: ignore[method-assign]
    job: JsonObject = {"id": "fg-job", "writeAttempted": False}
    with pytest.raises(ArmHttpError):
        console.bundle_restore(job, {"planId": plan["id"], "approvalSha256": plan["approvalSha256"], "confirmGroup": SID})
    # Unproven hypothesis from a failed step MUST NOT be persisted to long-term agent memory!
    assert console.archive.names("console/agent-memory") == []


def test_evolved_api_version_accepts_newly_introduced_default_fields_and_foundry_payload_shape(tmp_path: Any, monkeypatch: Any) -> None:
    from armbackup.foundry_agent import FoundryProjectClient

    captured_http: list[tuple[str, str, JsonObject]] = []

    from azure.core.credentials import AccessToken

    class FakeCred:
        def get_token(self, *scopes: str, **kwargs: Any) -> AccessToken:
            return AccessToken("fake-bearer", 4102444800)

    client = FoundryProjectClient(
        FoundryAgentConfig(
            project_endpoint="https://aif-pilot-poc.services.ai.azure.com/api/projects/proj-azfirewallagent",
            model_deployment="gpt-4.1",
            agent_name="armbackup-restore-agent",
        ),
        FakeCred(),
    )

    class FakeResp:
        def __init__(self, status_code: int, payload: JsonObject) -> None:
            self.status_code = status_code
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> JsonObject:
            return self._payload

    def fake_session_post(url: str, *, headers: dict[str, str], json: JsonObject, timeout: int) -> FakeResp:
        captured_http.append(("POST", url, json))
        if "/agents" in url:
            return FakeResp(200, {"name": "armbackup-restore-agent"})
        return FakeResp(200, {"id": "resp_live_shape", "output_text": '{"strategy":"ok","stepNotes":[]}'})

    monkeypatch.setattr(client._session, "post", fake_session_post)
    parsed, rid = client.invoke_json("plan_restore_workflow", {"mode": "update"})
    assert rid == "resp_live_shape"
    assert parsed["strategy"] == "ok"
    post_calls = [c for c in captured_http if "/openai/v1/responses" in c[1]]
    assert len(post_calls) == 1
    assert "?" not in post_calls[0][1]
    assert post_calls[0][2]["agent_reference"] == {"name": "armbackup-restore-agent", "type": "agent_reference"}
    assert "agent" not in post_calls[0][2]


def test_storage_account_data_protection_and_static_website_backup_diff_and_restore(tmp_path: Any) -> None:
    console = make_console(tmp_path)
    sa_id = f"{SCOPE}/providers/Microsoft.Storage/storageAccounts/alertbotdatast"
    blob_svc_id = f"{sa_id}/blobServices/default"
    file_svc_id = f"{sa_id}/fileServices/default"

    sa = {
        "id": sa_id,
        "name": "alertbotdatast",
        "type": STORAGE_ACCOUNT,
        "location": "koreacentral",
        "sku": {"name": "Standard_LRS", "tier": "Standard"},
        "kind": "StorageV2",
        "properties": {"provisioningState": "Succeeded", "minimumTlsVersion": "TLS1_2"},
    }
    blob_svc = {
        "id": blob_svc_id,
        "name": "default",
        "type": STORAGE_BLOB_SERVICE,
        "sku": {"name": "Standard_LRS", "tier": "Standard"},
        "properties": {
            "changeFeed": {"enabled": False},
            "isVersioningEnabled": False,
            "deleteRetentionPolicy": {"enabled": True, "days": 7},
            "staticWebsite": {"enabled": False},
        },
    }
    file_svc = {
        "id": file_svc_id,
        "name": "default",
        "type": STORAGE_FILE_SERVICE,
        "sku": {"name": "Standard_LRS", "tier": "Standard"},
        "properties": {
            "shareDeleteRetentionPolicy": {"enabled": True, "days": 7},
        },
    }
    for raw in (sa, blob_svc, file_svc):
        console.arm.resources[str(raw["id"]).lower()] = copy.deepcopy(raw)

    console.save_policy(
        {"id": "sa-pol"},
        {"policy": {"scopeIds": [f"/subscriptions/{SID}"], "types": [STORAGE_ACCOUNT], "tags": []}},
    )
    cap1 = console.backup({"id": "sa-cap-1"}, {})
    assert cap1["capturedCount"] == 3

    # Manual backup #2: user toggles Data Protection (Change Feed + Soft Delete days)
    console.arm.resources[blob_svc_id.lower()]["properties"]["changeFeed"] = {"enabled": True}
    console.arm.resources[blob_svc_id.lower()]["properties"]["deleteRetentionPolicy"] = {"enabled": True, "days": 14}
    cap2 = console.backup({"id": "sa-cap-2"}, {})

    # Manual backup #3: user enables Static Website
    console.arm.resources[blob_svc_id.lower()]["properties"]["staticWebsite"] = {
        "enabled": True,
        "indexDocument": "index.html",
        "errorDocument404Path": "404.html",
    }
    cap3 = console.backup({"id": "sa-cap-3"}, {})

    detail_1_2 = console.change_detail(cap1["runId"], cap2["runId"], sa_id)
    assert detail_1_2["comparison"]["status"] == "warning"
    paths_1_2 = {d["path"] for d in detail_1_2["comparison"]["diffs"]}
    assert "blobServices.properties.changeFeed.enabled" in paths_1_2
    assert "blobServices.properties.deleteRetentionPolicy.days" in paths_1_2

    detail_2_3 = console.change_detail(cap2["runId"], cap3["runId"], sa_id)
    paths_2_3 = {d["path"] for d in detail_2_3["comparison"]["diffs"]}
    assert "blobServices.properties.staticWebsite.enabled" in paths_2_3
    assert "blobServices.properties.staticWebsite.indexDocument" in paths_2_3

    # Restoring parent Storage Account to cap1 restores blobServices/default & fileServices/default too!
    plan = console.bundle_review({
        "runId": cap1["runId"],
        "resourceIds": [sa_id],
        "mode": "update",
        "includeRelated": True,
        "acknowledgeExternal": True,
    })
    assert [act["resourceType"] for act in plan["actions"]] == [
        STORAGE_ACCOUNT,
        STORAGE_BLOB_SERVICE,
        STORAGE_FILE_SERVICE,
    ]
    job: JsonObject = {"id": "sa-restore-exec", "writeAttempted": False}
    outcome = console.bundle_restore(job, {
        "planId": plan["id"],
        "approvalSha256": plan["approvalSha256"],
        "confirmGroup": SID,
    })
    assert outcome["status"] == "Succeeded"
    restored_blob_svc = console.arm.resources[blob_svc_id.lower()]
    assert restored_blob_svc["properties"]["changeFeed"] == {"enabled": False}
    assert restored_blob_svc["properties"]["staticWebsite"] == {"enabled": False}


def test_backup_auto_upgrades_retired_api_version_and_captures_app_service_config_web(tmp_path: Any) -> None:
    console = make_console(tmp_path)
    plan_id = f"{SCOPE}/providers/Microsoft.Web/serverfarms/asp-prod"
    site_id = f"{SCOPE}/providers/Microsoft.Web/sites/app-prod"
    cfg_id = f"{site_id}/config/web"
    kv_id = f"{SCOPE}/providers/Microsoft.KeyVault/vaults/kv-prod-01"

    console.arm.resources[plan_id.lower()] = {
        "id": plan_id, "name": "asp-prod", "type": WEB_PLAN,
        "location": "koreacentral", "sku": {"name": "P1v3", "tier": "Premium0V3"},
        "properties": {"provisioningState": "Succeeded", "reserved": True},
    }
    console.arm.resources[site_id.lower()] = {
        "id": site_id, "name": "app-prod", "type": WEB_SITE,
        "location": "koreacentral", "kind": "app,linux",
        "properties": {"provisioningState": "Succeeded", "serverFarmId": plan_id, "httpsOnly": True},
    }
    console.arm.resources[cfg_id.lower()] = {
        "id": cfg_id, "name": "web", "type": WEB_SITE_CONFIG,
        "properties": {"alwaysOn": True, "ftpsState": "Disabled", "minTlsVersion": "1.2"},
    }
    console.arm.resources[kv_id.lower()] = {
        "id": kv_id, "name": "kv-prod-01", "type": KEY_VAULT,
        "location": "koreacentral",
        "properties": {
            "provisioningState": "Succeeded",
            "tenantId": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "sku": {"family": "A", "name": "standard"},
            "enableRbacAuthorization": True,
        },
    }

    # Simulate Azure retiring 2024-11-01 on Key Vault and advertising 2025-07-01 GA + 2025-09-01-preview
    orig_request = console.arm.request

    def arm_with_kv_retirement(
        method: str, path: str, api_version: str | None = None, body: JsonObject | None = None,
    ) -> JsonObject:
        if path.lower() == kv_id.lower() and api_version == "2024-11-01":
            raise ArmHttpError(
                400,
                "InvalidApiVersionParameter",
                supported_api_versions=("2025-07-01", "2025-09-01-preview"),
            )
        return orig_request(method, path, api_version, body)

    console.arm.request = arm_with_kv_retirement  # type: ignore[method-assign]
    job: JsonObject = {"id": "job-all-res", "phase": "queued"}
    res = console.backup(job, {
        "label": "app-and-kv-ga-fallback",
        "policy": {
            "scopeIds": [f"/subscriptions/{SID}".lower()],
            "types": [WEB_SITE, KEY_VAULT],
            "tags": [],
        },
    })
    assert res["status"] == "Captured"
    assert res["partial"] is False
    # Learned non-preview GA override (2025-07-01, never -preview) is persisted in agent memory
    assert console.agent_memory.compiled_rules()["apiVersions"][KEY_VAULT] == "2025-07-01"
    # App Service backup includes both parent site and contained config/web
    site_run = console.read_run_resource(res["runId"], site_id)
    captured_types = {e["resourceType"] for e in site_run["envelopes"]}
    assert WEB_SITE in captured_types
    assert WEB_SITE_CONFIG in captured_types


def test_agent_harness_handles_reasoning_models_self_repairs_invalid_output_and_discovers_dynamic_api_options(
    tmp_path: Any,
) -> None:
    from armbackup.agent_harness import (
        extract_response_text,
        normalize_analysis_response,
        parse_model_json_object,
        run_agent_harness_loop,
        scan_dynamic_arm_characteristics,
        validate_analysis_response,
    )

    # 1. Reasoning model output extraction (<think> block + output[].content[] + markdown fence)
    reasoning_envelope: JsonObject = {
        "id": "resp_reason_1",
        "output": [
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "internal chain of thought"}]},
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": "<think>Let me analyze the schema carefully {not: json}</think>\nHere is the result:\n```json\n{\"strategy\": \"안전 분리\", \"step_notes\": []}\n```",
                    }
                ],
            },
        ],
    }
    raw_text = extract_response_text(reasoning_envelope)
    parsed_obj = parse_model_json_object(raw_text)
    assert parsed_obj["strategy"] == "안전 분리"

    # 2. Multi-turn Self-Repair Loop: Turn 1 hallucinates ungrounded ARM ID / invalid step -> Critic rejects -> Turn 2 repairs!
    sa_id = f"{SCOPE}/providers/Microsoft.Storage/storageAccounts/stharness01"

    class SelfRepairingModelReasoner:
        def __init__(self) -> None:
            self.calls: list[tuple[str, JsonObject, str | None]] = []

        def invoke_json(
            self,
            task_name: str,
            payload: JsonObject,
            *,
            previous_response_id: str | None = None,
        ) -> tuple[JsonObject, str]:
            self.calls.append((task_name, payload, previous_response_id))
            if len(self.calls) % 2 == 1:
                # Hallucinated step=99 + ungrounded resourceId + empty strategy -> rejected by Critic!
                return (
                    {
                        "strategy": "",
                        "stepNotes": [{"step": 99, "rationale": "wrong step"}],
                        "additionalOptions": [
                            {
                                "resourceId": "/subscriptions/fake/resourceGroups/fake/providers/Microsoft.Storage/storageAccounts/ghost",
                                "path": "properties.futureCustomEndpoint.fqdn",
                                "title": "bad",
                            }
                        ],
                    },
                    "resp_turn_1",
                )
            # Turn 2 inspects previousTurnValidationErrors in envelope and returns grounded snake_case aliases
            assert payload.get("turn") == 2
            assert payload.get("previousTurnValidationErrors")
            return (
                {
                    "summary": "보정 완료된 전역 고유 스토리지 복제 전략",
                    "steps": [
                        {
                            "step_number": 1,
                            "rationale": "검증 루프를 통해 보정된 스토리지 복제 단계",
                            "risk": "low",
                            "verification": "provisioningState=Succeeded 검증",
                        }
                    ],
                    "dynamic_options": [
                        {
                            "resource_id": sa_id,
                            "field_path": "properties.futureCustomEndpoint.fqdn",
                            "title": "차세대 커스텀 엔드포인트 FQDN",
                            "suggested_value": "copy-api.contoso.io",
                            "reason": "신규 Azure API 스키마의 고유 FQDN 충돌 방지",
                            "default_mode": "immediate",
                        }
                    ],
                },
                "resp_turn_2",
            )

    reasoner = SelfRepairingModelReasoner()
    future_body: JsonObject = {
        "id": sa_id,
        "name": "stharness01",
        "type": STORAGE_ACCOUNT,
        "location": "koreacentral",
        "sku": {"name": "Standard_LRS"},
        "kind": "StorageV2",
        "properties": {
            "provisioningState": "Succeeded",
            "futureCustomEndpoint": {"fqdn": "api.contoso.io"},
            "futureExternalVault": {
                "id": f"/subscriptions/{SID}/resourceGroups/rg-sec/providers/Microsoft.KeyVault/vaults/kv-ext-99"
            },
        },
    }

    # Dynamic ARM schema scanner detects unknown future API attributes without static catalog updates
    dyn_scan = scan_dynamic_arm_characteristics(
        resource_id=sa_id,
        resource_type=STORAGE_ACCOUNT,
        body=future_body,
        capture_api_version="2025-08-01",
        effective_api_version="2026-06-01",
        known_edge_targets=set(),
    )
    assert dyn_scan["apiChanged"] is True
    assert any("kv-ext-99" in ref["referenceId"] for ref in dyn_scan["unhandledExternalRefs"])
    assert any(c["path"] == "properties.futureCustomEndpoint.fqdn" for c in dyn_scan["dynamicCollisionCandidates"])

    loop_outcome = run_agent_harness_loop(
        task="analyze_target_and_plan",
        payload={"mode": "clone"},
        invoke_fn=lambda t_name, env, prev_id: reasoner.invoke_json(t_name, env, previous_response_id=prev_id),
        normalize_fn=normalize_analysis_response,
        validate_fn=lambda norm_doc: validate_analysis_response(
            norm_doc,
            expected_steps={1},
            bodies_by_resource_key={sa_id.lower(): future_body["properties"] if False else {"properties": future_body["properties"]}},
            canonical_resources_by_key={sa_id.lower(): sa_id},
        ),
        max_turns=3,
    )
    assert loop_outcome["ok"] is True
    assert loop_outcome["turnsUsed"] == 2
    assert loop_outcome["responseId"] == "resp_turn_2"
    assert loop_outcome["data"]["strategy"] == "보정 완료된 전역 고유 스토리지 복제 전략"
    assert len(loop_outcome["data"]["additionalOptions"]) == 1

    # End-to-end BundleConsole.analyze() pre-display API check:
    # Case A: missing external vault -> analyze() gracefully returns analysis + planGateNote without crashing
    foundry_cfg = FoundryAgentConfig(
        project_endpoint="https://example-foundry.services.ai.azure.com/api/projects/demo",
        model_deployment="o4-mini",
    )
    e2e_reasoner = SelfRepairingModelReasoner()
    console = make_console(tmp_path, foundry=foundry_cfg, reasoner=e2e_reasoner)
    console.arm.resources[sa_id.lower()] = copy.deepcopy(future_body)
    console.save_policy(
        {"id": "pol-h"},
        {"policy": {"scopeIds": [f"/subscriptions/{SID}"], "types": [STORAGE_ACCOUNT], "tags": []}},
    )
    cap = console.backup({"id": "cap-h"}, {})
    analyzed_missing_ext = console.bundle_analyze({
        "runId": cap["runId"],
        "resourceIds": [sa_id],
        "intent": "clone",
        "clonePrefix": "copy",
    })
    assert analyzed_missing_ext["resolvedMode"] == "clone"
    assert analyzed_missing_ext["analysis"]["engineMode"] == "foundry-agent"
    assert analyzed_missing_ext["analysis"]["harnessVersion"] == "2.0"
    assert analyzed_missing_ext["analysis"]["loopTurns"] == 2
    matched_opt = next(
        opt for opt in analyzed_missing_ext["analysis"]["discoveredOptions"]
        if opt["path"] == "properties.futureCustomEndpoint.fqdn"
    )
    assert matched_opt["source"] == "ai-agent"
    assert matched_opt["suggestedValue"] == "copy-api.contoso.io"
    assert analyzed_missing_ext["initialPlan"] is None
    assert analyzed_missing_ext["planGateNote"]

    # Case B: external vault exists in Azure -> analyze() returns ready initialPlan + AI analysis in one pass
    ext_kv_id = f"/subscriptions/{SID}/resourceGroups/rg-sec/providers/Microsoft.KeyVault/vaults/kv-ext-99"
    console.arm.resources[ext_kv_id.lower()] = {
        "id": ext_kv_id,
        "name": "kv-ext-99",
        "type": KEY_VAULT,
        "location": "koreacentral",
        "properties": {"provisioningState": "Succeeded"},
    }
    analyzed_ready = console.bundle_analyze({
        "runId": cap["runId"],
        "resourceIds": [sa_id],
        "intent": "clone",
        "clonePrefix": "copy",
    })
    assert analyzed_ready["initialPlan"] is not None
    assert analyzed_ready["initialPlan"]["agentPlan"]["harnessVersion"] == "2.0"


def test_foundry_client_falls_back_to_direct_model_when_agent_endpoint_or_model_binding_changes(
    monkeypatch: Any,
) -> None:
    from azure.core.credentials import AccessToken

    from armbackup.foundry_agent import FoundryProjectClient

    class FakeCred:
        def get_token(self, *scopes: str, **kwargs: Any) -> AccessToken:
            return AccessToken("fake-bearer", 4102444800)

    client = FoundryProjectClient(
        FoundryAgentConfig(
            project_endpoint="https://aif-pilot.services.ai.azure.com/api/projects/proj-1",
            model_deployment="DeepSeek-R1",
            agent_name="armbackup-restore-agent",
        ),
        FakeCred(),
    )

    class FakeResp:
        def __init__(self, status_code: int, payload: JsonObject, text: str = "") -> None:
            self.status_code = status_code
            self._payload = payload
            self.text = text

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self) -> JsonObject:
            return self._payload

    calls: list[tuple[str, JsonObject]] = []

    def fake_post(url: str, *, headers: dict[str, str], json: JsonObject, timeout: int) -> FakeResp:
        calls.append((url, json))
        if "/agents" in url:
            return FakeResp(404, {"error": "agents API disabled on this endpoint"}, "not found")
        assert json.get("model") == "DeepSeek-R1"
        assert "instructions" in json
        assert "agent_reference" not in json
        return FakeResp(
            200,
            {"id": "resp_direct_r1", "output_text": "<think>reasoning</think>{\"strategy\":\"direct-ok\",\"stepNotes\":[]}"},
        )

    monkeypatch.setattr(client._session, "post", fake_post)
    parsed, rid = client.invoke_json("analyze_target_and_plan", {"mode": "clone"})
    assert rid == "resp_direct_r1"
    assert parsed["strategy"] == "direct-ok"


def test_a_private_ip_that_azure_refuses_is_replaced_only_in_a_clone(tmp_path: Any) -> None:
    engine = make_console(tmp_path).agent_orchestrator.procedure_engine
    # The code and wording Azure really answers with, for load balancers and network interfaces alike.
    refused = ArmHttpError(400, "PrivateIPAddressIsAllocated", error_message=(
        "IP configuration fe-b is using the private IP address 10.10.1.21 which is already allocated to resource nic-1."))
    front_ends = [{"name": name, "properties": {"privateIPAddress": address}}
                  for name, address in (("fe-a", "10.10.1.20"), ("fe-b", "10.10.1.21"))]
    action: JsonObject = {"resourceType": "microsoft.network/loadbalancers",
                          "body": {"properties": {"frontendIPConfigurations": front_ends}}}

    def remedy(mode: str) -> JsonObject | None:
        return engine.try_known_remediation(
            action=action, exc=refused, mode=mode, subscription_id="", tried_rule_ids=set(),
            live_situation={"subnetCidrs": ["10.10.1.0/24"], "occupiedIps": ["10.10.1.21", "10.10.1.240"]})

    assert remedy("update") is None and remedy("create") is None
    result = remedy("clone")
    assert result is not None and result["fieldPath"].startswith("properties.frontendIPConfigurations[name=fe-b]")
    assert [item["properties"]["privateIPAddress"] for item in front_ends] == ["10.10.1.20", "10.10.1.239"]


def test_execution_error_probes_live_azure_state_replans_and_evolves_storage_account_plan(
    tmp_path: Any,
) -> None:
    foundry_cfg = FoundryAgentConfig(
        project_endpoint="https://example-foundry.services.ai.azure.com/api/projects/demo",
        model_deployment="gpt-4.1",
    )

    class LiveAwareReplanReasoner:
        def __init__(self) -> None:
            self.calls: list[tuple[str, JsonObject]] = []

        def invoke_json(
            self,
            task_name: str,
            payload: JsonObject,
            *,
            previous_response_id: str | None = None,
        ) -> tuple[JsonObject, str]:
            self.calls.append((task_name, payload))
            if task_name == "diagnose_step_failure_and_revise_plan":
                live_sit = payload.get("liveSituation") or {}
                assert "summary" in live_sit
                err_code = str(payload.get("errorCode") or "")
                if "IPAddressAlreadyAllocated" in err_code:
                    assert "10.10.1.250" in (live_sit.get("occupiedIps") or [])
                    return (
                        {
                            "action": "patch_conflict_value",
                            "fieldPath": "properties.frontendIPConfigurations[name=fe-priv].properties.privateIPAddress",
                            "patchValue": "10.10.1.240",
                            "reason": "실시간 서브넷 점유 IP 확인 결과 10.10.1.250이 사용 중이어서 10.10.1.240으로 변경해 재실행합니다.",
                        },
                        f"resp_diag_{len(self.calls)}",
                    )
                if "ProvisioningFailed" in err_code or "LegacyFieldRejected" in err_code:
                    return (
                        {
                            "action": "drop_field",
                            "fieldPath": "properties.probes",
                            "reason": "비동기 프로비저닝 실패 원인 하위 구성(properties.probes)을 제외하고 재실행합니다.",
                        },
                        f"resp_diag_{len(self.calls)}",
                    )
            return (
                {
                    "strategy": "Storage Account에 보관·진화되는 내부 Load Balancer 복제 전략",
                    "stepNotes": [{"step": 1, "rationale": "서브넷 정적 IP 바인딩 및 Load Balancer 복제", "risk": "low"}],
                },
                f"resp_plan_{len(self.calls)}",
            )

    reasoner = LiveAwareReplanReasoner()
    console = make_console(tmp_path, foundry=foundry_cfg, reasoner=reasoner)

    vnet_id = f"{SCOPE}/providers/Microsoft.Network/virtualNetworks/vnet-replan"
    subnet_id = f"{vnet_id}/subnets/sbn-app"
    ilb_id = f"{SCOPE}/providers/Microsoft.Network/loadBalancers/ilb-app-01"

    console.arm.resources[vnet_id.lower()] = {
        "id": vnet_id,
        "name": "vnet-replan",
        "type": "Microsoft.Network/virtualNetworks",
        "location": "koreacentral",
        "properties": {
            "provisioningState": "Succeeded",
            "addressSpace": {"addressPrefixes": ["10.10.0.0/16"]},
            "subnets": [
                {
                    "id": subnet_id,
                    "name": "sbn-app",
                    "properties": {
                        "provisioningState": "Succeeded",
                        "addressPrefix": "10.10.1.0/24",
                        "ipConfigurations": [
                            {"id": "other-nic/ipConfigurations/ip1", "properties": {"privateIPAddress": "10.10.1.250"}}
                        ],
                    },
                }
            ],
        },
    }
    console.arm.resources[subnet_id.lower()] = {
        **copy.deepcopy(console.arm.resources[vnet_id.lower()]["properties"]["subnets"][0]),
        "type": "Microsoft.Network/virtualNetworks/subnets",
    }
    console.arm.resources[ilb_id.lower()] = {
        "id": ilb_id,
        "name": "ilb-app-01",
        "type": "Microsoft.Network/loadBalancers",
        "location": "koreacentral",
        "sku": {"name": "Standard"},
        "properties": {
            "provisioningState": "Succeeded",
            "probes": [{"name": "legacy-probe", "properties": {"protocol": "Tcp", "port": 8080}}],
            "frontendIPConfigurations": [
                {
                    "name": "fe-priv",
                    "properties": {
                        "privateIPAllocationMethod": "Static",
                        "privateIPAddress": "10.10.1.10",
                        "subnet": {"id": subnet_id},
                    },
                }
            ],
        },
    }

    console.save_policy(
        {"id": "pol-ilb"},
        {"policy": {"scopeIds": [f"/subscriptions/{SID}"], "types": ["microsoft.network/loadbalancers"], "tags": []}},
    )
    cap = console.backup({"id": "cap-ilb"}, {})

    # 1. First analyze builds & saves plan to Storage Account (console/agent-plans/*)
    first_analyze = console.bundle_analyze({
        "runId": cap["runId"],
        "resourceIds": [ilb_id],
        "intent": "clone",
        "clonePrefix": "copy",
    })
    assert first_analyze["initialPlan"] is not None
    assert first_analyze["initialPlan"]["agentPlan"]["planStore"]["stored"] is True
    assert first_analyze["initialPlan"]["agentPlan"]["planStore"]["cacheHit"] is False
    assert console.archive.names("console/agent-plans/cache")
    assert console.archive.names("console/agent-plans/blueprints")
    calls_after_first = len(reasoner.calls)

    # 2. Second analyze with identical context hits Storage Account fast-reference cache (ZERO extra LLM calls!)
    second_analyze = console.bundle_analyze({
        "runId": cap["runId"],
        "resourceIds": [ilb_id],
        "intent": "clone",
        "clonePrefix": "copy",
    })
    assert second_analyze["initialPlan"]["agentPlan"]["planStore"]["cacheHit"] is True
    assert len(reasoner.calls) == calls_after_first

    # 3. Force ILB clone plan with colliding IP 10.10.1.250 and execute with 2 sequential Azure failures:
    #    Attempt 1 -> HTTP 400 IPAddressAlreadyAllocated (live subnet probe -> replans to 10.10.1.240)
    #    Attempt 2 -> Async provisioningState=Failed with error LegacyFieldRejected (live target probe -> drops legacyUnsupportedFlag)
    #    Attempt 3 -> Succeeded!
    plan = console.bundle_review({
        "runId": cap["runId"],
        "resourceIds": [ilb_id],
        "mode": "clone",
        "clonePrefix": "copy",
        "includeRelated": True,
        "acknowledgeExternal": True,
        "overrides": [
            {
                "resourceId": ilb_id,
                "path": "properties.frontendIPConfigurations[name=fe-priv].properties.privateIPAddress",
                "value": "10.10.1.250",
            }
        ],
    })
    copy_ilb_id = f"{SCOPE}/providers/Microsoft.Network/loadBalancers/copy-ilb-app-01"
    orig_req = console.arm.request
    put_attempts = 0

    def simulated_arm(method: str, path: str, api_version: str | None = None, body: JsonObject | None = None) -> JsonObject:
        nonlocal put_attempts
        if method == "PUT" and path.lower() == copy_ilb_id.lower() and isinstance(body, dict):
            put_attempts += 1
            cur_ip = body["properties"]["frontendIPConfigurations"][0]["properties"]["privateIPAddress"]
            if cur_ip == "10.10.1.250":
                raise ArmHttpError(400, "IPAddressAlreadyAllocated", target="properties.frontendIPConfigurations[0].properties.privateIPAddress")
            if body.get("properties", {}).get("probes"):
                # Simulate async 200 PUT followed by Failed provisioningState on live GET
                stored = copy.deepcopy(body)
                stored["id"] = copy_ilb_id
                stored["name"] = "copy-ilb-app-01"
                stored["type"] = "Microsoft.Network/loadBalancers"
                stored["properties"]["provisioningState"] = "Failed"
                stored["properties"]["error"] = {
                    "code": "LegacyFieldRejected",
                    "target": "properties.probes",
                    "message": "Property probes caused async provisioning failure",
                }
                console.arm.resources[copy_ilb_id.lower()] = stored
                return copy.deepcopy(stored)
        return orig_req(method, path, api_version, body)

    console.arm.request = simulated_arm  # type: ignore[method-assign]
    job: JsonObject = {"id": "11111111-2222-3333-4444-555555555555", "writeAttempted": False}
    outcome = console.bundle_restore(job, {
        "planId": plan["id"],
        "approvalSha256": plan["approvalSha256"],
        "confirmGroup": "rg-lab",
    })
    assert outcome["status"] == "Succeeded"
    assert put_attempts == 3
    assert outcome["agent"]["planVersion"] == 3
    assert outcome["agent"]["evolvedBlueprint"]["generation"] == 2
    assert outcome["agent"]["evolvedBlueprint"]["maturity"] == "battle-hardened"
    created_ilb = console.arm.resources[copy_ilb_id.lower()]
    assert created_ilb["properties"]["frontendIPConfigurations"][0]["properties"]["privateIPAddress"] == "10.10.1.240"
    assert not created_ilb["properties"].get("probes")

    # 4. Next clone ('dr' prefix) inherits Generation 2 evolved blueprint from Storage Account upfront!
    next_plan = console.bundle_review({
        "runId": cap["runId"],
        "resourceIds": [ilb_id],
        "mode": "clone",
        "clonePrefix": "dr",
        "includeRelated": True,
        "acknowledgeExternal": True,
    })
    assert next_plan["agentPlan"]["planStore"]["blueprintGeneration"] == 2
    assert next_plan["agentPlan"]["planStore"]["blueprintMaturity"] == "battle-hardened"
    status_info = console.agent_status()
    assert status_info["planStore"]["battleHardenedCount"] >= 1


def test_partial_bundle_clone_failure_builds_replan_proposal_and_resumes_already_created_companions(
    tmp_path: Any,
) -> None:
    console = make_console(tmp_path)
    pip_id = f"{SCOPE}/providers/Microsoft.Network/publicIPAddresses/pip-front-01"
    lb_id = f"{SCOPE}/providers/Microsoft.Network/loadBalancers/lb-front-01"

    console.arm.resources[pip_id.lower()] = {
        "id": pip_id,
        "name": "pip-front-01",
        "type": "Microsoft.Network/publicIPAddresses",
        "location": "koreacentral",
        "sku": {"name": "Standard"},
        "properties": {"provisioningState": "Succeeded", "publicIPAllocationMethod": "Static"},
    }
    console.arm.resources[lb_id.lower()] = {
        "id": lb_id,
        "name": "lb-front-01",
        "type": "Microsoft.Network/loadBalancers",
        "location": "koreacentral",
        "sku": {"name": "Standard"},
        "properties": {
            "provisioningState": "Succeeded",
            "frontendIPConfigurations": [
                {"name": "fe-pub", "properties": {"publicIPAddress": {"id": pip_id}}}
            ],
        },
    }
    console.save_policy(
        {"id": "pol-lb"},
        {
            "policy": {
                "scopeIds": [f"/subscriptions/{SID}"],
                "types": ["microsoft.network/loadbalancers"],
                "tags": [],
            }
        },
    )
    cap = console.backup({"id": "cap-lb"}, {})
    plan1 = console.bundle_review({
        "runId": cap["runId"],
        "resourceIds": [lb_id],
        "mode": "clone",
        "clonePrefix": "copy",
        "includeRelated": True,
        "acknowledgeExternal": True,
    })
    copy_pip_id = f"{SCOPE}/providers/Microsoft.Network/publicIPAddresses/copy-pip-front-01"
    copy_lb_id = f"{SCOPE}/providers/Microsoft.Network/loadBalancers/copy-lb-front-01"

    orig_req = console.arm.request
    fail_lb_once = True

    def arm_fail_lb(method: str, path: str, api_version: str | None = None, body: JsonObject | None = None) -> JsonObject:
        if fail_lb_once and method == "PUT" and path.lower() == copy_lb_id.lower():
            raise ArmHttpError(403, "AuthorizationFailed")
        return orig_req(method, path, api_version, body)

    console.arm.request = arm_fail_lb  # type: ignore[method-assign]
    failed_job_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    job1: JsonObject = {"id": failed_job_id, "scope": console.config.scope, "writeAttempted": False}
    console.jobs[failed_job_id] = job1
    with pytest.raises(ArmHttpError):
        console.bundle_restore(job1, {
            "planId": plan1["id"],
            "approvalSha256": plan1["approvalSha256"],
            "confirmGroup": "rg-lab",
        })

    # Step 1 (copy-pip-front-01) succeeded in Azure; Step 2 failed -> replanProposal recorded with live state!
    assert copy_pip_id.lower() in console.arm.resources
    assert "replanProposal" in job1
    proposal = job1["replanProposal"]
    assert proposal["failedJobId"] == failed_job_id
    assert proposal["alreadyAppliedResourceIds"] == [copy_pip_id]
    assert "선행 완료 1개" in proposal["liveSummary"]

    # Operator fixes RBAC and triggers replan with failureContext -> copy-pip-front-01 is reused instead of failing!
    fail_lb_once = False
    plan2 = console.bundle_review({
        "runId": cap["runId"],
        "resourceIds": [lb_id],
        "mode": "clone",
        "clonePrefix": "copy",
        "includeRelated": True,
        "acknowledgeExternal": True,
        "failureContext": {"failedJobId": failed_job_id},
    })
    pip_act = next(a for a in plan2["actions"] if a["resourceId"].lower() == copy_pip_id.lower())
    assert pip_act["wasPresent"] is True

    job2: JsonObject = {"id": "bbbbbbbb-cccc-dddd-eeee-ffffffffffff", "scope": console.config.scope, "writeAttempted": False}
    outcome2 = console.bundle_restore(job2, {
        "planId": plan2["id"],
        "approvalSha256": plan2["approvalSha256"],
        "confirmGroup": "rg-lab",
    })
    assert outcome2["status"] == "Succeeded"
    assert copy_lb_id.lower() in console.arm.resources


def test_learn_mcp_sanitizer_streamable_http_client_and_foundry_mcp_integration(tmp_path: Any) -> None:
    import json

    from armbackup.foundry_agent import FoundryProjectClient, RestoreAgentOrchestrator
    from armbackup.learn_mcp import (
        DEFAULT_LEARN_MCP_URL,
        LEARN_MCP_SERVER_LABEL,
        MicrosoftLearnMcpClient,
        sanitize_learn_query,
        validate_learn_doc_url,
    )

    # 1. Privacy sanitizer strips subscription UUIDs, resource group/resource names, IPv4, and secrets
    raw_query = (
        f"Azure ARM /subscriptions/{SID}/resourceGroups/rg-secret-customer/providers/"
        "Microsoft.Storage/storageAccounts/stsecretprod01 error VaultAlreadyExists "
        "10.240.12.88 client_secret=superSecretTokenValue123456"
    )
    sanitized = sanitize_learn_query(raw_query)
    assert SID not in sanitized
    assert "rg-secret-customer" not in sanitized
    assert "stsecretprod01" not in sanitized
    assert "10.240.12.88" not in sanitized
    assert "superSecretTokenValue123456" not in sanitized
    assert "Microsoft.Storage/storageAccounts" in sanitized
    assert "VaultAlreadyExists" in sanitized

    assert validate_learn_doc_url("https://learn.microsoft.com/en-us/azure/storage/common/storage-account-overview?tabs=azure-portal#naming") == (
        "https://learn.microsoft.com/en-us/azure/storage/common/storage-account-overview"
    )
    assert validate_learn_doc_url("https://evil.example.com/azure/storage") == ""

    # 2. Streamable HTTP MCP client handles session negotiation, SSE + JSON responses, LRU cache, and 404 session expiry recovery
    json_mod = json
    mcp_calls: list[JsonObject] = []
    session_expired_once = {"triggered": False}

    class FakeHttpResponse:
        def __init__(self, status_code: int, text: str, content_type: str = "application/json", headers: dict[str, str] | None = None) -> None:
            self.status_code = status_code
            self.text = text
            self.headers = {"Content-Type": content_type, **(headers or {})}

        def json(self) -> Any:
            return json_mod.loads(self.text) if self.text else {}

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class FakeHttpSession:
        def post(
            self,
            url: str,
            *,
            headers: dict[str, str] | None = None,
            json: JsonObject | None = None,
            timeout: float = 8,
        ) -> FakeHttpResponse:
            assert url == DEFAULT_LEARN_MCP_URL
            payload = json or {}
            hdrs = headers or {}
            mcp_calls.append({"method": payload.get("method"), "session": hdrs.get("Mcp-Session-Id", ""), "params": payload.get("params")})
            method = payload.get("method")
            if method == "initialize":
                return FakeHttpResponse(
                    200,
                    json_mod.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}}}),
                    headers={"Mcp-Session-Id": "sess-learn-1"},
                )
            if method == "notifications/initialized":
                return FakeHttpResponse(202, "")
            if method == "tools/call":
                params = payload["params"]
                if params["name"] == "microsoft_docs_search":
                    inner = json_mod.dumps({
                        "results": [
                            {
                                "title": "Resolve storage account naming and custom domain conflicts",
                                "contentUrl": "https://learn.microsoft.com/en-us/azure/storage/common/storage-account-create?wt.mc_id=test",
                                "content": "Storage account names must be globally unique across Azure (3-24 lowercase letters and numbers).",
                            },
                            {
                                "title": "Untrusted external link ignored",
                                "contentUrl": "https://example.org/phishing",
                                "content": "Must be filtered out",
                            },
                        ]
                    })
                    sse_text = (
                        "event: message\n"
                        f'data: {json_mod.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {"content": [{"type": "text", "text": inner}]}})}\n\n'
                    )
                    return FakeHttpResponse(200, sse_text, content_type="text/event-stream")
                if params["name"] == "microsoft_docs_fetch":
                    if not session_expired_once["triggered"]:
                        session_expired_once["triggered"] = True
                        return FakeHttpResponse(404, "Session expired")
                    md_body = "# Storage Account Custom Domain\n\nRegister CNAME before binding `properties.customDomain.name`."
                    return FakeHttpResponse(
                        200,
                        json_mod.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {"content": [{"type": "text", "text": md_body}]}}),
                    )
            return FakeHttpResponse(400, "unexpected")

    learn_client = MicrosoftLearnMcpClient(session=FakeHttpSession())
    docs = learn_client.search_docs("Microsoft.Storage/storageAccounts customDomain conflict")
    assert len(docs) == 1
    assert docs[0]["title"] == "Resolve storage account naming and custom domain conflicts"
    assert docs[0]["url"] == "https://learn.microsoft.com/en-us/azure/storage/common/storage-account-create"

    # Second identical search hits cache without extra HTTP calls
    calls_before_cache = len(mcp_calls)
    cached_docs = learn_client.search_docs("Microsoft.Storage/storageAccounts customDomain conflict")
    assert cached_docs == docs
    assert len(mcp_calls) == calls_before_cache

    # Fetch doc recovers transparently when Mcp-Session-Id expires (HTTP 404 -> re-initialize -> retry)
    fetched = learn_client.fetch_doc("https://learn.microsoft.com/en-us/azure/storage/common/storage-account-create")
    assert fetched is not None
    assert "customDomain.name" in fetched["markdown"]

    # 3. FoundryProjectClient attaches remote `type: "mcp"` tool, auto-approves `mcp_approval_request`, and falls back if unsupported
    foundry_requests: list[tuple[str, JsonObject | None]] = []

    from azure.core.credentials import AccessToken

    class FakeFoundryCred:
        def get_token(self, *scopes: str, **kwargs: Any) -> AccessToken:
            return AccessToken("fake-aad-token", 9999999999)

    class FakeFoundryResp:
        def __init__(self, status_code: int, payload: JsonObject) -> None:
            self.status_code = status_code
            self.ok = 200 <= status_code < 300
            self._payload = payload
            self.text = json_mod.dumps(payload)

        def json(self) -> JsonObject:
            return self._payload

        def raise_for_status(self) -> None:
            if not self.ok:
                raise RuntimeError(f"HTTP {self.status_code}")

    class FakeFoundrySession:
        def __init__(self, *, reject_mcp: bool = False) -> None:
            self.reject_mcp = reject_mcp
            self.response_turn = 0

        def post(
            self,
            url: str,
            *,
            headers: dict[str, str] | None = None,
            json: JsonObject | None = None,
            timeout: float = 25,
        ) -> FakeFoundryResp:
            body = json
            foundry_requests.append((url, body))
            if url.endswith("/agents?api-version=v1"):
                if self.reject_mcp and body and body.get("definition", {}).get("tools"):
                    return FakeFoundryResp(400, {"error": {"message": "Unsupported tool type: mcp"}})
                return FakeFoundryResp(200, {"version": "1", "name": "armbackup-restore-agent"})
            if "/agents/" in url and "/versions" in url:
                if self.reject_mcp and body and body.get("definition", {}).get("tools"):
                    return FakeFoundryResp(400, {"error": {"message": "Unsupported tool type: mcp"}})
                return FakeFoundryResp(200, {"version": "1", "name": "armbackup-restore-agent"})
            if url.endswith("/openai/v1/responses"):
                self.response_turn += 1
                if self.response_turn == 1:
                    # Emit an MCP approval request for microsoft_learn
                    return FakeFoundryResp(200, {
                        "id": "resp_1",
                        "output": [{
                            "type": "mcp_approval_request",
                            "id": "mcpr_123",
                            "server_label": LEARN_MCP_SERVER_LABEL,
                            "name": "microsoft_docs_search",
                        }],
                    })
                return FakeFoundryResp(200, {
                    "id": "resp_2",
                    "output_text": '{"strategy": "Grounded via Learn MCP", "steps": [], "discoveredOptions": []}',
                    "output": [{
                        "type": "mcp_call",
                        "server_label": LEARN_MCP_SERVER_LABEL,
                        "name": "microsoft_docs_search",
                        "arguments": '{"query":"Azure Storage customDomain"}',
                        "output": json_mod.dumps({
                            "results": [{
                                "title": "Configure a custom domain name for your Azure Storage account",
                                "contentUrl": "https://learn.microsoft.com/en-us/azure/storage/blobs/storage-custom-domain-name",
                                "content": "Verify CNAME record before setting customDomain.",
                            }]
                        }),
                    }],
                })
            return FakeFoundryResp(500, {})

    json_mod = json
    f_cfg = FoundryAgentConfig(
        project_endpoint="https://acct.services.ai.azure.com/api/projects/proj1",
        model_deployment="gpt-4.1",
        learn_mcp_enabled=True,
    )
    f_client = FoundryProjectClient(f_cfg, FakeFoundryCred(), session=FakeFoundrySession())
    out, resp_id = f_client.invoke_json("analyze_target_and_plan", {"mode": "clone"})
    assert out is not None
    assert resp_id == "resp_2"
    assert out["strategy"] == "Grounded via Learn MCP"
    # Verify agent creation included Microsoft Learn MCP tool
    ver_calls = [b for u, b in foundry_requests if "/agents" in u and b]
    assert ver_calls[0]["definition"]["tools"][0]["type"] == "mcp"
    assert ver_calls[0]["definition"]["tools"][0]["server_url"] == DEFAULT_LEARN_MCP_URL
    # Verify approval response was automatically sent on second /responses call
    resp_calls = [b for u, b in foundry_requests if u.endswith("/openai/v1/responses") and b]
    assert len(resp_calls) == 2
    assert resp_calls[1]["previous_response_id"] == "resp_1"
    assert resp_calls[1]["input"][0] == {"type": "mcp_approval_response", "approve": True, "approval_request_id": "mcpr_123"}
    assert len(f_client.last_mcp_activity) == 1
    assert f_client.last_mcp_activity[0]["references"][0]["url"] == "https://learn.microsoft.com/en-us/azure/storage/blobs/storage-custom-domain-name"

    # Verify graceful fallback when endpoint/model rejects `type: "mcp"`
    foundry_requests.clear()
    fallback_client = FoundryProjectClient(f_cfg, FakeFoundryCred(), session=FakeFoundrySession(reject_mcp=True))
    v = fallback_client.ensure_agent()
    assert v == "armbackup-restore-agent"
    assert fallback_client._mcp_unsupported is True

    # 4. On-demand `learnDocsQuery` loop in `RestoreAgentOrchestrator` + `LiveConsole` integration (when evolution trigger fires)
    class LearnRequestingReasoner:
        def __init__(self) -> None:
            self.turn = 0

        def ensure_agent(self) -> str:
            return "armbackup-restore-agent"

        def invoke_json(
            self,
            task: str,
            payload: JsonObject,
            *,
            previous_response_id: str = "",
        ) -> tuple[JsonObject, str]:
            self.turn += 1
            if "microsoftLearnDocs" not in payload or not isinstance(payload["microsoftLearnDocs"], list):
                return {"learnDocsQuery": "Azure Storage Account customDomain PUT conflict"}, "r_learn_1"
            assert payload["microsoftLearnDocs"][0]["url"].startswith("https://learn.microsoft.com/")
            steps = payload["steps"]
            return {
                "strategy": "Microsoft Learn 공식 문서 확인 결과를 반영해 스토리지 계정 복제 절차를 검증했습니다.",
                "stepNotes": [{"step": s["step"], "rationale": "Learn MCP 검증 완료", "risk": "low"} for s in steps],
                "additionalOptions": [],
            }, "r_learn_2"

    sa_id = f"{SCOPE}/providers/Microsoft.Storage/storageAccounts/stlearn01"
    base_c = make_console(tmp_path / "learn-archive", foundry=f_cfg, reasoner=LearnRequestingReasoner())
    base_c.learn_mcp = learn_client
    base_c.agent_orchestrator.learn_mcp = learn_client
    console = base_c
    console.arm.resources[sa_id.lower()] = {
        "id": sa_id,
        "name": "stlearn01",
        "type": "Microsoft.Storage/storageAccounts",
        "location": "koreacentral",
        "kind": "StorageV2",
        "sku": {"name": "Standard_LRS"},
        "properties": {"provisioningState": "Succeeded"},
    }
    console.save_policy({"id": "p-sa"}, {"policy": {"scopeIds": [f"/subscriptions/{SID}"], "types": [STORAGE_ACCOUNT], "tags": []}})
    cap = console.backup({"id": "c-sa"}, {})
    analyzed = console.bundle_analyze({
        "runId": cap["runId"],
        "resourceIds": [sa_id],
        "intent": "clone",
        "clonePrefix": "dr",
        "forceReplan": True,
    })
    agent_plan = analyzed["analysis"]
    assert agent_plan["engineMode"] == "foundry-agent"
    assert len(agent_plan["learnReferences"]) >= 1
    assert agent_plan["learnReferences"][0]["url"].startswith("https://learn.microsoft.com/")
    status = console.agent_status()
    assert status["learnMcp"]["enabled"] is True
    assert status["learnMcp"]["endpoint"] == DEFAULT_LEARN_MCP_URL
    assert status["learnMcp"]["queryCount"] >= 1
    assert isinstance(console.agent_orchestrator, RestoreAgentOrchestrator)


def test_a_runbook_rule_keeps_a_value_inside_a_list_for_each_named_entry(tmp_path: Any) -> None:
    from armbackup.procedure_store import (
        render_updated_procedure_markdown,
        validate_procedure_spec,
        write_path_value,
    )

    console = make_console(tmp_path)
    detail = console.procedure_detail("microsoft.network/loadbalancers")
    spec = copy.deepcopy(detail["spec"])
    spec["projection"]["immutablePaths"].append(
        {"path": "properties.probes[*].properties.port", "reason": "프로브 포트는 운영팀이 관리합니다."})
    console.save_procedure_markdown({
        "slug": detail["slug"], "markdown": render_updated_procedure_markdown(detail["markdown"], spec), "summary": "포트 유지"})

    def balancer(*probes: tuple[str, int]) -> JsonObject:
        return {"properties": {"probes": [{"name": name, "properties": {"port": port}} for name, port in probes]}}

    def restore(body: JsonObject, live: JsonObject) -> list[str]:
        adjustments, _ = console.agent_orchestrator.procedure_engine.apply_projection_and_migrations(
            body=body, live_body=live, mode="update", resource_type="microsoft.network/loadbalancers",
            capture_api="2024-05-01", target_api="2024-05-01")
        return [item["path"] for item in adjustments]

    body = balancer(("web", 80), ("api", 81), ("deleted", 82))
    assert restore(body, balancer(("added", 9003), ("api", 9001), ("web", 80))) == ["properties.probes[name=api].properties.port"]
    assert body == balancer(("web", 80), ("api", 9001), ("deleted", 82))
    with pytest.raises(BackupError, match="이름으로 구분할 수 없는"):
        restore(balancer(("web", 80), ("web", 81)), balancer(("web", 9000)))

    assert write_path_value(body, "properties.probes[*].properties.port", 7)
    assert body == balancer(("web", 7), ("api", 7), ("deleted", 7))
    assert not write_path_value(body, "properties.probes.properties.port", 8)
    assert body == balancer(("web", 7), ("api", 7), ("deleted", 7))
    spec["projection"]["immutablePaths"][-1]["path"] = "properties.probes[*]"
    with pytest.raises(BackupError, match=r"\[\*\]를 빼고"):
        validate_procedure_spec(spec)


def test_procedure_runbook_markdown_edit_and_rollback_alters_restore_clone_without_code_change(
    tmp_path: Any,
) -> None:
    import json

    from armbackup.procedure_store import (
        parse_procedure_markdown,
        render_updated_procedure_markdown,
    )

    # Verify every bundled seed Runbook parses cleanly
    console = make_console(tmp_path)
    overview = console.procedures_overview()
    assert len(overview["procedures"]) >= 25
    sa_detail = console.procedure_detail(STORAGE_ACCOUNT)
    assert sa_detail["source"] == "seed"
    assert sa_detail["revision"] == 1
    assert sa_detail["spec"]["apiPolicy"]["preferredApiVersion"] == "2025-08-01"

    # Capture a storage account containing an obsolete field & legacy field name
    sa_id = f"{SCOPE}/providers/Microsoft.Storage/storageAccounts/stproc01"
    console.arm.resources[sa_id.lower()] = {
        "id": sa_id,
        "name": "stproc01",
        "type": "Microsoft.Storage/storageAccounts",
        "location": "koreacentral",
        "kind": "StorageV2",
        "sku": {"name": "Standard_LRS"},
        "properties": {
            "provisioningState": "Succeeded",
            "minimumTlsVersion": "TLS1_2",
            "obsoleteFlag2024": "remove-via-runbook",
            "routingTag": "hub-east",
        },
    }
    console.save_policy({"id": "p-proc"}, {"policy": {"scopeIds": [f"/subscriptions/{SID}"], "types": [STORAGE_ACCOUNT], "tags": []}})
    cap = console.backup({"id": "c-proc"}, {})

    # Operator edits ONLY the Markdown Runbook (NO Python code changes!):
    # - Upgrades preferredApiVersion to 2026-01-01 (marks 2025-08-01 deprecated)
    # - Adds properties.obsoleteFlag2024 to stripPaths
    # - Adds a customOverride enforcing allowSharedKeyAccess=False on clone
    # - Adds a custom Runbook option for properties.routingTag
    edited_spec = copy.deepcopy(sa_detail["spec"])
    edited_spec["apiPolicy"]["preferredApiVersion"] = "2026-01-01"
    edited_spec["apiPolicy"]["deprecatedApiVersions"] = ["2025-08-01"]
    edited_spec["projection"]["stripPaths"].append("properties.obsoleteFlag2024")
    edited_spec["projection"]["customOverrides"].append({
        "op": "set-value",
        "path": "properties.allowSharedKeyAccess",
        "whenModes": ["clone"],
        "value": False,
        "reason": "운영 보안 절차: 복제 스토리지 계정은 공유 키 접근을 기본 비활성화합니다.",
    })
    edited_spec["options"].append({
        "id": "routing-tag",
        "path": "properties.routingTag",
        "title": "라우팅 식별 태그",
        "whenModes": ["clone"],
        "whenPresentOnly": True,
        "suggestedPrefix": "dr",
        "defaultMode": "input",
        "deferredStrategy": "drop",
        "reason": "복제 환경의 라우팅 태그를 분리합니다.",
        "portalGuide": "포털에서 라우팅 태그를 후속 지정합니다.",
    })
    edited_md = render_updated_procedure_markdown(sa_detail["markdown"], edited_spec)
    validated = console.validate_procedure_markdown({"markdown": edited_md})
    assert validated["valid"] is True
    assert validated["preferredApiVersion"] == "2026-01-01"

    saved_detail = console.save_procedure_markdown({
        "slug": sa_detail["slug"],
        "markdown": edited_md,
        "summary": "2026-01-01 API 전환 및 복제 보안 기본값 추가",
    })
    assert saved_detail["revision"] == 2
    assert saved_detail["source"] == "operator"
    assert parse_procedure_markdown(saved_detail["markdown"])["revision"] == 2

    # Analyze & review clone -> immediately reflects Runbook v2 with ZERO LLM calls!
    analyzed = console.bundle_analyze({
        "runId": cap["runId"],
        "resourceIds": [sa_id],
        "intent": "clone",
        "clonePrefix": "dr",
    })
    assert analyzed["analysis"]["engineMode"] == "procedure-runbook"
    assert analyzed["analysis"]["llmInvoked"] is False
    rb_opt = next(o for o in analyzed["analysis"]["discoveredOptions"] if o["path"] == "properties.routingTag")
    assert rb_opt["source"] == "procedure-runbook"
    assert rb_opt["suggestedValue"] == "dr-hub-east"

    plan = console.bundle_review({
        "runId": cap["runId"],
        "resourceIds": [sa_id],
        "mode": "clone",
        "clonePrefix": "dr",
        "includeRelated": True,
        "acknowledgeExternal": True,
    })
    root_act = next(a for a in plan["actions"] if a["resourceType"] == STORAGE_ACCOUNT)
    assert root_act["apiVersion"] == "2026-01-01"
    assert root_act["procedureRevision"] == 2

    job_id = "22222222-3333-4444-5555-666666666666"
    outcome = console.bundle_restore(
        {"id": job_id, "writeAttempted": False},
        {"planId": plan["id"], "approvalSha256": plan["approvalSha256"], "confirmGroup": GROUP},
    )
    assert outcome["status"] == "Succeeded"
    cloned_id = f"{SCOPE}/providers/Microsoft.Storage/storageAccounts/drstproc01".lower()
    cloned_doc = console.arm.resources[cloned_id]
    assert "obsoleteFlag2024" not in cloned_doc["properties"]
    assert cloned_doc["properties"]["allowSharedKeyAccess"] is False

    # Verify Flight Recorder persisted full execution manifest and api-calls.jsonl
    fb_detail = console.feedback_execution_detail(job_id)
    assert fb_detail["manifest"]["jobId"] == job_id
    assert fb_detail["manifest"]["llmInvoked"] is False
    put_calls = [c for c in fb_detail["apiCalls"] if c["method"] == "PUT" and "drstproc01" in c["path"].lower()]
    assert len(put_calls) >= 1
    assert put_calls[0]["apiVersion"] == "2026-01-01"

    # Rollback to initial Seed -> immediately restores v1 API policy (2025-08-01) while keeping history!
    reset_detail = console.rollback_procedure_markdown({
        "slug": sa_detail["slug"],
        "historyBlob": "",
        "resetToSeed": True,
    })
    assert reset_detail["source"] == "seed"
    assert reset_detail["spec"]["apiPolicy"]["preferredApiVersion"] == "2025-08-01"
    assert len(reset_detail["history"]) >= 2
    _ = json.dumps(reset_detail["spec"])

    # Verify evolution_scope performs a single procedure prefix listing and invalidates on write
    proc_list_calls: list[str] = []
    orig_names = console.archive.names

    def counting_names(prefix: str, *, limit: int = 1000) -> list[str]:
        if prefix.startswith("console/procedures"):
            proc_list_calls.append(prefix)
        return orig_names(prefix, limit=limit)

    with patch.object(console.archive, "names", side_effect=counting_names):
        with console.agent_memory.evolution_scope():
            for rtype in (STORAGE_ACCOUNT, NIC, VNET, KEY_VAULT):
                _ = console.procedure_store.get_procedure(rtype)
            assert len(proc_list_calls) == 1
            console.save_procedure_markdown({
                "slug": sa_detail["slug"],
                "markdown": edited_md,
                "summary": "스코프 내 즉시 무효화 검증",
            })
            updated_spec = console.procedure_store.get_procedure(STORAGE_ACCOUNT)
            assert updated_spec["apiPolicy"]["preferredApiVersion"] == "2026-01-01"


def test_flight_recorder_records_failed_patch_and_prevents_repeating_broken_fix(
    tmp_path: Any,
) -> None:
    foundry_cfg = FoundryAgentConfig(
        project_endpoint="https://example-foundry.services.ai.azure.com/api/projects/demo",
        model_deployment="gpt-4.1",
    )

    class TwoAttemptEvolverReasoner:
        def __init__(self) -> None:
            self.payloads: list[JsonObject] = []

        def ensure_agent(self) -> str:
            return "armbackup-restore-agent"

        def invoke_json(
            self,
            task: str,
            payload: JsonObject,
            *,
            previous_response_id: str = "",
        ) -> tuple[JsonObject, str]:
            self.payloads.append(payload)
            if len(self.payloads) == 1:
                # Attempt 1: AI guesses wrong field -> will fail retry!
                return {
                    "action": "drop_field",
                    "fieldPath": "properties.harmlessField",
                    "reason": "1차 추정: harmlessField 제외 시도",
                }, "r_try_1"
            # Attempt 2: Verify Flight Recorder injected failedPatchesDoNotRepeat from Attempt 1!
            hist = payload["flightRecorderTelemetry"]["historicalIncident"]
            assert len(hist["failedPatchesDoNotRepeat"]) >= 1
            assert "properties.harmlessField" in hist["failedPatchesDoNotRepeat"][0]["patch"]["addStripPaths"]
            return {
                "action": "drop_field",
                "fieldPath": "properties.broken2027Field",
                "reason": "Flight Recorder 실패 이력을 참고하여 실제 오류 원인 broken2027Field를 제외합니다.",
            }, "r_try_2"

    evolver = TwoAttemptEvolverReasoner()
    console = make_console(tmp_path, foundry=foundry_cfg, reasoner=evolver)
    kv_id = f"{SCOPE}/providers/Microsoft.KeyVault/vaults/kv-fb-01"
    console.arm.resources[kv_id.lower()] = {
        "id": kv_id,
        "name": "kv-fb-01",
        "type": "Microsoft.KeyVault/vaults",
        "location": "koreacentral",
        "properties": {
            "provisioningState": "Succeeded",
            "tenantId": SID,
            "sku": {"family": "A", "name": "standard"},
            "harmlessField": "keep-me",
            "broken2027Field": "reject-me",
        },
    }
    console.save_policy({"id": "p-kv"}, {"policy": {"scopeIds": [f"/subscriptions/{SID}"], "types": [KEY_VAULT], "tags": []}})
    cap = console.backup({"id": "c-kv"}, {})
    plan = console.bundle_review({
        "runId": cap["runId"],
        "resourceIds": [kv_id],
        "mode": "clone",
        "clonePrefix": "copy",
        "includeRelated": True,
        "acknowledgeExternal": True,
    })
    # Zero LLM calls during review!
    assert len(evolver.payloads) == 0

    orig_req = console.arm.request

    def strict_kv_arm(method: str, path: str, api: str | None = None, body: JsonObject | None = None) -> JsonObject:
        if method == "PUT" and "copy-kv-fb-01" in path.lower() and isinstance(body, dict):
            if "broken2027Field" in body.get("properties", {}):
                raise ArmHttpError(400, "FutureVaultPropertyRejected", error_message="broken2027Field is no longer supported")
        return orig_req(method, path, api, body)

    console.arm.request = strict_kv_arm  # type: ignore[method-assign]
    outcome = console.bundle_restore(
        {"id": "33333333-4444-5555-6666-777777777777", "writeAttempted": False},
        {"planId": plan["id"], "approvalSha256": plan["approvalSha256"], "confirmGroup": GROUP},
    )
    assert outcome["status"] == "Succeeded"
    assert len(evolver.payloads) == 2
    # Only the VERIFIED second patch (broken2027Field) was promoted to the Key Vault Runbook — NOT harmlessField!
    kv_proc = console.procedure_detail(KEY_VAULT)
    assert kv_proc["revision"] == 2
    assert "properties.broken2027Field" in kv_proc["spec"]["projection"]["stripPaths"]
    assert "properties.harmlessField" not in kv_proc["spec"]["projection"]["stripPaths"]


class ScenarioArchive(MemoryArchive):
    """BrowseArchive test double; no local filesystem persistence is exercised."""

    def names(self, prefix: str, *, limit: int = 1000) -> list[str]:
        return sorted(name for name in self.data if name.startswith(prefix))[:limit]

    def get_range(self, name: str, offset: int, length: int) -> bytes:
        return self.get(name)[offset:offset + length]

    def read_pointer(self, name: str) -> tuple[bytes, str] | None:
        if name not in self.data:
            return None
        content = self.data[name]
        return content, hashlib.sha256(content).hexdigest()

    def replace_mutable(self, name: str, content: bytes, etag: str | None) -> bool:
        previous = self.read_pointer(name)
        if etag != "*" and (previous[1] if previous else None) != etag:
            return False
        self.data[name] = content
        return True

    replace_pointer = replace_mutable

    def list_entries(self, prefix: str, *, limit: int = 10000) -> list[JsonObject]:
        return [{"name": name, "size": len(self.data[name]), "etag": self.read_pointer(name)[1]}
                for name in self.names(prefix, limit=limit)]


def scenario_console(tmp_path: Any, **kwargs: Any) -> LiveConsole:
    return make_console(tmp_path, archive=ScenarioArchive(), **kwargs)


def _scenario_storage_backup(console: LiveConsole) -> tuple[str, str]:
    rid = f"{SCOPE}/providers/Microsoft.Storage/storageAccounts/stscenario01"
    console.arm.resources[rid.lower()] = {
        "id": rid, "name": "stscenario01", "type": STORAGE_ACCOUNT,
        "location": "koreacentral", "kind": "StorageV2", "sku": {"name": "Standard_LRS"},
        "properties": {"provisioningState": "Succeeded", "minimumTlsVersion": "TLS1_2",
                       "publicNetworkAccess": "Enabled"},
    }
    console.save_policy(
        {"id": "scenario-policy"},
        {"policy": {"scopeIds": [f"/subscriptions/{SID}"], "types": [STORAGE_ACCOUNT], "tags": []}},
    )
    return console.backup({"id": "scenario-capture"}, {})["runId"], rid


def test_predefined_clone_scenario_changes_actual_body_and_persists_followup(tmp_path: Any) -> None:
    console = scenario_console(tmp_path)
    run_id, rid = _scenario_storage_backup(console)
    analyzed = console.bundle_analyze({"runId": run_id, "resourceIds": [rid], "intent": "clone"})
    choices = analyzed["cloneScenarioCatalogs"][0]["scenarios"]
    assert {s["id"] for s in choices} >= {"current-options", "storage-config", "storage-private"}
    plan = console.bundle_review({
        "runId": run_id, "resourceIds": [rid], "mode": "clone", "clonePrefix": "copy",
        "acknowledgeExternal": True, "cloneScenario": {"id": "storage-private"},
    })
    stored = console.archive.get(f"console/bundle-plans/{plan['id']}.json")
    stored_plan = json.loads(stored)
    assert stored_plan["actions"][0]["body"]["properties"]["publicNetworkAccess"] == "Disabled"
    assert plan["cloneScenario"]["id"] == "storage-private"
    assert plan["agentPlan"]["llmInvoked"] is False
    assert any("Private Endpoint" in t["portalGuide"] for t in plan["portalTodos"])
    outcome = console.bundle_restore(
        {"id": "22222222-3333-4444-5555-666666666660", "writeAttempted": False},
        {"planId": plan["id"], "approvalSha256": plan["approvalSha256"]},
    )
    assert outcome["status"] == "Succeeded"
    clone_id = plan["actions"][0]["resourceId"]
    assert console.arm.resources[clone_id.lower()]["properties"]["publicNetworkAccess"] == "Disabled"
    assert console.arm.resources[rid.lower()]["properties"]["publicNetworkAccess"] == "Enabled"
    assert outcome["portalTodos"] == plan["portalTodos"]
    detail = console.procedure_detail(STORAGE_ACCOUNT)
    revised = detail["markdown"].replace('"id": "storage-private"', '"id": "operator-isolated"')
    assert revised != detail["markdown"]
    console.save_procedure_markdown({"slug": detail["slug"], "markdown": revised, "summary": "운영 시나리오 추가"})
    revised_plan = console.bundle_review({
        "runId": run_id, "resourceIds": [rid], "mode": "clone", "clonePrefix": "next",
        "acknowledgeExternal": True, "cloneScenario": {"id": "operator-isolated"},
    })
    assert revised_plan["cloneScenario"]["id"] == "operator-isolated"
    assert "operator-isolated" in {
        s["id"] for s in console.bundle_analyze(
            {"runId": run_id, "resourceIds": [rid], "intent": "clone"}
        )["cloneScenarioCatalogs"][0]["scenarios"]
    }


def test_spoke_scenario_readdresses_subnets_without_writing_peerings(tmp_path: Any) -> None:
    console = scenario_console(tmp_path)
    rid = f"{SCOPE}/providers/Microsoft.Network/virtualNetworks/vnet-spoke"
    body: JsonObject = {
        "id": rid, "name": "vnet-spoke", "type": VNET, "location": "koreacentral",
        "properties": {
            "provisioningState": "Succeeded",
            "addressSpace": {"addressPrefixes": ["10.20.0.0/16"]},
            "subnets": [{"name": "app", "properties": {"addressPrefix": "10.20.1.0/24"}}],
            "virtualNetworkPeerings": [{"name": "hub", "properties": {"useRemoteGateways": True}}],
        },
    }
    console.arm.resources[rid.lower()] = copy.deepcopy(body)
    console.save_policy(
        {"id": "spoke-policy"}, {"policy": {"scopeIds": [f"/subscriptions/{SID}"], "types": [VNET], "tags": []}},
    )
    run_id = console.backup({"id": "spoke-backup"}, {})["runId"]
    analyzed = console.bundle_analyze({"runId": run_id, "resourceIds": [rid], "intent": "clone"})
    assert analyzed["cloneScenarioCatalogs"][0]["observedRole"] == "spoke-candidate"
    plan = console.bundle_review({
        "runId": run_id, "resourceIds": [rid], "mode": "clone", "clonePrefix": "copy",
        "acknowledgeExternal": True,
        "cloneScenario": {"id": "vnet-spoke", "inputs": {"addressPrefix": "10.80.0.0/16"}},
    })
    stored = json.loads(console.archive.get(f"console/bundle-plans/{plan['id']}.json"))
    props = stored["actions"][0]["body"]["properties"]
    assert props["addressSpace"]["addressPrefixes"] == ["10.80.0.0/16"]
    assert props["subnets"][0]["properties"]["addressPrefix"] == "10.80.1.0/24"
    assert "virtualNetworkPeerings" not in props
    assert plan["portalTodos"]
    assert not any(method == "PUT" for method, *_ in console.arm.calls)
    with pytest.raises(BackupError, match="CIDR"):
        console.bundle_review({
            "runId": run_id, "resourceIds": [rid], "mode": "clone", "clonePrefix": "copy",
            "acknowledgeExternal": True,
            "cloneScenario": {"id": "vnet-spoke", "inputs": {"addressPrefix": "10.80.1.0/16"}},
        })


def test_custom_clone_prompt_builds_executable_validated_overrides(tmp_path: Any) -> None:
    class ScenarioReasoner:
        def __init__(self) -> None:
            self.calls: list[JsonObject] = []

        def invoke_json(self, task: str, payload: JsonObject, *, previous_response_id: str = "") -> tuple[JsonObject, str]:
            self.calls.append(payload)
            assert task == "plan_custom_clone_scenario"
            rid = payload["resources"][0]["resourceId"]
            override_id = f"{SCOPE}/providers/Microsoft.Storage/storageAccounts/unknown" if len(self.calls) == 1 else rid
            return {
                "summary": "공개 접근을 차단한 별도 계정을 만들어 개발용으로 준비합니다.",
                "includeRelated": False,
                "overrides": [
                    {"resourceId": override_id, "path": "properties.publicNetworkAccess", "value": "Disabled"},
                    {"resourceId": rid, "path": "tags", "value": {"owner_team": "qa", "deploy-stage": "dev"}},
                ],
                "portalTodos": ["개발용 Private Endpoint를 구성하세요."], "blockingReasons": [],
            }, f"scenario-{len(self.calls)}"

    reasoner = ScenarioReasoner()
    foundry = FoundryAgentConfig(
        project_endpoint="https://unit-foundry.services.ai.azure.com/api/projects/configvault",
        model_deployment="gpt-4.1",
    )
    console = scenario_console(tmp_path, foundry=foundry, reasoner=reasoner)
    run_id, rid = _scenario_storage_backup(console)
    prompt = "개발용으로 복제하고 공개 접근을 차단해줘. Private Endpoint는 완료 후 직접 만들게."
    plan = console.bundle_review({
        "runId": run_id, "resourceIds": [rid], "mode": "clone", "clonePrefix": "copy",
        "acknowledgeExternal": True, "cloneScenario": {"id": "custom", "prompt": prompt},
    })
    assert len(reasoner.calls) == 2
    assert reasoner.calls[0]["userPrompt"] == prompt
    assert reasoner.calls[1]["previousTurnValidationErrors"]
    assert plan["agentPlan"]["llmInvoked"] is True
    assert plan["cloneScenario"]["loopTurns"] == 2
    stored = json.loads(console.archive.get(f"console/bundle-plans/{plan['id']}.json"))
    assert stored["actions"][0]["body"]["properties"]["publicNetworkAccess"] == "Disabled"
    assert stored["actions"][0]["body"]["tags"]["owner_team"] == "qa"
    assert stored["actions"][0]["body"]["tags"]["deploy-stage"] == "dev"
    assert stored["cloneScenario"]["prompt"] == prompt


def test_clone_scenarios_fail_closed_without_agent_or_with_invalid_scope(tmp_path: Any) -> None:
    console = scenario_console(tmp_path)
    run_id, rid = _scenario_storage_backup(console)
    payload = {"runId": run_id, "resourceIds": [rid], "mode": "clone", "clonePrefix": "copy",
               "acknowledgeExternal": True}
    for request, message in (
        ({"id": "custom", "prompt": "공개 접근을 차단하여 개발용 계정을 복제해줘."}, "Foundry"),
        ({"id": "unknown"}, "적용할 수 없는"),
        ({"id": "storage-private", "prompt": "not allowed"}, "프롬프트"),
        ({"id": []}, "문자열"),
    ):
        with pytest.raises(BackupError, match=message):
            console.bundle_review({**payload, "cloneScenario": request})
    with pytest.raises(BackupError, match="clone 모드"):
        console.bundle_review({**payload, "mode": "update", "cloneScenario": {"id": "storage-private"}})
    with pytest.raises(BackupError, match="Foundry"):
        console.bundle_analyze({
            "runId": run_id, "resourceIds": [rid], "intent": "clone",
            "cloneScenario": {"id": "custom", "prompt": "공개 접근을 차단하여 개발용 계정을 복제해줘."},
        })
    assert not any(method == "PUT" for method, *_ in console.arm.calls)


def test_scenario_schema_rejects_unsafe_operations_and_handles_ipv6() -> None:
    for effects in (
        {"command": "shell"}, {"includeRelated": "yes"}, {"backendPoolMode": []},
        {"overrides": [{"path": "id", "value": "x"}]},
    ):
        with pytest.raises(BackupError):
            validate_clone_scenarios([{"id": "bad-scenario", "title": "bad", "effects": effects}])
    body = {"properties": {"addressSpace": {"addressPrefixes": ["2001:db8:1::/48"]},
                           "subnets": [{"name": "app", "properties": {"addressPrefix": "2001:db8:1:2::/64"}}]}}
    changes = readdress_vnet(body, "2001:db8:8::/48")
    assert changes[1]["value"] == "2001:db8:8:2::/64"


def test_clone_scenario_cache_and_blueprint_isolation_ignores_transient_response_ids() -> None:
    action: JsonObject = {
        "resourceType": STORAGE_ACCOUNT, "sourceResourceId": "source", "resourceId": "target",
        "snapshotSha256": "same", "body": {"properties": {"publicNetworkAccess": "Disabled"}},
        "cloneScenario": {"id": "custom", "prompt": "private development", "inputs": {}, "responseId": "first"},
    }

    def signature(value: JsonObject) -> str:
        return compute_plan_signature(harness_version="test", mode="clone", actions=[value])

    second = copy.deepcopy(action)
    second["cloneScenario"]["responseId"] = "second"
    assert signature(second) == signature(action)
    second["cloneScenario"]["prompt"] = "public production"
    assert signature(second) != signature(action)
    second = copy.deepcopy(action)
    second["body"]["properties"]["publicNetworkAccess"] = "Enabled"
    assert signature(second) != signature(action)
    kwargs = {"mode": "clone", "resource_types": [STORAGE_ACCOUNT]}
    assert compute_blueprint_key(**kwargs, scenario_key=scenario_fingerprint(action["cloneScenario"])) != compute_blueprint_key(**kwargs)
    catalog = clone_scenario_catalog({"resourceType": VNET, "revision": 1}, {"properties": {}})
    assert catalog["observedRole"] == "unknown"


def test_custom_clone_scenario_blocks_required_unsupported_work(tmp_path: Any) -> None:
    reasoner = Mock()
    reasoner.invoke_json.return_value = ({
        "summary": "Hub의 원본 연결 변경은 지원 범위 밖입니다.", "includeRelated": False,
        "blockingReasons": ["원본 Hub에 새 피어링 생성이 필수입니다."],
    }, "blocked")
    console = scenario_console(tmp_path, reasoner=reasoner, foundry=FoundryAgentConfig(
        project_endpoint="https://unit-foundry.services.ai.azure.com/api/projects/configvault",
        model_deployment="gpt-4.1",
    ))
    run_id, rid = _scenario_storage_backup(console)
    with pytest.raises(BackupError, match="필수"):
        console.bundle_review({
            "runId": run_id, "resourceIds": [rid], "mode": "clone", "clonePrefix": "copy",
            "acknowledgeExternal": True,
            "cloneScenario": {"id": "custom", "prompt": "Hub의 연결까지 자동으로 변경해줘."},
        })
    assert not console.archive.names("console/bundle-plans/")
    assert not any(method == "PUT" for method, *_ in console.arm.calls)
