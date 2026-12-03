import copy

import pytest

from armbackup.contracts import BackupError
from armbackup.resource_profiles import AGW, LB, LB_POOL, PIP, WAF
from armbackup.support import (
    CATALOG,
    OFFICIAL_TYPES,
    restore_omissions,
    restore_profile_reason,
    verify_backup_source,
    verify_official_capture,
    verify_official_configuration,
)


def gateway():
    return {"type": AGW, "properties": {"sku": {"name": "WAF_v2", "tier": "WAF_v2"},
            "httpListeners": [{"name": "http", "properties": {"protocol": "Http"}}],
            "backendHttpSettingsCollection": [{"name": "http", "properties": {"protocol": "Http", "port": 80}}]}}


def balancer():
    return {"type": LB, "sku": {"name": "Standard"}, "properties": {
        "frontendIPConfigurations": [{"name": "public", "properties": {
            "publicIPAddress": {"id": "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg/providers/Microsoft.Network/publicIPAddresses/ip"},
        }}],
        "loadBalancingRules": [{"name": "http", "properties": {"protocol": "Tcp", "frontendPort": 8080, "backendPort": 80}}],
    }}


def test_official_roots_are_fixed_prioritized_and_do_not_include_dependency_types():
    catalog_types = [entry["type"] for entry in CATALOG["resources"]]
    assert catalog_types[:2] == [AGW, LB]
    assert len(catalog_types) >= 15
    assert OFFICIAL_TYPES == set(catalog_types)
    assert not {WAF, PIP, LB_POOL} & OFFICIAL_TYPES
    verify_official_configuration(gateway())
    verify_official_configuration(balancer())


@pytest.mark.parametrize("case", ["sku", "listener-tls", "backend-tls", "certificate", "identity", "http3", "private-frontend"])
def test_gateway_variants_support_partial_or_full_restore_and_report_omissions(case):
    raw = gateway()
    if case == "sku":
        raw["properties"]["sku"]["name"] = "Standard_v2"
    if case == "listener-tls":
        raw["properties"]["httpListeners"][0]["properties"]["protocol"] = "Https"
    if case == "backend-tls":
        raw["properties"]["backendHttpSettingsCollection"][0]["properties"]["protocol"] = "Https"
    if case == "certificate":
        raw["properties"]["sslCertificates"] = [{"name": "tls"}]
    if case == "identity":
        raw["identity"] = {"type": "SystemAssigned"}
    if case == "http3":
        raw["properties"]["httpListeners"][0]["properties"]["enableHttp3"] = True
    if case == "private-frontend":
        raw["properties"]["frontendIPConfigurations"] = [{"name": "private", "properties": {"privateIPAddress": "10.0.0.4"}}]
    verify_official_configuration(raw)
    assert restore_profile_reason(raw) == ""
    omitted = restore_omissions(raw)
    if case in {"certificate", "http3"}:
        assert omitted
    else:
        assert omitted == []


@pytest.mark.parametrize("case", ["sku", "nat", "outbound", "udp", "private-frontend", "unknown-field"])
def test_balancer_variants_support_partial_or_full_restore_and_report_omissions(case):
    raw = balancer()
    if case == "sku":
        raw["sku"]["name"] = "Gateway"
    if case == "nat":
        raw["properties"]["inboundNatRules"] = [{"name": "ssh"}]
    if case == "outbound":
        raw["properties"]["outboundRules"] = [{"name": "egress", "properties": {
            "protocol": "All", "backendAddressPool": {"id": "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg/providers/Microsoft.Network/loadBalancers/lb/backendAddressPools/p"},
            "frontendIPConfigurations": [{"id": "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg/providers/Microsoft.Network/loadBalancers/lb/frontendIPConfigurations/f"}],
        }}]
    if case == "udp":
        raw["properties"]["loadBalancingRules"][0]["properties"]["protocol"] = "Udp"
    if case == "private-frontend":
        raw["properties"]["frontendIPConfigurations"][0]["properties"] = {"privateIPAddress": "10.0.0.4"}
    if case == "unknown-field":
        raw["properties"]["allocationPolicy"] = "unreviewed"
    verify_official_configuration(raw)
    assert restore_profile_reason(raw) == ""
    omitted = restore_omissions(raw)
    if case == "unknown-field":
        assert any("allocationPolicy" in item["path"] for item in omitted)
    else:
        assert omitted == []


def test_backup_accepts_malformed_restore_shapes_only_as_backup_while_blocking_corrupt_restore():
    malformed = balancer()
    malformed["properties"]["loadBalancingRules"][0]["properties"]["frontendPort"] = "not-an-int"
    verify_backup_source(malformed)
    assert "expected integer" in restore_profile_reason(malformed)
    assert restore_profile_reason(gateway()) == "" and restore_profile_reason(balancer()) == ""
    assert restore_profile_reason({"type": PIP}) == ""
    building = balancer()
    building["properties"]["provisioningState"] = "Updating"
    with pytest.raises(BackupError, match="stable"):
        verify_backup_source(building)
    with pytest.raises(BackupError):
        verify_backup_source({"type": PIP})


def test_capture_validation_rejects_a_changed_or_missing_public_ip_reference():
    raw = balancer()
    envelope = {"resourceType": LB, "resourceId": "/source", "captureApiVersion": "2024-05-01", "raw": raw}
    with pytest.raises(BackupError, match="required related"):
        verify_official_capture(envelope, {"/source"})
    identifier = raw["properties"]["frontendIPConfigurations"][0]["properties"]["publicIPAddress"]["id"]
    verify_official_capture(envelope, {"/source", identifier.lower()})
    changed = copy.deepcopy(envelope)
    changed["raw"]["properties"]["frontendIPConfigurations"][0]["properties"]["publicIPAddress"]["id"] = identifier + "-new"
    with pytest.raises(BackupError, match="required related"):
        verify_official_capture(changed, {"/source", identifier.lower()})


def test_capture_validation_requires_independent_backend_pool_snapshots():
    raw = balancer()
    raw["properties"]["backendAddressPools"] = [{"name": "http", "properties": {}}]
    identifier = raw["properties"]["frontendIPConfigurations"][0]["properties"]["publicIPAddress"]["id"]
    envelope = {"resourceType": LB, "resourceId": "/source", "captureApiVersion": "2024-05-01", "raw": raw}
    with pytest.raises(BackupError, match="independent"):
        verify_official_capture(envelope, {"/source", identifier.lower()})


def test_official_capture_requires_the_certified_api_version():
    with pytest.raises(BackupError, match="API version"):
        verify_official_capture({"resourceType": AGW, "captureApiVersion": "2025-01-01", "raw": gateway()}, set())


@pytest.mark.parametrize("kind", [AGW, LB])
def test_official_backup_rejects_in_progress_roots(kind):
    raw = gateway() if kind == AGW else balancer()
    raw["properties"]["provisioningState"] = "Updating"
    with pytest.raises(BackupError, match="stable"):
        verify_official_configuration(raw)


@pytest.mark.parametrize("terminal_state", ["Failed", "Canceled", "Cancelled", "Deallocated", None])
def test_official_backup_captures_settled_failed_or_canceled_roots_and_dependencies(terminal_state):
    fwp = {
        "type": "microsoft.network/firewallpolicies",
        "properties": {"sku": {"tier": "Premium"}, "threatIntelMode": "Alert"},
    }
    if terminal_state is not None:
        fwp["properties"]["provisioningState"] = terminal_state
    verify_backup_source(fwp)
    verify_official_capture(
        {
            "resourceType": "microsoft.network/firewallpolicies",
            "resourceId": "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg/providers/Microsoft.Network/firewallPolicies/fwp-1",
            "captureApiVersion": "2024-07-01",
            "raw": fwp,
        },
        {"/subscriptions/11111111-1111-1111-1111-111111111111/resourcegroups/rg/providers/microsoft.network/firewallpolicies/fwp-1"},
    )
    vm_ext = {
        "type": "microsoft.compute/virtualmachines/extensions",
        "properties": {"publisher": "Microsoft.EnterpriseCloud.Monitoring", "type": "OmsAgentForLinux"},
    }
    if terminal_state is not None:
        vm_ext["properties"]["provisioningState"] = terminal_state
    verify_official_capture(
        {
            "resourceType": "microsoft.compute/virtualmachines/extensions",
            "resourceId": "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm-1/extensions/OmsAgentForLinux",
            "captureApiVersion": "2024-11-01",
            "raw": vm_ext,
        },
        set(),
    )


def test_all_official_and_contained_profiles_have_aligned_non_preview_ga_api_versions():
    from armbackup.resource_profiles import PROFILE_APIS

    for entry in CATALOG["resources"]:
        rtype = entry["type"]
        api = entry["apiVersion"]
        assert not api.endswith("-preview"), rtype
        assert PROFILE_APIS[rtype] == api, (rtype, PROFILE_APIS[rtype], api)
        for child_type in entry["containedTypes"]:
            child_api = PROFILE_APIS[child_type]
            assert not child_api.endswith("-preview"), child_type

