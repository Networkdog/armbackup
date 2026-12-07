from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any
from unittest.mock import Mock

import pytest
from conftest import SID, MemoryEvents

from armbackup.backup import Backup
from armbackup.console import ConsoleConfig, LiveConsole
from armbackup.contracts import ArmHttpError, JsonObject
from armbackup.discovery import Resource
from armbackup.foundry_agent import FoundryAgentConfig
from armbackup.local_archive import LocalArchive
from armbackup.monitoring import LogsReader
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
    archive = LocalArchive(tmp_path / "archive")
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

    # Plan 1: Foundry Agent creates initial plan (API 2023-05-01, futureReadOnlyPreviewFlag still in body)
    plan1 = console.bundle_review({
        "runId": run_id,
        "resourceIds": [sa["id"]],
        "mode": "update",
        "includeRelated": True,
        "acknowledgeExternal": True,
    })
    assert plan1["agentPlan"]["engineMode"] == "foundry-agent"
    assert plan1["agentPlan"]["responseId"] == "resp_plan_001"
    assert plan1["actions"][0]["apiVersion"] == "2023-05-01"

    # Simulate Azure update: PUT rejects 2023-05-01 AND rejects futureReadOnlyPreviewFlag!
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
    # Verify multi-turn previous_response_id continuity!
    diag_calls = [call for call in reasoner.calls if call[0] == "diagnose_step_failure_and_revise_plan"]
    assert len(diag_calls) == 2
    assert diag_calls[0][2] == "resp_plan_001"
    assert diag_calls[1][2] == "resp_rev_002"
    # Verify live plan revisions & saved self-evolving memories in Blob/Archive!
    agent_out = res1["agent"]
    assert agent_out["planVersion"] == 3
    assert [rev["kind"] for rev in agent_out["revisions"]] == ["api-version-upgrade", "drop-readonly-field"]
    assert len(agent_out["newMemories"]) >= 2
    assert console.archive.names("console/agent-memory")

    # Verify agent_status() reflects the evolved rules!
    status = console.agent_status()
    assert status["foundryConfigured"] is True
    assert status["learnedApiVersions"][STORAGE_ACCOUNT] == "2025-01-01"
    assert status["learnedFieldRuleCount"] >= 1

    # NEXT OPERATION (Self-Evolution Verification!):
    # Drift again and run bundle_review() — the agent recalls its own memory BEFORE execution,
    # automatically upgrading apiVersion to 2025-01-01 and omitting futureReadOnlyPreviewFlag proactively!
    console.arm.resources[sa["id"].lower()]["properties"]["minimumTlsVersion"] = "TLS1_1"
    plan2 = console.bundle_review({
        "runId": run_id,
        "resourceIds": [sa["id"]],
        "mode": "update",
        "includeRelated": True,
        "acknowledgeExternal": True,
    })
    assert plan2["actions"][0]["apiVersion"] == "2025-01-01"
    assert any(adj["path"] == "apiVersion" for adj in plan2["actions"][0]["adjustments"])
    assert any("futureReadOnlyPreviewFlag" in adj["path"] for adj in plan2["actions"][0]["adjustments"])
    assert len(plan2["agentPlan"]["recalledMemories"]) >= 2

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




