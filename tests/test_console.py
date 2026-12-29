import base64
import copy
import http.client
import json
import socket
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import ThreadingHTTPServer
from unittest.mock import Mock, patch

import pytest
import requests
from azure.core.exceptions import HttpResponseError
from conftest import SID, MemoryEvents, nsg

from armbackup import auth as auth_module
from armbackup.auth import PasswordAuthenticator, hash_password, load_auth
from armbackup.backup import Backup
from armbackup.collector import SnapshotScheduler, collect_once
from armbackup.comparison import VNET, compare, configuration, differences
from armbackup.console import ConsoleConfig, LiveConsole
from armbackup.contracts import ArmHttpError, BackupError, digest, encode_json
from armbackup.discovery import Resource
from armbackup.events import make_events
from armbackup.local_archive import LocalArchive
from armbackup.monitoring import LogsReader, activity_changes, kql_literal, resource_actor
from armbackup.pack_format import pack_blob_name, read_pack_header
from armbackup.restore import NSG, ROUTES, project_body
from armbackup.webui import ConsoleServer

GROUP = "rg-armbackup-unit"
SCOPE = f"/subscriptions/{SID}/resourceGroups/{GROUP}"
RID = SCOPE + "/providers/Microsoft.Network/networkSecurityGroups/nsg-unit"
RUN = "20261031T030000Z-aabbccddeeff"


class LabArm:
    def __init__(self):
        raw = nsg()
        raw.update({"id": RID, "name": "nsg-unit"})
        raw["tags"].update({"armbackupLab": "unit-lab", "armbackupWorkload": "true",
                            "customer": "alpha", "environment": "lab"})
        self.resources = {RID.lower(): raw}
        self.calls = []
        self.denied = set()
        self.group_tag = "unit-lab"

    def pages(self, path, api_version):
        if path == "/subscriptions":
            yield {"subscriptionId": SID, "state": "Enabled"}
        elif path in {SCOPE + "/resources", SCOPE + "/resources?$expand=createdTime"}:
            yield from [copy.deepcopy(value) for value in self.resources.values()]
        elif "Microsoft.Insights/eventtypes/" in path:
            return
        else:
            raise AssertionError(f"Unexpected page path {path}")

    def request(self, method, path, api_version=None, body=None):
        self.calls.append((method, path, api_version, copy.deepcopy(body)))
        if path == SCOPE and method == "GET":
            return {"id": SCOPE, "location": "koreacentral", "tags": {"armbackupLab": self.group_tag}}
        if method == "POST" and path.endswith("Microsoft.ResourceGraph/resources"):
            return {"data": [{"id": raw["id"], "type": raw["type"], "resourceGroup": GROUP}
                             for raw in self.resources.values()],
                    "totalRecords": len(self.resources), "resultTruncated": "false"}
        key = path.lower()
        if key in self.denied:
            raise ArmHttpError(403, "AuthorizationFailed")
        if method == "GET":
            if key not in self.resources:
                raise ArmHttpError(404, "ResourceNotFound")
            return copy.deepcopy(self.resources[key])
        if method == "PUT":
            self.resources[key] = {**copy.deepcopy(body), "id": path,
                                   "name": path.rsplit("/", 1)[1],
                                   "type": "Microsoft.Network/networkSecurityGroups"}
            self.resources[key]["properties"]["provisioningState"] = "Succeeded"
            return copy.deepcopy(self.resources[key])
        raise AssertionError(f"Unexpected {method} {path}")


@pytest.fixture
def console(tmp_path, config):
    capture = replace(config, resource_groups=(GROUP,), collections={},
                      api_versions={NSG: "2024-05-01", ROUTES: "2024-05-01", VNET: "2024-05-01"})
    settings = ConsoleConfig(capture, "MSP Test", "Lab", "unit-lab", SID, True, 2,
                             "local", tmp_path / "archive", "lab")
    arm, archive, events = LabArm(), LocalArchive(settings.local_archive), MemoryEvents()
    client = LiveConsole(settings, arm, archive, lambda _: events, Mock(spec=LogsReader))
    Backup(capture, arm, archive, events).run(
        RUN, inventory=[Resource(RID, NSG, SID, GROUP)], inventory_source="unit ARM inventory",
    )
    try:
        yield client
    finally:
        client.close()


def review(console, mode="update", **extra):
    payload = {"resourceId": RID, "runId": RUN, "mode": mode, "targetName": "nsg-unit-clone",
               "ticket": "CHG-UNIT-001", "reason": "Validate reviewed recovery in the isolated unit lab"}
    return console.prepare({**payload, **extra})


def drift(console):
    console.arm.resources[RID.lower()]["properties"]["securityRules"][0]["properties"]["destinationPortRange"] = "8443"


def execute(console, plan, **extra):
    return console.restore({"id": "test-operation", "writeAttempted": False}, {
        "planId": plan["id"], "approvalSha256": plan["approvalSha256"],
        "confirmTarget": plan["targetResourceId"].rsplit("/", 1)[1], **extra,
    })


def writes(console):
    return [call for call in console.arm.calls if call[0] == "PUT"]


def expand_subscription(console):
    console.config = replace(console.config, inventory_scope="subscription")
    other_scope = f"/subscriptions/{SID}/resourceGroups/rg-existing-service"
    other_id = other_scope + "/providers/Microsoft.Network/networkSecurityGroups/nsg-existing"
    raw = copy.deepcopy(console.arm.resources[RID.lower()])
    raw.update({"id": other_id, "name": "nsg-existing", "tags": {"customer": "existing"}})
    console.arm.resources[other_id.lower()] = raw
    old_pages, old_request = console.arm.pages, console.arm.request

    def pages(path, api):
        if path in {f"/subscriptions/{SID}/resources", f"/subscriptions/{SID}/resources?$expand=createdTime"}:
            yield from [copy.deepcopy(value) for value in console.arm.resources.values()]
        elif path == f"/subscriptions/{SID}/resourcegroups":
            yield {"id": SCOPE, "name": GROUP}
            yield {"id": other_scope, "name": "rg-existing-service"}
            yield {"id": f"/subscriptions/{SID}/resourceGroups/empty", "name": "empty"}
        else:
            yield from old_pages(path, api)

    def request(method, path, api=None, body=None):
        if method == "GET" and path == f"/subscriptions/{SID}":
            return {"subscriptionId": SID, "state": "Enabled"}
        if path.endswith("Microsoft.ResourceGraph/resources") and "ancestors=" in body.get("query", ""):
            return {"data": [{"id": f"/subscriptions/{SID}", "ancestors": [
                {"name": "team", "displayName": "Team"},
                {"name": "root", "displayName": "Root"},
            ]}], "totalRecords": 1}
        return old_request(method, path, api, body)

    console.arm.pages, console.arm.request = pages, request
    return other_id


def test_subscription_inventory_includes_untagged_resources_and_actual_management_hierarchy(console):
    other_id = expand_subscription(console)
    state = console.state()
    assert {raw["id"] for raw in state["resources"]} == {RID, other_id}
    assert state["current"][other_id.lower()]["status"] == "present"
    assert [scope["name"] for scope in state["scopes"][:3]] == ["Root", "Team", "Lab"]
    assert state["scopes"][2]["parentId"].endswith("/team")
    assert sum(scope["kind"] == "resourceGroup" for scope in state["scopes"]) == 3
    assert state["workspace"]["readScope"] == f"/subscriptions/{SID}"
    assert state["workspace"]["scope"] == f"/subscriptions/{SID}"
    assert state["resources"][1]["groupId"] == "/".join(state["resources"][1]["id"].split("/")[:5]).lower()
    assert not writes(console)


def test_historical_reviewed_snapshots_remain_restorable_outside_the_official_selector(console):
    other_id = expand_subscription(console)
    policy = console.validate_policy({"scopeIds": [f"/subscriptions/{SID}"], "types": ["microsoft.network/publicipaddresses"], "tags": []})
    with pytest.raises(BackupError, match="Only official"):
        console.save_policy({"id": "scope-policy"}, {"policy": policy})
    capture = replace(console.config.capture, resource_groups=(GROUP, "rg-existing-service"))
    result = Backup(capture, console.arm, console.archive, console.events_factory("history")).run(
        "20261103T070000Z-000000000001",
        inventory=[console.config.resource(identifier) for identifier in (RID, other_id)],
    )
    result["runId"] = "20261103T070000Z-000000000001"
    assert result["capturedCount"] == 2
    run = console.read_run(result["runId"])
    assert run["verified"]
    assert {item["resourceId"] for item in run["envelopes"]} == {RID, other_id}
    snapshot = next(item for item in console.state()["runs"][0]["snapshots"] if item["resourceId"] == other_id)
    assert snapshot["restoreSupported"]
    before = copy.deepcopy(console.arm.resources[other_id.lower()])
    console.arm.resources[other_id.lower()]["tags"]["changed"] = "true"
    plan = console.prepare({"resourceId": other_id, "runId": result["runId"], "mode": "update",
                            "ticket": "CHG-SUB-001", "reason": "Restore approved subscription test resource"})
    restored = execute(console, plan)
    assert restored["comparison"]["status"] == "same"
    assert console.arm.resources[other_id.lower()]["tags"] == before["tags"]
    assert console.read_run(restored["safetyRunId"])["verified"]
    assert len(writes(console)) == 1


def test_management_group_selection_is_projected_to_authorized_subscription_only(console):
    expand_subscription(console)
    policy = console.validate_policy({
        "scopeIds": ["/providers/Microsoft.Management/managementGroups/team"],
        "types": [NSG], "tags": [],
    })
    assert policy["scopeIds"] == [f"/subscriptions/{SID}"]
    with pytest.raises(BackupError, match="outside the configured subscription ancestry"):
        console.validate_policy({**policy, "scopeIds": ["/providers/Microsoft.Management/managementGroups/other"]})
    with pytest.raises(BackupError, match="outside the configured subscription"):
        console.validate_policy({**policy, "scopeIds": [
            RID.replace(SID, "22222222-2222-2222-2222-222222222222"),
        ]})


def test_expansion_preserves_saved_lab_policy_and_invalidates_narrow_cached_view(console):
    console.save_policy({"id": "old-policy"}, {"policy": {"scopeIds": ["resource-group"], "types": [NSG], "tags": []}})
    console.initial_state(fresh=True)
    other_id = expand_subscription(console)
    expanded = console.initial_state()
    assert expanded["statePending"]
    assert console.views.wait(expanded["viewRefresh"]["id"])["materializedView"]["cached"] is False
    policy = console.read_policy()
    assert policy["scopeIds"] == [SCOPE]
    assert not console.selected(console.arm.resources[other_id.lower()], policy)


def test_unavailable_management_group_ancestry_is_an_explicit_warning_not_a_fake_node(console):
    state = console.state()
    assert not any(scope["kind"] == "managementGroup" for scope in state["scopes"])
    assert any("Management Group:" in warning for warning in state["warnings"])


def test_initial_state_repairs_partial_pointer_and_rebuilds_but_preserves_original_backup(console):
    console.initial_state(fresh=True)
    view = console.state_view()
    original = console.archive.get(pack_blob_name(RUN))
    console.archive.root.joinpath(*view.pointer.split("/")).write_bytes(b'{"partial":')
    pending = console.initial_state()
    assert pending["statePending"] and pending["cacheRecovery"]["deletedArtifacts"] == 1
    rebuilt = console.views.wait(pending["viewRefresh"]["id"])
    assert rebuilt["materializedView"]["persisted"]
    assert console.archive.get(pack_blob_name(RUN)) == original


def test_storage_permission_failure_never_deletes_cached_artifacts(console):
    console.initial_state(fresh=True)
    console.archive.delete_view_artifact = Mock(wraps=console.archive.delete_view_artifact)
    console.archive.read_pointer = Mock(side_effect=BackupError("Storage HTTP 403"))
    with pytest.raises(BackupError, match="403"):
        console.initial_state()
    console.archive.delete_view_artifact.assert_not_called()


def test_subscription_activity_limits_do_not_hide_other_groups(console):
    expand_subscription(console)
    original = console.arm.pages

    def pages(path, api):
        if "Microsoft.Insights/eventtypes/" in path and "rg-existing-service" in path:
            raise BackupError("Activity Log exceeds the 2,000-event limit")
        yield from original(path, api)

    console.arm.pages = pages
    state = console.state()
    assert state["activityStatus"] == "Partial"
    assert any("Activity Log (rg-existing-service)" in warning for warning in state["warnings"])


def test_state_uses_real_source_labels_and_verified_snapshots(console):
    state = console.state()
    assert state["mode"] == "live-lab"
    assert state["workspace"]["archiveMode"] == "local"
    assert state["workspace"]["archiveLabel"] == "로컬 검증 디스크"
    assert len(state["resources"]) == 1
    assert state["runs"][0]["snapshots"][0]["comparison"]["status"] == "same"
    assert state["runs"][0]["snapshots"][0]["restoreSupported"]
    assert "fingerprint" not in state["current"][RID.lower()]
    assert state["latestView"]["snapshots"][0]["sourceRunId"] == RUN


def test_state_exposes_failed_resource_attempt_even_without_a_snapshot(console):
    console.arm.denied.add(RID.lower())
    failed_run = "20261101T070000Z-111111111111"
    Backup(console.config.capture, console.arm, console.archive, console.events_factory("failure")).run(
        failed_run, inventory=[console.config.resource(RID)],
    )
    state = console.state()
    latest = next(run for run in state["runs"] if run["id"] == failed_run)
    assert latest["status"] == "Incomplete" and latest["snapshots"] == []
    assert latest["resourceAttempts"] == [{"resourceId": RID, "status": "Failed"}]


@pytest.fixture
def hosted_url(console, monkeypatch):
    monkeypatch.setattr(auth_module, "ENTRA_ENABLED", True)
    with pytest.raises(BackupError, match="Hosted console requires"):
        ConsoleServer(("127.0.0.1", 0), console, hosted_host="unit.azurewebsites.net",
                      operator_id=SID, tenant_id=SID)
    console.config = replace(console.config, archive_mode="blob")
    server = ConsoleServer(("127.0.0.1", 0), console, hosted_host="unit.azurewebsites.net",
                           operator_id=SID, tenant_id=SID)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    headers = {"Host": "unit.azurewebsites.net"}
    principal = {"auth_typ": "aad", "claims": [{"typ": "oid", "val": SID}, {"typ": "tid", "val": SID}]}
    headers["X-MS-CLIENT-PRINCIPAL"] = base64.b64encode(encode_json(principal)).decode()
    try:
        yield url, server, headers
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_hosted_console_requires_tenant_operator_exact_origin_and_blob(hosted_url):
    url, _, headers = hosted_url
    assert requests.get(url + "/", headers={"Host": headers["Host"]}, timeout=5).status_code == 403
    assert requests.get(url + "/api/session", headers=headers, timeout=5).status_code == 200
    assert requests.get(url + "/api/session", headers={**headers, "Origin": "https://evil.example"}, timeout=5).status_code == 403
    principal = {"auth_typ": "aad", "claims": [{"typ": "oid", "val": "unauthorized"}, {"typ": "tid", "val": SID}]}
    headers = {**headers, "X-MS-CLIENT-PRINCIPAL": base64.b64encode(encode_json(principal)).decode()}
    assert requests.get(url + "/api/session", headers=headers, timeout=5).status_code == 403


def test_hosted_console_listens_with_a_backlog_that_absorbs_a_page_load_burst(hosted_url, monkeypatch):
    url, server, headers = hosted_url
    assert server.request_queue_size >= 64
    activated = []
    monkeypatch.setattr(ThreadingHTTPServer, "server_activate",
                        lambda self: activated.append(self.request_queue_size))
    ConsoleServer(("127.0.0.1", 0), server.console, hosted_host="unit.azurewebsites.net",
                  operator_id=SID, tenant_id=SID).server_close()
    assert activated == [server.request_queue_size]
    with ThreadPoolExecutor(max_workers=48) as pool:
        statuses = list(pool.map(
            lambda _: requests.get(url + "/api/session", headers=headers, timeout=10).status_code, range(96)))
    assert statuses == [200] * 96


@pytest.mark.parametrize("path", ["/", "/index.html"])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_hosted_external_document_navigation_accepts_the_approved_operator(hosted_url, path, method):
    url, _, headers = hosted_url
    headers = {**headers, "Sec-Fetch-Site": "cross-site",
               "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
    response = requests.request(method, url + path, headers=headers, timeout=5)
    assert response.status_code == 200
    assert response.headers["Content-Type"] == "text/html; charset=utf-8"
    if method == "GET":
        assert 'src="/live-bootstrap.mjs"' in response.text
    else:
        assert not response.content


@pytest.mark.parametrize("path,method,extra", [
    ("/api/session", "GET", {}),
    ("/api/state", "GET", {}),
    ("/api/state/refresh", "POST", {}),
    ("/live-app.mjs", "GET", {}),
    ("/", "POST", {}),
    ("/", "GET", {"Sec-Fetch-Mode": "cors"}),
    ("/", "GET", {"Sec-Fetch-Dest": "iframe"}),
    ("/", "GET", {"Origin": "https://evil.example"}),
    ("/", "GET", {"Host": "evil.example"}),
    ("/", "GET", {"X-MS-CLIENT-PRINCIPAL": ""}),
])
def test_hosted_external_navigation_does_not_bypass_other_request_guards(hosted_url, path, method, extra):
    url, server, headers = hosted_url
    headers = {**headers, "X-Console-Token": server.session_token,
               "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
               "Sec-Fetch-Dest": "document", **extra}
    assert requests.request(method, url + path, headers=headers, json={}, timeout=5).status_code == 403


PASSWORD = "correct horse battery staple"


@pytest.fixture
def password_url(console):
    console.config = replace(console.config, archive_mode="blob")
    auth = PasswordAuthenticator("ops.admin", hash_password(PASSWORD), max_failures=3)
    server = ConsoleServer(("127.0.0.1", 0), console, hosted_host="unit.azurewebsites.net", password_auth=auth)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", server, {"Host": "unit.azurewebsites.net"}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def sign_in(url, headers, password=PASSWORD, username="ops.admin"):
    return requests.post(url + "/api/login", json={"username": username, "password": password},
                         headers=headers, timeout=10)


def test_password_mode_serves_only_the_login_page_before_sign_in(password_url):
    url, _, headers = password_url
    page = requests.get(url + "/login", headers=headers, timeout=5)
    assert page.status_code == 200 and 'src="/login.mjs"' in page.text
    assert requests.get(url + "/login.mjs", headers=headers, timeout=5).status_code == 200
    assert requests.get(url + "/styles.css", headers=headers, timeout=5).status_code == 200
    redirect = requests.get(url + "/", headers=headers, allow_redirects=False, timeout=5)
    assert (redirect.status_code, redirect.headers["Location"]) == (302, "/login")
    for path in ("/api/session", "/api/state", "/live-app.mjs", "/app.mjs"):
        denied = requests.get(url + path, headers=headers, timeout=5)
        assert denied.status_code == 401 and denied.json()["loginUrl"] == "/login", path
    assert requests.post(url + "/api/restore", json={}, headers=headers, timeout=5).status_code == 401
    assert requests.get(url + "/health", headers=headers, timeout=5).status_code == 200


def test_password_sign_in_issues_a_hardened_session_cookie(password_url):
    url, server, headers = password_url
    response = sign_in(url, headers)
    assert response.status_code == 200
    cookie = response.headers["Set-Cookie"]
    assert cookie.startswith("__Host-armbackup-session=")
    assert all(flag in cookie for flag in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/"))
    assert "Domain" not in cookie
    token = cookie.split(";", 1)[0]
    signed = {**headers, "Cookie": token}
    session = requests.get(url + "/api/session", headers=signed, timeout=5).json()
    assert session["auth"] == {"mode": "password", "user": "ops.admin"}
    home = requests.get(url + "/", headers=signed, timeout=5)
    assert home.status_code == 200 and 'id="logout"' in home.text and "ops.admin" in home.text
    assert requests.get(url + "/login", headers=signed, allow_redirects=False, timeout=5).status_code == 302
    post = {**signed, "X-Console-Token": server.session_token}
    assert requests.post(url + "/api/logout", json={}, headers=signed, timeout=5).status_code == 403
    assert requests.post(url + "/api/logout", json={}, headers=post, timeout=5).status_code == 200
    assert requests.get(url + "/api/session", headers=signed, timeout=5).status_code == 401


def test_password_sign_in_rejects_bad_credentials_without_revealing_which_is_wrong(password_url):
    url, _, headers = password_url
    wrong_user, wrong_password = sign_in(url, headers, username="someone"), sign_in(url, headers, password="x" * 20)
    assert wrong_user.status_code == wrong_password.status_code == 401
    assert wrong_user.json() == wrong_password.json()
    assert "Set-Cookie" not in wrong_user.headers
    for body in ({"username": "ops.admin"}, {"username": 1, "password": 2}, {"username": "a", "password": "b", "x": 1}):
        assert requests.post(url + "/api/login", json=body, headers=headers, timeout=5).status_code in {400, 401}


def test_password_sign_in_throttles_repeated_failures_and_blocks_foreign_origins(password_url):
    url, _, headers = password_url
    forwarded = {**headers, "X-Forwarded-For": "203.0.113.9:5000"}
    assert [sign_in(url, forwarded, password="x" * 20).status_code for _ in range(3)] == [401, 401, 401]
    blocked = sign_in(url, forwarded)
    assert blocked.status_code == 429 and int(blocked.headers["Retry-After"]) > 0
    assert "Set-Cookie" not in blocked.headers
    other_client = {**headers, "X-Forwarded-For": "198.51.100.7:1"}
    assert sign_in(url, other_client).status_code == 200
    assert sign_in(url, {**headers, "Origin": "https://evil.example"}).status_code == 403
    assert sign_in(url, {**headers, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert requests.post(url + "/api/login", data="a=b", headers=headers, timeout=5).status_code == 415


def test_password_sessions_expire_when_idle_or_too_old():
    now = [0.0]
    auth = PasswordAuthenticator("ops.admin", hash_password(PASSWORD), idle_seconds=60,
                                 absolute_seconds=300, clock=lambda: now[0])
    token = auth.login("ops.admin", PASSWORD, "c")
    assert token and auth.validate(token)
    now[0] = 50
    assert auth.validate(token)
    now[0] = 109
    assert auth.validate(token)
    now[0] = 400
    assert not auth.validate(token)
    fresh = auth.login("ops.admin", PASSWORD, "c")
    assert fresh and fresh != token
    auth.logout(fresh)
    assert not auth.validate(fresh)


def test_password_hash_is_salted_and_configuration_fails_closed(tmp_path, monkeypatch):
    assert hash_password(PASSWORD) != hash_password(PASSWORD) and PASSWORD not in hash_password(PASSWORD)
    with pytest.raises(BackupError, match="at least"):
        hash_password("short")
    good = hash_password(PASSWORD)
    env = {"ARMBACKUP_AUTH_MODE": "password", "ARMBACKUP_AUTH_USERNAME": "ops.admin",
           "ARMBACKUP_AUTH_PASSWORD_HASH": good}
    assert load_auth(env).password is not None
    assert load_auth({**env, "ARMBACKUP_AUTH_MODE": " Password "}).mode == "password"
    for broken in ({"ARMBACKUP_AUTH_PASSWORD_HASH": ""}, {"ARMBACKUP_AUTH_USERNAME": ""},
                   {"ARMBACKUP_AUTH_PASSWORD_HASH": "plaintext"}, {"ARMBACKUP_AUTH_USERNAME": "a b"},
                   {"ARMBACKUP_AUTH_MODE": "none"}, {"ARMBACKUP_AUTH_IDLE_MINUTES": "0"},
                   {"ARMBACKUP_AUTH_MAX_FAILURES": "x"}):
        with pytest.raises(BackupError):
            load_auth({**env, **broken})
    with pytest.raises(BackupError, match="unresolved Key Vault reference"):
        load_auth({**env, "ARMBACKUP_AUTH_PASSWORD_HASH": "@Microsoft.KeyVault(SecretUri=https://v.vault.azure.net/secrets/h/)"})
    entra = {"ARMBACKUP_OPERATOR_ID": SID, "ARMBACKUP_TENANT_ID": SID}
    with pytest.raises(BackupError, match="temporarily disabled"):
        load_auth({**entra, "ARMBACKUP_AUTH_MODE": "entra"})
    default = load_auth(entra)
    assert default.mode == "password" and default.password is not None
    assert default.password.username == "admin"
    client = "203.0.113.9"
    assert default.password.login("admin", "password", client)
    assert not default.password.login("admin", "wrong-password", client)
    monkeypatch.setattr(auth_module, "ENTRA_ENABLED", True)
    assert load_auth({**entra, "ARMBACKUP_AUTH_MODE": "entra"}).operator_id == SID
    with pytest.raises(BackupError, match="Entra mode"):
        load_auth({"ARMBACKUP_AUTH_MODE": "entra"})


def test_hosted_console_refuses_entra_while_it_is_disabled(console):
    console.config = replace(console.config, archive_mode="blob")
    with pytest.raises(BackupError, match="temporarily disabled"):
        ConsoleServer(("127.0.0.1", 0), console, hosted_host="unit.azurewebsites.net",
                      operator_id=SID, tenant_id=SID)


def test_password_sign_in_is_hosted_only(console):
    auth = PasswordAuthenticator("ops.admin", hash_password(PASSWORD))
    with pytest.raises(BackupError, match="hosted"):
        ConsoleServer(("127.0.0.1", 0), console, password_auth=auth)


def test_update_saves_current_snapshot_before_apply_and_checks_whole_configuration(console):
    drift(console)
    before = copy.deepcopy(console.arm.resources[RID.lower()])
    plan = review(console)
    assert plan["comparison"]["status"] == "critical"
    result = execute(console, plan)
    assert result["comparison"]["status"] == "same"
    safety = console.read_run(result["safetyRunId"])
    assert safety["verified"]
    assert safety["envelopes"][0]["raw"] == before
    assert console.arm.resources[RID.lower()]["properties"]["securityRules"][0]["properties"]["destinationPortRange"] == "443"
    assert len(writes(console)) == 1
    latest = console.state()["latestView"]["snapshots"][0]
    assert latest["sourceRunId"] == RUN
    assert latest["comparison"]["status"] == "same"


def test_newer_backup_omitting_a_deleted_resource_preserves_its_last_verified_source(console):
    new_id = RID + "-new"
    new_raw = copy.deepcopy(console.arm.resources[RID.lower()])
    new_raw.update({"id": new_id, "name": "nsg-unit-new"})
    del console.arm.resources[RID.lower()]
    console.arm.resources[new_id.lower()] = new_raw
    newer = "20261031T050000Z-abcdefabcdef"
    Backup(console.config.capture, console.arm, console.archive, console.events_factory("unit")).run(
        newer, inventory=[Resource(new_id, NSG, SID, GROUP)],
    )
    state = console.state()
    rows = {snapshot["resourceId"]: snapshot for snapshot in state["latestView"]["snapshots"]}
    assert len(rows) == 2
    assert rows[RID]["sourceRunId"] == RUN
    assert rows[RID]["comparison"]["status"] == "critical"
    assert rows[new_id]["sourceRunId"] == newer
    assert state["latestView"]["viewOnly"] is True
    assert console.report("latest")["report"]["sourceTimesVary"] is True


def test_create_preserves_original_and_records_target_absence(console):
    source = copy.deepcopy(console.arm.resources[RID.lower()])
    plan = review(console, "create")
    result = execute(console, plan)
    assert console.arm.resources[RID.lower()] == source
    safety = console.read_run(result["safetyRunId"])
    assert len(safety["envelopes"]) == 1
    assert safety["manifest"]["absences"][0]["resourceId"] == plan["targetResourceId"]
    assert console.arm.resources[plan["targetResourceId"].lower()]["name"] == "nsg-unit-clone"


def test_deleted_resource_recreation_preserves_absence_without_inventing_snapshot(console):
    del console.arm.resources[RID.lower()]
    plan = review(console, "create", targetName="nsg-unit")
    result = execute(console, plan)
    safety = console.read_run(result["safetyRunId"])
    assert safety["verified"]
    assert safety["envelopes"] == []
    assert len(safety["manifest"]["absences"]) == 1
    assert RID.lower() in console.arm.resources


def test_storage_failure_at_safety_marker_prevents_every_arm_write(console):
    drift(console)
    plan = review(console)
    original = console.archive.put

    def fail_marker(name, content):
        if name.endswith(".pack"):
            raise BackupError("Test safety marker write failed")
        original(name, content)

    with patch.object(console.archive, "put", side_effect=fail_marker):
        with pytest.raises(BackupError, match="safety marker"):
            execute(console, plan)
    assert writes(console) == []


def test_log_delivery_failure_at_safety_phase_prevents_every_arm_write(console):
    drift(console)
    plan = review(console)
    events = console.events_factory("unused")
    events.fail_at = events.flushes + 1
    with pytest.raises(BackupError, match="log ingestion"):
        execute(console, plan)
    assert writes(console) == []


@pytest.mark.parametrize("change", ["configuration", "deletion", "ownership"])
def test_change_since_review_invalidates_plan_without_put(console, change):
    drift(console)
    plan = review(console)
    if change == "deletion":
        del console.arm.resources[RID.lower()]
    elif change == "ownership":
        console.arm.resources[RID.lower()]["tags"]["armbackupLab"] = "another"
    else:
        console.arm.resources[RID.lower()]["tags"]["new"] = "later"
    with pytest.raises(BackupError):
        execute(console, plan)
    assert writes(console) == []


def test_create_target_appearing_after_review_is_not_overwritten(console):
    plan = review(console, "create")
    console.arm.resources[plan["targetResourceId"].lower()] = {
        **copy.deepcopy(console.arm.resources[RID.lower()]), "id": plan["targetResourceId"],
    }
    with pytest.raises(BackupError, match="changed after review"):
        execute(console, plan)
    assert writes(console) == []


def test_403_is_unknown_and_never_treated_as_missing(console):
    console.arm.denied.add(RID.lower())
    state = console.state()
    assert state["current"][RID.lower()]["status"] == "error"
    assert state["runs"][0]["snapshots"][0]["comparison"]["status"] == "unknown"
    with pytest.raises(BackupError, match="unconfirmed"):
        review(console, "create")
    assert writes(console) == []


def test_in_progress_provisioning_is_not_green_or_restorable(console):
    console.arm.resources[RID.lower()]["properties"]["provisioningState"] = "Updating"
    snapshot = console.state()["runs"][0]["snapshots"][0]
    assert snapshot["comparison"]["status"] == "unknown"
    with pytest.raises(BackupError, match="provisioning"):
        review(console)
    assert writes(console) == []


@pytest.mark.parametrize("invalid", [
    RID.replace(SID, "22222222-2222-2222-2222-222222222222"),
    RID.replace(GROUP, GROUP + "-other"),
    RID + "/securityRules/a",
    "https://management.azure.com" + RID,
    RID + "?api-version=2024-05-01",
    RID.replace("nsg-unit", "../outside"),
])
def test_resource_scope_is_checked_before_azure_write(console, invalid):
    with pytest.raises(BackupError):
        review(console, resourceId=invalid)
    assert writes(console) == []


@pytest.mark.parametrize("field,value", [("ticket", ""), ("reason", "x"), ("mode", "upsert")])
def test_ticket_reason_and_explicit_mode_are_required(console, field, value):
    with pytest.raises(BackupError):
        review(console, **{field: value})
    assert writes(console) == []


def test_attached_resources_are_blocked_in_lab(console):
    console.arm.resources[RID.lower()]["properties"]["subnets"] = [{"id": SCOPE + "/some-subnet"}]
    with pytest.raises(BackupError, match="Attached"):
        review(console)
    assert writes(console) == []


def test_plan_hash_exact_name_expiry_and_replay_gate_writes(console):
    drift(console)
    plan = review(console)
    with pytest.raises(BackupError, match="hash"):
        execute(console, plan, approvalSha256="bad")
    with pytest.raises(BackupError, match="exact target"):
        execute(console, plan, confirmTarget="wrong")
    execute(console, plan)
    with pytest.raises(BackupError, match="already been submitted"):
        execute(console, plan)
    assert len(writes(console)) == 1
    other = review(console, "create", targetName="another")
    path = f"console/plans/{other['id']}.json"
    raw = json.loads(console.archive.get(path))
    raw["expiresAt"] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    with patch.object(console.archive, "get", side_effect=lambda name: encode_json(raw) if name == path else b""):
        with pytest.raises(BackupError, match="expired"):
            execute(console, {**other, "approvalSha256": digest(encode_json(raw))})


def test_noop_update_is_not_written_or_backed_up_unnecessarily(console):
    plan = review(console)
    assert plan["noChange"] is True
    before = len(console.archive.names("runs"))
    with pytest.raises(BackupError, match="unnecessary"):
        execute(console, plan)
    assert writes(console) == []
    assert len(console.archive.names("runs")) == before


def test_review_expiring_during_safety_backup_is_rechecked_at_the_write_boundary(console):
    drift(console)
    plan = review(console)
    now = datetime.now(UTC)
    with patch("armbackup.console.datetime", wraps=datetime) as clock:
        clock.now.side_effect = [now, now + timedelta(minutes=15)]
        with pytest.raises(BackupError, match="expired before write"):
            execute(console, plan)
    assert writes(console) == []
    packs = [name for name in console.archive.names("runs/v2") if name.endswith(".pack")]
    assert len(packs) == 2 and all(read_pack_header(console.archive, p)["verified"] for p in packs)


def test_changed_api_profile_invalidates_a_previously_reviewed_plan(console):
    drift(console)
    plan = review(console)
    console.config = replace(console.config, capture=replace(
        console.config.capture, api_versions={**console.config.capture.api_versions, NSG: "2025-01-01"},
    ))
    with pytest.raises(BackupError, match="API changed"):
        execute(console, plan)
    assert writes(console) == []


def test_corrupt_backup_is_explicitly_unusable_and_other_inventory_remains_visible(console):
    path = console.archive._path(pack_blob_name(RUN))
    path.write_bytes(path.read_bytes() + b" ")
    state = console.state()
    assert state["runs"][0]["status"] == "IntegrityError"
    assert state["warnings"]
    assert len(state["resources"]) == 1
    with pytest.raises(BackupError, match="hash|size"):
        review(console)
    assert writes(console) == []


def test_policy_is_enforced_by_next_actual_capture_and_empty_result_is_not_success(console):
    policy = {"scopeIds": ["resource-group"], "types": [NSG],
              "tags": [{"key": "CUSTOMER", "operator": "equals", "value": "beta"}]}
    console.save_policy({"id": "policy-test"}, {"policy": policy})
    assert console.read_policy() == policy
    with pytest.raises(BackupError, match="No current workloads"):
        console.backup({"id": "backup-test"}, {})
    assert len([name for name in console.archive.names("runs/v2") if name.endswith(".pack")]) == 1


def test_combined_backup_saves_and_captures_the_exact_submitted_policy(console):
    policy = {"scopeIds": [RID], "types": [NSG], "tags": []}
    with patch.object(console, "read_policy", side_effect=AssertionError("Must use the saved request")):
        job = console.submit("backup", {"policy": policy, "label": "save and back up"})
        console.futures[job["id"]].result(timeout=5)
    outcome = console.job(job["id"])
    assert outcome["status"] == "Succeeded"
    assert outcome["policySaved"] is True
    assert outcome["savedPolicy"] == console.read_policy() == policy
    manifest = console.read_run(outcome["result"]["runId"])["manifest"]
    assert manifest["selection"]["scopeIds"] == policy["scopeIds"]
    assert manifest["capturedCount"] == 1
    saved = json.loads(console.archive.get(f"console/jobs/{job['id']}/finished.json"))
    assert saved["policySaved"] and saved["result"]["capturedCount"] == 1


@pytest.mark.parametrize("failure", ["validation", "storage", "logging"])
def test_combined_backup_never_captures_when_policy_save_fails(console, failure):
    policy = {"scopeIds": [RID], "types": [] if failure == "validation" else [NSG], "tags": []}
    original = console.archive.put

    def put(name, content):
        if failure == "storage" and name.startswith("console/policies/"):
            raise BackupError("Policy storage unavailable")
        original(name, content)

    if failure == "logging":
        events = console.events_factory("policy")
        events.fail_at = events.flushes + 1
    with patch.object(console.archive, "put", side_effect=put), patch.object(console, "inventory") as inventory:
        job = console.submit("backup", {"policy": policy})
        console.futures[job["id"]].result(timeout=5)
    outcome = console.job(job["id"])
    assert outcome["status"] == "Failed"
    assert outcome["savePolicy"] is True
    assert outcome.get("policySaved") is not True
    assert outcome["phase"] == "saving-policy"
    inventory.assert_not_called()
    assert not console.archive.names("console/policies")


def test_combined_backup_keeps_saved_policy_and_reports_partial_failure(console):
    policy = {"scopeIds": [RID], "types": [NSG],
              "tags": [{"key": "customer", "operator": "equals", "value": "no-matches"}]}
    job = console.submit("backup", {"policy": policy})
    console.futures[job["id"]].result(timeout=5)
    outcome = console.job(job["id"])
    assert outcome["status"] == "Failed"
    assert outcome["policySaved"] is True
    assert outcome["savedPolicy"] == console.read_policy() == policy
    assert "No current workloads" in outcome["error"]
    assert outcome["selectionSummary"]["inventoryCount"] >= 1
    assert outcome["selectionSummary"]["selectedCount"] == 0
    assert outcome["diagnostics"]["phase"] == "preparing-backup"
    assert len(console.archive.names("console/policies")) == 1
    assert len([name for name in console.archive.names("runs/v2") if name.endswith(".pack")]) == 1

    # Capture failure after policy save records captureFailures and failed resource summary on the job.
    valid_policy = {"scopeIds": [RID], "types": [NSG], "tags": []}
    console.arm.denied.add(RID.lower())
    try:
        cap_job = console.submit("backup", {"policy": valid_policy})
        console.futures[cap_job["id"]].result(timeout=5)
        cap_outcome = console.job(cap_job["id"])
        assert cap_outcome["status"] == "Failed"
        assert cap_outcome["policySaved"] is True
        assert cap_outcome["captureFailures"][0]["id"] == RID
        assert "nsg-unit" in cap_outcome["error"]
    finally:
        console.arm.denied.discard(RID.lower())


def test_combined_backup_rejects_bad_label_before_saving_policy(console):
    with pytest.raises(BackupError, match="label"):
        console.backup({"id": "bad-label"}, {
            "policy": {"scopeIds": [RID], "types": [NSG], "tags": []}, "label": 123,
        })
    assert not console.archive.names("console/policies")


def test_save_only_job_persists_policy_without_starting_capture(console):
    policy = {"scopeIds": [RID], "types": [NSG], "tags": []}
    with patch.object(console, "backup") as backup:
        job = console.submit("policy", {"policy": policy})
        console.futures[job["id"]].result(timeout=5)
    assert console.job(job["id"])["status"] == "Succeeded"
    assert console.read_policy() == policy
    backup.assert_not_called()
    assert len([name for name in console.archive.names("runs/v2") if name.endswith(".pack")]) == 1


def test_policy_order_uses_revision_not_random_filename_or_equal_timestamps(console):
    first = {"scopeIds": ["resource-group"], "types": [NSG], "tags": []}
    second = {**first, "scopeIds": [RID]}
    with patch("armbackup.console.utc_now", return_value="2026-10-31T00:00:00.000Z"):
        console.save_policy({"id": "first"}, {"policy": first})
        console.save_policy({"id": "second"}, {"policy": second})
    assert console.read_policy() == second
    assert console.policy_record()["revision"] == 2


def test_safety_snapshot_readback_mismatch_blocks_write_even_after_an_observation_matches(console):
    drift(console)
    plan = review(console)
    original = console.arm.request
    calls = 0

    def change_during_capture(method, path, api_version=None, body=None):
        nonlocal calls
        if method == "GET" and path == RID:
            calls += 1
            if calls == 2:
                console.arm.resources[RID.lower()]["tags"]["changedDuringCapture"] = "true"
        return original(method, path, api_version, body)

    with patch.object(console.arm, "request", side_effect=change_during_capture):
        with pytest.raises(BackupError, match="while capturing"):
            execute(console, plan)
    assert writes(console) == []


def test_state_exposes_normalized_resource_created_at_from_arm_expand_or_system_data(console):
    console.arm.resources[RID.lower()]["createdTime"] = "2026-10-15T09:30:00.123456+09:00"
    state = console.state()
    assert state["resources"][0]["createdAt"] == "2026-10-15T00:30:00.123456Z"
    del console.arm.resources[RID.lower()]["createdTime"]
    console.arm.resources[RID.lower()]["systemData"] = {"createdAt": "2026-10-16T04:00:00Z"}
    assert console.state()["resources"][0]["createdAt"] == "2026-10-16T04:00:00Z"


def test_explicit_inventory_cannot_lie_about_resource_id_scope(console):
    outside = RID.replace(GROUP, GROUP + "-outside")
    with pytest.raises(BackupError, match="outside"):
        Backup(console.config.capture, console.arm, console.archive, console.events_factory("unit")).run(
            "20261031T040000Z-123456abcdef",
            inventory=[Resource(outside, NSG, SID, GROUP)],
        )


def test_report_records_observation_scope_limits_and_checksum_without_raw_credentials(console):
    report = console.report(RUN)
    assert digest(encode_json(report["report"])) == report["sha256"]
    assert report["report"]["scope"] == SCOPE
    assert report["report"]["dataPlaneIncluded"] is False
    assert len(report["report"]["resources"]) == 1
    assert "sessionToken" not in json.dumps(report)


def test_background_job_is_persistent_and_failures_are_terminal(console):
    job = console.submit("policy", {"policy": {"scopeIds": [], "types": [NSG], "tags": []}})
    for _ in range(100):
        outcome = console.job(job["id"])
        if outcome["status"] == "Failed":
            break
        time.sleep(0.01)
    assert outcome["status"] == "Failed"
    console.futures[job["id"]].result(timeout=5)
    saved = json.loads(console.archive.get(f"console/jobs/{job['id']}/finished.json"))
    assert saved["status"] == "Failed"
    assert saved["errorCode"] == "BackupError"


@pytest.mark.parametrize("error,message", [
    (BackupError("Actionable validation failure"), "Actionable validation failure"),
    (OSError("do-not-log-internal-details"), "OSError"),
    (ValueError("do-not-log-internal-details"), "ValueError"),
])
def test_failure_events_include_safe_actionable_messages(console, error, message):
    with patch.object(console, "save_policy", side_effect=error):
        submitted = console.submit("policy", {})
        console.futures[submitted["id"]].result(timeout=5)
    outcome = console.job(submitted["id"])
    assert outcome["status"] == "Failed"
    failure = next(item for item in console.events_factory("unit").records
                   if item["Event"] == "console_operation_failed")
    assert failure["message"] == outcome["error"] == message
    assert "do-not-log-internal-details" not in json.dumps(failure)


def test_job_is_not_successful_before_terminal_journal_is_durable(console):
    entered, release = threading.Event(), threading.Event()
    original = console.archive.put

    def wait_for_journal(name, content):
        if name.endswith("/finished.json"):
            entered.set()
            release.wait(timeout=5)
        original(name, content)

    policy = {"scopeIds": ["resource-group"], "types": [NSG], "tags": []}
    with patch.object(console.archive, "put", side_effect=wait_for_journal):
        job = console.submit("policy", {"policy": policy})
        assert entered.wait(timeout=5)
        assert console.job(job["id"])["status"] == "Running"
        assert console.job(job["id"])["phase"] == "persisting-audit"
        release.set()
        console.futures[job["id"]].result(timeout=5)
    assert console.job(job["id"])["status"] == "Succeeded"


def test_abandoned_requested_operation_is_unconfirmed_not_hidden_or_successful(console):
    identifier = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    console.archive.put(f"console/jobs/{identifier}/requested.json", encode_json({
        "id": identifier, "status": "Queued", "startedAt": "2026-10-31T00:00:00Z",
        "action": "restore", "scope": SCOPE,
    }))
    record = console.state()["journal"][0]
    assert record["status"] == "Unconfirmed"
    assert record["writeAttempted"] is None
    assert record["warning"]


@pytest.fixture
def live_url(console):
    server = ConsoleServer(("127.0.0.1", 0), console)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_live_http_does_not_expose_azure_credentials_or_demo_fallback(live_url):
    url, server = live_url
    page = requests.get(url, timeout=5)
    assert page.status_code == 200
    assert 'src="/live-bootstrap.mjs"' in page.text
    assert "LIVE" in page.text
    assert 'class="preview-banner' not in page.text
    assert 'id="preview-guide"' in page.text
    assert 'id="app-dialog"' in page.text
    assert 'class="sidebar-note"' not in page.text
    assert 'class="workspace-label"' not in page.text
    assert "connect-src 'self'" in page.headers["Content-Security-Policy"]
    session = requests.get(url + "/api/session", timeout=5).json()
    assert session["mode"] == "live-lab"
    assert session["sessionToken"] == server.session_token
    assert "credential" not in session
    assert requests.get(url + "/api/state", timeout=5).status_code == 403
    state = requests.get(url + "/api/state", headers={"X-Console-Token": server.session_token}, timeout=5)
    assert state.status_code == 202
    assert state.json()["statePending"]
    assert state.json()["mode"] == "live-lab"


def test_http_cached_state_returns_while_one_shared_refresh_is_blocked(live_url):
    url, server = live_url
    console = server.console
    initial = console.initial_state(fresh=True)
    entered, release = threading.Event(), threading.Event()
    def collect():
        entered.set()
        assert release.wait(5)
        return {key: value for key, value in initial.items() if key != "materializedView"}
    console.views.loader = Mock(side_effect=collect)
    console.views.invalidate()
    headers = {"X-Console-Token": server.session_token, "Origin": url}
    try:
        response = requests.get(url + "/api/state", headers=headers, timeout=2)
        assert response.status_code == 200 and entered.wait(2)
        assert not release.is_set()
        assert response.json()["materializedView"]["requiresLiveRefresh"]
        refresh = response.json()["viewRefresh"]
        started = requests.post(url + "/api/state/refresh", headers=headers, json={}, timeout=2)
        assert started.status_code == 202
        assert started.json()["id"] == refresh["id"]
        progress = requests.get(url + "/api/state/refresh?id=" + refresh["id"], headers=headers, timeout=2)
        assert progress.json()["status"] == "Running"
        release.set()
        console.views.wait(refresh["id"])
        completed = requests.get(url + "/api/state/refresh?id=" + refresh["id"], headers=headers, timeout=2)
        assert completed.json()["state"]["materializedView"]["requiresLiveRefresh"] is False
        assert console.views.loader.call_count == 1
        invalid = requests.post(url + "/api/state/refresh", headers=headers, json={"force": "yes"}, timeout=2)
        assert invalid.status_code == 400
    finally:
        release.set()


def test_scheduled_reads_and_fresh_query_never_collect_or_enumerate_archives(console):
    console.initial_state(fresh=True)
    console.snapshot_only = True
    original_request = console.views.request
    original_names = console.archive.names
    original_arm = console.arm.request
    console.views.request = Mock(side_effect=AssertionError("Reader must not collect"))
    console.archive.names = Mock(side_effect=AssertionError("Reader must not enumerate"))
    console.arm.request = Mock(side_effect=AssertionError("Reader must not query ARM"))
    state = console.initial_state(fresh=True)
    assert state["workspace"]["collectionMode"] == "scheduled-collector"
    assert state["materializedView"]["requiresLiveRefresh"] is False

    # Explicit user refresh (force=True) immediately collects live resources & backups
    console.views.request = original_request
    console.archive.names = original_names
    console.arm.request = original_arm
    console.verify_connection = Mock()
    started = console.refresh_state(force=True)
    refreshed = console.views.wait(started["id"])
    assert refreshed["collection"]["status"] == "Succeeded"
    assert refreshed["materializedView"]["requiresLiveRefresh"] is False


def test_scheduled_no_view_returns_pending_without_starting_first_collection(console):
    console.snapshot_only = True
    console.views.request = Mock(side_effect=AssertionError("No browser-triggered bootstrap"))
    console.archive.names = Mock(side_effect=AssertionError("No listing even on first run"))
    state = console.initial_state()
    assert state["statePending"]
    assert state["collection"]["status"] == "NotStarted"


def test_scheduled_collector_persists_success_and_failure_without_losing_last_good_view(console):
    console.snapshot_only = True
    console.verify_connection = Mock()
    first = collect_once(console)
    pointer = console.archive.read_pointer(console.state_view().pointer)
    assert first["materializedView"]["persisted"]
    assert console.initial_state()["collection"]["status"] == "Succeeded"
    console.verify_connection.side_effect = BackupError("ARM permission denied")
    with pytest.raises(BackupError, match="ARM permission denied"):
        collect_once(console)
    assert console.archive.read_pointer(console.state_view().pointer) == pointer
    saved = console.initial_state()
    assert saved["resources"] == first["resources"]
    assert saved["collection"]["status"] == "Failed"
    assert saved["materializedView"]["requiresLiveRefresh"]
    console.verify_connection.side_effect = None
    collect_once(console)
    assert console.initial_state()["collection"]["status"] == "Succeeded"
    assert not console.initial_state()["materializedView"]["requiresLiveRefresh"]


def test_scheduled_history_relations_and_report_use_worker_snapshot_without_arm_or_enumeration(console):
    console.snapshot_only = True
    console.verify_connection = Mock()
    collected = collect_once(console)
    console.arm.request = Mock(side_effect=AssertionError("Read-only page queried ARM"))
    names = console.archive.names
    console.archive.names = Mock(side_effect=AssertionError("Read-only page enumerated backups"))
    assert console.change_history() == collected["changeHistory"]
    assert console.bundle_inventory() == collected["relations"]
    assert console.report("latest")["report"]["currentObservationFinishedAt"] == collected["observedAt"]
    console.archive.names = names
    assert console.change_detail("", RUN, RID)["afterRunId"] == RUN


def test_scheduled_relations_failure_is_explicit_but_does_not_hide_other_saved_data(console):
    console.snapshot_only = True
    console.verify_connection = Mock()
    console.live_bundle_inventory = Mock(side_effect=BackupError("Relations observation denied"))
    collected = collect_once(console)
    assert collected["resources"]
    assert "Relations: Relations observation denied" in collected["warnings"]
    with pytest.raises(BackupError, match="Relations observation denied"):
        console.bundle_inventory()


def test_scheduled_worker_collection_failure_is_durable_and_missing_view_is_not_empty_success(console):
    console.snapshot_only = True
    console.verify_connection = Mock()
    console.views.loader = Mock(side_effect=BackupError("ARG timeout"))
    with pytest.raises(BackupError, match="ARG timeout"):
        collect_once(console)
    state = console.initial_state()
    assert state["statePending"]
    assert state["collection"]["status"] == "Failed"
    assert "ARG timeout" in state["collection"]["error"]


def test_scheduled_corrupt_view_is_reported_without_deleting_it_in_reader(console):
    console.initial_state(fresh=True)
    console.snapshot_only = True
    pointer = console.state_view().pointer
    console.archive.root.joinpath(*pointer.split("/")).write_bytes(b"partial")
    console.views.request = Mock(side_effect=AssertionError("Reader cannot repair by collection"))
    state = console.initial_state()
    assert state["statePending"]
    assert state["cacheRecovery"]["status"] == "Invalid"
    assert console.archive.read_pointer(pointer)[0] == b"partial"


def test_snapshot_connection_initializes_storage_but_does_not_preflight_arm(console):
    with (
        patch("armbackup.console.credential"),
        patch("armbackup.console.ArmClient") as arm,
        patch("armbackup.console.LocalArchive", return_value=console.archive),
    ):
        reader = LiveConsole.connect(console.config, snapshot_only=True)
        try:
            assert reader.snapshot_only
            arm.return_value.request.assert_not_called()
        finally:
            reader.close()


def test_scheduled_http_passive_state_is_storage_only_while_explicit_refresh_and_save_backup_update_immediately(live_url):
    url, server = live_url
    console = server.console
    console.initial_state(fresh=True)
    console.snapshot_only = True
    console.verify_connection = Mock()
    original_request = console.views.request
    console.views.request = Mock(side_effect=AssertionError("HTTP read must not collect"))
    headers = {"X-Console-Token": server.session_token}
    response = requests.get(url + "/api/state?fresh=1", headers=headers, timeout=2)
    assert response.status_code == 200
    assert response.json()["workspace"]["collectionMode"] == "scheduled-collector"

    # 1. Explicit POST /api/state/refresh immediately reads live Azure & backup list even in scheduled-collector mode
    console.views.request = original_request
    extra_id = RID + "-added-live"
    console.arm.resources[extra_id.lower()] = {
        **copy.deepcopy(console.arm.resources[RID.lower()]),
        "id": extra_id,
        "name": "nsg-unit-added-live",
    }
    refresh = requests.post(url + "/api/state/refresh", json={"force": True}, headers=headers, timeout=5)
    assert refresh.status_code in {200, 202}
    ref_body = refresh.json()
    if ref_body["status"] == "Running":
        wait_for(
            lambda: requests.get(f"{url}/api/state/refresh?id={ref_body['id']}", headers=headers, timeout=2).json()["status"] == "Succeeded",
            "Explicit refresh did not complete",
        )
        ref_body = requests.get(f"{url}/api/state/refresh?id={ref_body['id']}", headers=headers, timeout=2).json()
    assert ref_body["status"] == "Succeeded"
    assert any(item["id"].lower() == extra_id.lower() for item in ref_body["state"]["resources"])

    # 2. Save-and-backup (POST /api/backup with policy) wakes SnapshotScheduler after future completion
    #    and supports immediate POST /api/state/refresh so /api/state reflects the new backup right away.
    scheduler = SnapshotScheduler(console, interval=300)
    console.on_state_change = scheduler.wake
    scheduler.start()
    try:
        wait_for(lambda: scheduler.snapshot().get("state") == "Succeeded", "initial scheduler run")
        before_runs = {run["id"] for run in requests.get(url + "/api/state", headers=headers, timeout=2).json()["runs"]}
        submitted = requests.post(
            url + "/api/backup",
            json={"policy": {"scopeIds": ["resource-group"], "types": [NSG], "tags": []}, "label": "save-and-backup-live"},
            headers=headers,
            timeout=5,
        )
        assert submitted.status_code == 202
        job_id = submitted.json()["id"]
        wait_for(
            lambda: requests.get(f"{url}/api/jobs/{job_id}", headers=headers, timeout=2).json()["status"] in {"Succeeded", "Failed"},
            "save-backup job did not finish",
        )
        finished_job = requests.get(f"{url}/api/jobs/{job_id}", headers=headers, timeout=2).json()
        assert finished_job["status"] == "Succeeded"
        new_run_id = finished_job["result"]["runId"]
        assert new_run_id not in before_runs

        # Explicit post-backup refresh (called by save-backup in live-app.mjs) shares StateRefresher with SnapshotScheduler
        post_ref = requests.post(url + "/api/state/refresh", json={"force": True}, headers=headers, timeout=5).json()
        if post_ref["status"] == "Running":
            wait_for(
                lambda: requests.get(f"{url}/api/state/refresh?id={post_ref['id']}", headers=headers, timeout=2).json()["status"] == "Succeeded",
                "post-backup refresh did not finish",
            )
        immediate_state = requests.get(url + "/api/state", headers=headers, timeout=2).json()
        assert any(run["id"] == new_run_id for run in immediate_state["runs"])
        assert any(snap["sourceRunId"] == new_run_id for snap in immediate_state["latestView"]["snapshots"])
    finally:
        scheduler.close()


def wait_for(predicate, message, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(message)


def test_scheduler_publishes_without_any_browser_and_survives_failures(console):
    console.snapshot_only = True
    console.verify_connection = Mock()
    scheduler = SnapshotScheduler(console, interval=0.05, busy_retry=0.05)
    scheduler.start()
    try:
        wait_for(lambda: scheduler.snapshot().get("state") == "Succeeded", "first snapshot was not published")
        assert console.initial_state()["collection"]["status"] == "Succeeded"
        console.verify_connection.side_effect = BackupError("ARM denied")
        wait_for(lambda: scheduler.snapshot().get("state") == "Failed", "failure was not reported")
        assert scheduler.snapshot()["errorCode"] == "BackupError"
        assert "ARM denied" not in json.dumps(scheduler.snapshot())
        assert console.initial_state()["resources"]
        console.verify_connection.side_effect = None
        wait_for(lambda: scheduler.snapshot().get("state") == "Succeeded", "scheduler stopped after a failure")
    finally:
        scheduler.close()
    assert scheduler.thread is not None and not scheduler.thread.is_alive()


def test_scheduler_defers_while_an_operation_runs_and_wakes_when_asked(console):
    console.snapshot_only = True
    console.verify_connection = Mock()
    busy: Future[None] = Future()
    with console.jobs_lock:
        console.futures["running-operation"] = busy
    scheduler = SnapshotScheduler(console, interval=3600, busy_retry=0.05)
    scheduler.start()
    try:
        time.sleep(0.5)
        assert scheduler.snapshot() == {"state": "Starting"}
        busy.set_result(None)
        wait_for(lambda: scheduler.snapshot().get("state") == "Succeeded", "deferred collection never ran")
        finished = scheduler.snapshot()["finishedAt"]
        scheduler.wake()
        wait_for(lambda: scheduler.snapshot().get("finishedAt") != finished, "wake did not collect again")
    finally:
        scheduler.close()


def test_finished_operations_notify_the_scheduler_hook(console):
    console.on_state_change = Mock()
    job = console.submit("policy", {"policy": {"scopeIds": [RID], "types": [NSG], "tags": []}})
    console.futures[job["id"]].result(timeout=5)
    console.on_state_change.assert_called_once_with()


def test_health_reports_collector_status_without_error_text(live_url):
    url, server = live_url
    scheduler = SnapshotScheduler(server.console)
    scheduler.status = {"state": "Failed", "errorCode": "BackupError"}
    server.collector = scheduler
    health = requests.get(url + "/health", timeout=5).json()
    assert health["collector"] == {"state": "Failed", "errorCode": "BackupError"}


@pytest.mark.parametrize("headers", [
    {"Host": "attacker.example"}, {"Origin": "https://attacker.example"},
    {"Sec-Fetch-Site": "cross-site"},
])
def test_live_http_rejects_rebinding_and_cross_origin_before_returning_session(live_url, headers):
    url, _ = live_url
    assert requests.get(url + "/api/session", headers=headers, timeout=5).status_code == 403


def test_live_http_rejects_untrusted_mutation_oversized_input_and_unknown_api(live_url):
    url, server = live_url
    assert requests.post(url + "/api/restore", json={}, timeout=5).status_code == 403
    headers = {"X-Console-Token": server.session_token}
    assert requests.post(url + "/api/backup", data="x", headers=headers, timeout=5).status_code == 415
    assert requests.post(url + "/api/backup", json={"label": "x" * 33000}, headers=headers, timeout=5).status_code == 413
    assert requests.post(url + "/api/delete", json={}, headers=headers, timeout=5).status_code == 404
    assert requests.get(url + "/config.json", timeout=5).status_code == 404


def test_health_reports_the_deployed_build_only_when_known(live_url):
    url, server = live_url
    assert "build" not in requests.get(url + "/health", timeout=5).json()
    server.build = "484f0adb5f3f05b2395cec48733142d931af7008"
    assert requests.get(url + "/health", timeout=5).json()["build"] == "484f0adb5f3f"


def exchange(connection, method, path, *, headers=None, body=None):
    connection.request(method, path, body=body, headers=headers or {})
    response = connection.getresponse()
    response.read()
    return response


def test_connections_stay_open_between_requests_so_the_auth_proxy_never_reuses_a_closed_socket(live_url):
    url, server = live_url
    headers = {"X-Console-Token": server.session_token, "Content-Type": "application/json"}
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    try:
        for method, path, body in [("GET", "/health", None), ("HEAD", "/health", None),
                                   ("POST", "/api/state/refresh", b"{}"), ("GET", "/health", None),
                                   ("GET", "/missing.mjs", None)]:
            response = exchange(connection, method, path, headers=headers, body=body)
            assert response.version == 11 and not response.will_close, (method, path)
            assert response.getheader("Connection") is None
    finally:
        connection.close()


@pytest.mark.parametrize("case", ["wrong-type", "oversized", "untrusted"])
def test_posts_with_an_unread_body_close_the_connection_and_announce_it(live_url, case):
    url, server = live_url
    headers = {"X-Console-Token": server.session_token, "Content-Type": "application/json"}
    body = b'{"label": "' + b"x" * 40000 + b'"}' if case == "oversized" else b'{"label": "x"}'
    if case == "wrong-type":
        headers["Content-Type"] = "text/plain"
    if case == "untrusted":
        headers = {"Content-Type": "application/json"}
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    try:
        response = exchange(connection, "POST", "/api/backup", headers=headers, body=body)
        assert response.status in {403, 413, 415}
        assert response.getheader("Connection") == "close" and response.will_close
    finally:
        connection.close()
    assert requests.get(url + "/health", timeout=5).status_code == 200


def raw_exchange(port, payload: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(payload)
        received = b""
        while chunk := client.recv(65536):
            received += chunk
    return received


@pytest.mark.parametrize("framing", [
    "get-with-body", "head-with-body", "chunked-post", "duplicate-length",
])
def test_unread_bodies_and_ambiguous_framing_cannot_smuggle_a_second_request(live_url, framing):
    url, server = live_url
    smuggled = b"GET /health HTTP/1.1\r\nHost: smuggled\r\n\r\n"
    token = f"X-Console-Token: {server.session_token}\r\n".encode()
    if framing in {"get-with-body", "head-with-body"}:
        method = framing.split("-")[0].upper().encode()
        request = (method + b" /health HTTP/1.1\r\nHost: x\r\nContent-Length: " + str(len(smuggled)).encode()
                   + b"\r\n\r\n" + smuggled)
    elif framing == "chunked-post":
        request = (b"POST /api/state/refresh HTTP/1.1\r\nHost: x\r\n" + token
                   + b"Content-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n" + smuggled)
    else:
        request = (b"POST /api/state/refresh HTTP/1.1\r\nHost: x\r\n" + token
                   + b"Content-Type: application/json\r\nContent-Length: 2\r\nContent-Length: 2\r\n\r\n{}" + smuggled)
    received = raw_exchange(server.server_port, request)
    assert received.count(b"HTTP/1.1 ") == 1, received[:400]
    assert b"Connection: close" in received.split(b"\r\n\r\n", 1)[0]


def test_keep_alive_sockets_serve_many_concurrent_clients_without_dropping_requests(live_url):
    url, server = live_url

    def client(_):
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        try:
            return [exchange(connection, "GET", "/health").status for _ in range(8)]
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=24) as pool:
        results = list(pool.map(client, range(24)))
    assert results == [[200] * 8] * 24


def test_local_archive_atomic_no_overwrite_paths_lock_and_persistence(tmp_path):
    archive = LocalArchive(tmp_path / "archive")
    archive.put("runs/test/value.json", b"first")
    assert LocalArchive(archive.root).get("runs/test/value.json") == b"first"
    with pytest.raises(BackupError, match="write failed"):
        archive.put("runs/test/value.json", b"second")
    assert archive.get("runs/test/value.json") == b"first"
    archive.put("runs/test-extra/second.json", b"extra")
    archive.put("console/jobs/job-1/requested.json", b"{}")
    assert archive.names("runs") == ["runs/test-extra/second.json", "runs/test/value.json"]
    assert archive.names("runs/test") == [
        "runs/test-extra/second.json",
        "runs/test/value.json",
    ]
    assert archive.names("console/jobs/job-1") == ["console/jobs/job-1/requested.json"]
    assert archive.names("console/missing-prefix") == []
    assert [item["name"] for item in archive.list_entries("console/jobs")] == ["console/jobs/job-1/requested.json"]
    for path in ["../escape", "/absolute", "a\\b", "a//b"]:
        with pytest.raises(BackupError):
            archive.put(path, b"x")
    other = LocalArchive(archive.root)
    with archive.guard("capture"):
        archive.assert_lock()
        with pytest.raises(BackupError, match="Another process"):
            with other.guard("capture"):
                pytest.fail("Conflicting lock must not be acquired")
    with pytest.raises(BackupError, match="not held"):
        archive.assert_lock()
    assert not list(archive.root.rglob(".writing-*"))


def log_response(details):
    return {"tables": [{"columns": [{"name": name} for name in
                                    ["TimeGenerated", "Level", "Event", "ResourceId", "RunId",
                                     "Status", "ErrorCode", "Details"]],
                         "rows": [["2026-10-31T00:00:00Z", "Information", "event", RID,
                                   RUN, "Succeeded", "", details]]}]}


@pytest.mark.parametrize("details", [{"ticket": "CHG-1"}, '{"ticket":"CHG-1"}'])
def test_actual_log_dynamic_shapes_and_scope_bound_kql(details):
    reader = LogsReader(Mock(), SID, SCOPE)
    response = Mock(status_code=200)
    response.json.return_value = log_response(details)
    with patch("armbackup.monitoring.requests.post", return_value=response) as post:
        result = reader.query(days=1, search="a'b")
    assert result["logs"][0]["ticket"] == "CHG-1"
    assert result["source"] == "log-analytics"
    assert SCOPE in post.call_args.kwargs["json"]["query"]
    assert "a\\'b" in result["query"]
    assert post.call_args.kwargs["allow_redirects"] is False


@pytest.mark.parametrize("details", ["not-json", [], 7])
def test_invalid_dynamic_fields_fail_instead_of_fabricating_log_success(details):
    response = Mock(status_code=200)
    response.json.return_value = log_response(details)
    with patch("armbackup.monitoring.requests.post", return_value=response):
        with pytest.raises(BackupError):
            LogsReader(Mock(), SID, SCOPE).query()


def test_log_partial_error_and_403_are_not_empty_success():
    reader = LogsReader(Mock(), SID, SCOPE)
    partial = Mock(status_code=200)
    partial.json.return_value = {"error": {"code": "PartialError"}, **log_response({})}
    with patch("armbackup.monitoring.requests.post", return_value=partial):
        with pytest.raises(BackupError, match="partial"):
            reader.query()
    denied = Mock(status_code=403)
    denied.json.return_value = {"error": {"code": "InsufficientAccessError"}}
    with patch("armbackup.monitoring.requests.post", return_value=denied):
        with pytest.raises(BackupError, match="403"):
            reader.query()
    assert kql_literal("a'b\n") == "'a\\'b\\n'"


def test_activity_uses_only_latest_successful_write_or_delete():
    arm = Mock()
    arm.pages.return_value = [
        {"resourceId": RID, "operationName": {"value": "x/write"}, "status": {"value": "Succeeded"},
         "eventTimestamp": "2026-10-31T01:00:00Z", "caller": "pipeline"},
        {"resourceId": RID, "operationName": {"value": "x/write"}, "status": {"value": "Failed"},
         "eventTimestamp": "2026-10-31T02:00:00Z", "caller": "failed-caller"},
        {"resourceId": RID, "operationName": {"value": "x/delete"}, "status": {"value": "Succeeded"},
         "eventTimestamp": "2026-10-31T03:00:00Z", "caller": "operator"},
    ]
    result = activity_changes(arm, SID, GROUP)
    assert result[RID.lower()]["caller"] == "operator"
    assert result[RID.lower()]["source"] == "Azure Activity Log"
    assert GROUP in arm.pages.call_args.args[0]


def test_noisy_group_activity_falls_back_to_tracked_root_resources(console):
    other_id = expand_subscription(console)
    lb_id = f"/subscriptions/{SID}/resourceGroups/rg-existing-service/providers/Microsoft.Network/loadBalancers/lb-1"
    pool_id = lb_id + "/backendAddressPools/pool-1"
    noisy = {
        "resourceId": f"/subscriptions/{SID}/resourceGroups/rg-existing-service/providers/Microsoft.Network/virtualHubs/vhub-1",
        "operationName": {"value": "Microsoft.Network/virtualHubs/effectiveRoutes/action"},
        "status": {"value": "Succeeded"},
        "eventTimestamp": "2026-11-15T04:00:00Z",
        "caller": "agent",
    }
    child_write = {
        "resourceId": other_id + "/securityRules/https",
        "operationName": {"value": "Microsoft.Network/networkSecurityGroups/securityRules/write"},
        "status": {"value": "Succeeded"},
        "eventTimestamp": "2026-11-15T03:00:00Z",
        "caller": "netops@contoso.com",
    }
    calls = []
    original = console.arm.pages

    def pages(path, api):
        if "Microsoft.Insights/eventtypes/" in path:
            calls.append(path)
            if "resourceGroupName+eq+%27rg-existing-service%27" in path:
                for _ in range(2005):
                    yield noisy
                return
            if "resourceUri+eq+" in path and "nsg-existing" in path:
                assert "status+eq+%27Succeeded%27" in path
                yield child_write
                return
            if "resourceUri+eq+" in path and "lb-1" in path:
                return
        yield from original(path, api)

    console.arm.pages = pages
    direct = activity_changes(
        console.arm, SID, "rg-existing-service", resource_ids=[other_id, lb_id, pool_id], workers=2,
    )
    assert resource_actor(direct, other_id, NSG)["caller"] == "netops@contoso.com"
    assert sum("lb-1" in path for path in calls) == 1
    assert not any("pool-1" in path for path in calls)

    state = console.state()
    assert state["activityStatus"] == "Available"
    assert not any("Activity Log" in warning for warning in state["warnings"])
    assert state["current"][other_id.lower()]["actor"]["caller"] == "netops@contoso.com"

    with pytest.raises(BackupError, match="2,000-event limit"):
        activity_changes(console.arm, SID, "rg-existing-service")


def test_background_restore_job_runs_without_client_overlays_active_operations_and_persists_across_sessions(live_url):
    url, server = live_url
    console = server.console
    headers = {"X-Console-Token": server.session_token}
    # Publish an initial cached StateView (where activeOperations is [])
    console.initial_state(fresh=True)

    # Drift live NSG and review a restore plan
    drift(console)
    reviewed = requests.post(url + "/api/restore/review", json={
        "resourceId": RID, "runId": RUN, "mode": "update", "targetName": "nsg-unit-clone",
        "ticket": "CHG-BG-001", "reason": "Verify background server execution without browser wait",
    }, headers=headers, timeout=5).json()

    # Gate the PUT inside ARM so we can observe the running job over /api/jobs and cached /api/state
    entered_put = threading.Event()
    release_put = threading.Event()
    original_req = console.arm.request

    def gated_request(method, path, api_version=None, body=None):
        if method == "PUT":
            entered_put.set()
            assert release_put.wait(timeout=10)
        return original_req(method, path, api_version, body)

    console.arm.request = gated_request
    try:
        submitted = requests.post(url + "/api/restore", json={
            "planId": reviewed["id"],
            "approvalSha256": reviewed["approvalSha256"],
            "confirmTarget": "nsg-unit",
        }, headers=headers, timeout=5)
        assert submitted.status_code == 202
        job_id = submitted.json()["id"]
        assert entered_put.wait(timeout=10)

        # Cached /api/state and /api/jobs both surface the live running operation and step progress!
        cached_state = requests.get(url + "/api/state", headers=headers, timeout=5).json()
        assert [op["id"] for op in cached_state["activeOperations"]] == [job_id]
        summary = requests.get(url + "/api/jobs", headers=headers, timeout=5).json()
        assert [op["id"] for op in summary["activeOperations"]] == [job_id]
        active_job = summary["activeOperations"][0]
        assert active_job["phase"] == "applying"
        assert active_job["steps"][0]["status"] == "applying"

        # Even in snapshot_only (hosted) mode, stored_state overlays live activeOperations
        console.snapshot_only = True
        try:
            hosted_state = console.stored_state()
            assert [op["id"] for op in hosted_state["activeOperations"]] == [job_id]
        finally:
            console.snapshot_only = False
    finally:
        release_put.set()

    # Wait for server background completion with NO client polling /api/jobs/{id}
    wait_for(lambda: not console.operation_running(), "background restore did not finish")
    console.arm.request = original_req

    # After client "reopens", /api/jobs and archive-backed console.job(id) return the completed result
    post_summary = requests.get(url + "/api/jobs", headers=headers, timeout=5).json()
    assert post_summary["activeOperations"] == []
    assert post_summary["recentOperations"][0]["id"] == job_id
    assert post_summary["recentOperations"][0]["status"] == "Succeeded"

    # Simulate a restarted server session (clear in-memory self.jobs) and verify archive fallback on /api/jobs/{id}
    with console.jobs_lock:
        console.jobs.clear()
        console.futures.clear()
    reloaded_job = requests.get(f"{url}/api/jobs/{job_id}", headers=headers, timeout=5).json()
    assert reloaded_job["id"] == job_id
    assert reloaded_job["status"] == "Succeeded"
    assert reloaded_job["steps"][0]["status"] == "succeeded"



def test_noisy_tracked_resource_still_reports_activity_limit():
    arm = Mock()
    noisy = {
        "resourceId": RID, "operationName": {"value": "Microsoft.Network/applicationGateways/backendhealth/action"},
        "status": {"value": "Succeeded"}, "eventTimestamp": "2026-11-15T04:00:00Z", "caller": "probe",
    }
    arm.pages.side_effect = lambda path, api: iter([noisy] * 2001)
    with pytest.raises(BackupError, match="2,000-event limit"):
        activity_changes(arm, SID, GROUP, resource_ids=[RID])


def test_parent_attribution_includes_known_child_writes_not_siblings_or_dependencies():
    child = RID.lower() + "/securityrules/https"
    actors = {
        RID.lower(): {"at": "2026-10-31T01:00:00Z", "caller": "parent"},
        child: {"at": "2026-10-31T02:00:00Z", "caller": "rule-operator"},
        RID.lower() + "-other/securityrules/https": {"at": "2026-10-31T03:00:00Z", "caller": "sibling"},
        RID.lower() + "/providers/microsoft.insights/diagnosticsettings/a": {
            "at": "2026-10-31T04:00:00Z", "caller": "uncompared-setting",
        },
    }
    assert resource_actor(actors, RID, NSG)["caller"] == "rule-operator"
    assert resource_actor(actors, RID, ROUTES)["caller"] == "parent"


def test_comparison_named_paths_missing_null_readonly_and_limits():
    left = {"properties": {"securityRules": [{"name": "b", "value": 2}, {"name": "a", "value": 1}]}}
    right = {"properties": {"securityRules": [{"name": "a", "value": 3}, {"name": "b", "value": 2}]}}
    diff, truncated = differences(left, right)
    assert diff[0]["path"] == "properties.securityRules[a].value"
    assert not truncated
    assert differences({}, {"value": None})[0][0]["beforePresent"] is False
    assert differences([1, 2], [2, 1])[0]
    assert differences({str(i): i for i in range(10)}, {}, limit=2)[1]
    raw = nsg()
    assert "provisioningState" not in configuration(raw, NSG)["properties"]
    current = {"status": "present", "apiVersion": "2024-05-01", "raw": raw}
    snapshot = {"captureApiVersion": "2024-05-01", "raw": raw}
    assert compare(snapshot, current, NSG, complete=True)["status"] == "same"
    assert compare(snapshot, current, NSG, complete=False)["status"] == "unknown"


def test_an_added_named_entry_does_not_make_the_other_entries_look_changed():
    def gateway(*names, port=80):
        return {"properties": {"httpListeners": [{"name": name, "properties": {"port": port}} for name in names]}}

    diff, _ = differences(gateway("admin", "api", "www"), gateway("api", "www"))
    assert [(item["path"], item["afterPresent"]) for item in diff] == [("properties.httpListeners[admin]", False)]
    assert [item["path"] for item in differences(gateway("API"), gateway("api", port=81))[0]] == [
        "properties.httpListeners[api].name", "properties.httpListeners[api].properties.port"]
    # Entries without a unique name can only be compared by position.
    assert [item["path"] for item in differences(gateway("a", "a"), gateway("a", "a", port=81))[0]] == [
        "properties.httpListeners[0].properties.port", "properties.httpListeners[1].properties.port"]

def test_projection_is_independent_of_the_immutable_source_snapshot():
    raw = nsg()
    raw["properties"]["securityRules"][0]["properties"]["sourcePortRanges"] = []
    before = copy.deepcopy(raw)
    projected = project_body(raw, NSG)
    projected["tags"]["reviewRevision"] = "new"
    projected["properties"]["securityRules"][0]["properties"]["sourcePortRanges"].append("443")
    assert raw == before


def test_console_config_allows_korean_display_labels_but_requires_reviewed_apis(tmp_path, config_data):
    config_data.update({"subscriptions": [SID], "resource_groups": [GROUP], "collections": {},
                        "api_versions": {NSG: "2024-05-01", ROUTES: "2024-05-01", VNET: "2024-05-01"}})
    config_data["logging"].update({
        "workspace_resource_id": SCOPE + "/providers/Microsoft.OperationalInsights/workspaces/law",
        "dcr_resource_id": SCOPE + "/providers/Microsoft.Insights/dataCollectionRules/dcr",
    })
    capture_path = tmp_path / "capture.json"
    capture_path.write_bytes(encode_json(config_data))
    console_path = tmp_path / "console.json"
    raw = {"capture_config": "capture.json", "workspace_name": "운영 검증 콘솔",
           "subscription_name": "고객 구독", "workspace_guid": SID}
    console_path.write_bytes(encode_json(raw))
    loaded = ConsoleConfig.load(console_path)
    assert loaded.workspace_name == "운영 검증 콘솔"
    assert loaded.inventory_scope == "subscription"
    assert loaded.scope == f"/subscriptions/{SID}"
    assert loaded.storage_scope == SCOPE
    assert loaded.confirmation == SID
    no_log_capture = {k: v for k, v in config_data.items() if k != "logging"}
    capture_path.write_bytes(encode_json(no_log_capture))
    console_path.write_bytes(encode_json({k: v for k, v in raw.items() if k != "workspace_guid"}))
    loaded_without_log = ConsoleConfig.load(console_path)
    assert not loaded_without_log.capture.logging_enabled and loaded_without_log.workspace_guid == ""
    with pytest.raises(BackupError, match="Log Analytics"):
        LogsReader(Mock(), "", loaded_without_log.scope).query()
    capture_path.write_bytes(encode_json(config_data))
    console_path.write_bytes(encode_json(raw))
    config_data["api_versions"].pop(VNET)
    capture_path.write_bytes(encode_json(config_data))
    with pytest.raises(BackupError, match="explicit API"):
        ConsoleConfig.load(console_path)


def test_history_api_reads_archived_shapes_without_current_arm_mutation(console):
    drift(console)
    later = "20261101T050000Z-001122334455"
    Backup(console.config.capture, console.arm, console.archive, console.events_factory("unit")).run(
        later, inventory=[Resource(RID, NSG, SID, GROUP)],
    )
    before = len(writes(console))
    data = console.change_history()
    change = next(item for item in data["records"] if item["kind"] == "changed")
    assert change["beforeRunId"] == RUN
    assert change["afterRunId"] == later
    detail = console.change_detail(RUN, later, RID)
    assert detail["comparison"]["diffs"][0]["after"] == "8443"
    assert len(writes(console)) == before
    with pytest.raises(BackupError, match="outside"):
        console.change_detail(RUN, later, RID.replace(GROUP, GROUP + "-other"))


def test_history_session_endpoints_preserve_scope_and_source_integrity(live_url):
    url, server = live_url
    assert requests.get(url + "/api/history", timeout=5).status_code == 403
    headers = {"X-Console-Token": server.session_token}
    response = requests.get(url + "/api/history", headers=headers, timeout=5)
    assert response.status_code == 200
    assert response.json()["timestampMeaning"] == "later-backup-observation-not-operation-time"
    assert response.json()["records"][0]["kind"] == "baseline"
    detail = requests.get(url + "/api/history/detail", params={
        "afterRunId": RUN, "resourceId": RID,
    }, headers=headers, timeout=5)
    assert detail.status_code == 200
    assert detail.json()["comparison"]["diffs"] == []


def test_broken_law_dcr_dce_never_stops_console_startup_collection_or_backup(tmp_path, config_data, console, monkeypatch):
    config_data.update({
        "subscriptions": [SID], "resource_groups": [GROUP], "collections": {},
        "api_versions": {NSG: "2024-05-01", ROUTES: "2024-05-01", VNET: "2024-05-01"},
    })
    # Placeholder / wrong-subscription logging section must degrade instead of blocking startup.
    config_data["logging"].update({
        "workspace_resource_id": "/subscriptions/00000000-0000-0000-0000-000000000002/resourceGroups/rg-armbackup-storage/providers/Microsoft.OperationalInsights/workspaces/law",
        "dcr_resource_id": "/subscriptions/00000000-0000-0000-0000-000000000002/resourceGroups/rg-armbackup-storage/providers/Microsoft.Insights/dataCollectionRules/dcr",
    })
    capture_path = tmp_path / "capture.json"
    capture_path.write_bytes(encode_json(config_data))
    console_path = tmp_path / "console.json"
    console_path.write_bytes(encode_json({
        "capture_config": "capture.json", "workspace_name": "운영 검증 콘솔",
        "subscription_name": "고객 구독", "workspace_guid": SID,
    }))
    degraded = ConsoleConfig.load(console_path)
    assert not degraded.capture.logging_enabled
    assert "Logging resources must be inside" in degraded.logging_warning

    # Partial/broken ARMBACKUP_LOG_* env vars also degrade gracefully without stopping ConsoleConfig.load.
    monkeypatch.setenv("ARMBACKUP_LOG_ENDPOINT", "not-an-https-url")
    env_degraded = ConsoleConfig.load(console_path)
    assert not env_degraded.capture.logging_enabled
    assert env_degraded.logging_warning
    monkeypatch.delenv("ARMBACKUP_LOG_ENDPOINT")

    # Malformed bracketed/port URLs that raise ValueError in urlsplit must also degrade cleanly.
    monkeypatch.setenv("ARMBACKUP_LOG_ENDPOINT", "https://[invalid-url")
    malformed_url = ConsoleConfig.load(console_path)
    assert not malformed_url.capture.logging_enabled
    assert malformed_url.logging_warning
    monkeypatch.setenv("ARMBACKUP_LOG_ENDPOINT", "https://dce.ingest.monitor.azure.com:badport")
    malformed_port = ConsoleConfig.load(console_path)
    assert not malformed_port.capture.logging_enabled
    assert malformed_port.logging_warning
    monkeypatch.delenv("ARMBACKUP_LOG_ENDPOINT")

    # Runtime 403/404 on DCR/LAW verification and upload failure on DCE never stop state collection or backup.
    console.arm.denied.add(console.config.capture.dcr_id.lower())
    console.verify_connection()
    assert console.logging_healthy is False
    assert console.logging_warning
    state = console.state()
    assert state["workspace"]["loggingEnabled"] is False
    assert state["workspace"]["loggingWarning"]
    assert any("Log Analytics:" in item for item in state["warnings"])

    with patch("armbackup.events.LogsIngestionClient") as factory:
        factory.return_value.upload.side_effect = HttpResponseError("dce unreachable")
        console.events_factory = lambda run_id: make_events(
            console.config.capture, Mock(), run_id, on_warning=console._record_logging_warning,
        )
        result = console.backup(
            {"id": "backup-log-down", "ticket": "CHG-LOG-DOWN"},
            {"label": "logging-down", "policy": {"scopeIds": ["resource-group"], "types": [NSG], "tags": []}},
        )
        assert result["status"] == "Captured"
        complete = read_pack_header(console.archive, pack_blob_name(result["runId"]))["complete"]
        assert complete["logsIngestion"] == "Degraded"


def test_appservice_site_packages_and_portal_env_quirks(tmp_path, console, monkeypatch):
    import sys

    from armbackup import ensure_appservice_site_packages

    fake_sp = tmp_path / "antenv" / "lib" / "python3.12" / "site-packages"
    fake_sp.mkdir(parents=True)
    before = list(sys.path)
    try:
        added = ensure_appservice_site_packages({"APP_PATH": str(tmp_path)}, version_info=(3, 12))
        assert added == [str(fake_sp)]
        assert str(fake_sp) in sys.path
        assert ensure_appservice_site_packages({"APP_PATH": str(tmp_path)}, version_info=(3, 12)) == []
    finally:
        sys.path[:] = before

    # Portal copy-paste quirks: surrounding whitespace, quotes, or full KEY=VALUE paste.
    hashed = hash_password("StrongPassword!123")
    loaded = load_auth({
        "ARMBACKUP_AUTH_MODE": ' "password" ',
        "ARMBACKUP_AUTH_USERNAME": "  ops.admin \n",
        "ARMBACKUP_AUTH_PASSWORD_HASH": f'  "ARMBACKUP_AUTH_PASSWORD_HASH={hashed}"  ',
    })
    assert loaded.password is not None
    assert loaded.password.login("ops.admin", "StrongPassword!123", "203.0.113.10")

    # Mixed-case WEBSITE_HOSTNAME and :443 Host header on hosted App Service.
    console.config = replace(console.config, archive_mode="blob")
    server = ConsoleServer(
        ("127.0.0.1", 0), console,
        hosted_host="App-Az01-Stg.KoreaCentral-01.azurewebsites.net",
        password_auth=loaded.password,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        resp = requests.get(
            f"http://127.0.0.1:{server.server_port}/login",
            headers={"Host": "App-Az01-Stg.KoreaCentral-01.azurewebsites.net:443"},
            timeout=5,
        )
        assert resp.status_code == 200
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_shared_appservice_env_config_keyvault_grace_and_container_autocreate():
    import io
    import tempfile
    from pathlib import Path

    from azure.core.exceptions import ResourceNotFoundError
    from conftest import ROOT

    from armbackup.archive import BlobArchive
    from armbackup.webui import ConsoleHandler

    env_cfg = ConsoleConfig.from_environment({
        "WEBSITE_SITE_NAME": "app-az01-stg-cloudwiz-msp-configvault-01",
        "ARMBACKUP_WORKSPACE_NAME": "KT",
        "ARMBACKUP_SUBSCRIPTION_ID": "85917d52-02ad-493b-a2f7-d6180b0750aa",
        "ARMBACKUP_SUBSCRIPTION_NAME": "sub-az01-og084902-stg-cloudwiz",
        "ARMBACKUP_STORAGE_ACCOUNT": "staz01stgcloudwizmsp01",
        "ARMBACKUP_STORAGE_RESOURCE_GROUP": "rg-az01-og084902-stg-cloudwiz-msp-common-01",
        "ARMBACKUP_STORAGE_CONTAINER": "az01-stg-cloudwiz-msp-configvault-01-backups",
        "ARMBACKUP_STORAGE_PREFIX": "armbackup",
    })
    assert env_cfg.subscription == "85917d52-02ad-493b-a2f7-d6180b0750aa"
    assert env_cfg.storage_scope == (
        "/subscriptions/85917d52-02ad-493b-a2f7-d6180b0750aa"
        "/resourceGroups/rg-az01-og084902-stg-cloudwiz-msp-common-01"
    )
    assert env_cfg.capture.storage_url == "https://staz01stgcloudwizmsp01.blob.core.windows.net"
    assert env_cfg.capture.container == "az01-stg-cloudwiz-msp-configvault-01-backups"
    with pytest.raises(BackupError, match="managed_identity"):
        ConsoleConfig.from_environment({
            "WEBSITE_SITE_NAME": "app-kt",
            "ARMBACKUP_SUBSCRIPTION_ID": SID,
            "ARMBACKUP_STORAGE_ACCOUNT": "staz01stgcloudwizmsp01",
            "ARMBACKUP_STORAGE_RESOURCE_GROUP": "rg-common",
            "ARMBACKUP_CREDENTIAL_MODE": "cli",
        })

    # Key Vault plain secret hashing + pre-RBAC unresolved Key Vault reference grace mode.
    resolved_auth = load_auth({
        "ARMBACKUP_AUTH_MODE": "password",
        "ARMBACKUP_AUTH_USERNAME": "admin",
        "ARMBACKUP_ADMIN_PASSWORD": "GeneratedKvPassword24Chars",
    })
    assert resolved_auth.password is not None
    assert resolved_auth.password.login("admin", "GeneratedKvPassword24Chars", "10.0.0.5")

    grace_auth = load_auth({
        "ARMBACKUP_AUTH_MODE": "password",
        "ARMBACKUP_AUTH_USERNAME": "admin",
        "ARMBACKUP_ADMIN_PASSWORD": "@Microsoft.KeyVault(SecretUri=https://kv-az01-stg-cloudwiz-msp.vault.azure.net/secrets/app-admin-password)",
    }, allow_unresolved_keyvault=True)
    assert grace_auth.password is not None and grace_auth.password.unresolved_keyvault is True
    stub_console = LiveConsole(env_cfg, LabArm(), Mock(), lambda _: MemoryEvents(), Mock(spec=LogsReader))
    try:
        with (
            patch.object(ConsoleServer, "server_bind", lambda self: None),
            patch.object(ConsoleServer, "server_activate", lambda self: None),
        ):
            server = ConsoleServer(
                ("127.0.0.1", 0), stub_console,
                hosted_host="app-az01-stg-cloudwiz-msp-configvault-01.azurewebsites.net",
                password_auth=grace_auth.password,
            )

            def dispatch(raw_request: bytes) -> tuple[int, dict[str, object]]:
                rfile = io.BytesIO(raw_request)
                chunks: list[bytes] = []
                sock = Mock()
                sock.makefile.return_value = rfile
                sock.sendall.side_effect = chunks.append
                ConsoleHandler(sock, ("10.0.0.5", 50000), server)
                head, body = b"".join(chunks).split(b"\r\n\r\n", 1)
                status = int(head.splitlines()[0].split()[1])
                return status, json.loads(body.decode("utf-8"))

            status_h, health_doc = dispatch(
                b"GET /health HTTP/1.1\r\nHost: app-az01-stg-cloudwiz-msp-configvault-01.azurewebsites.net\r\n\r\n"
            )
            assert status_h == 200 and health_doc["keyVaultResolved"] is False

            login_body = b'{"username":"admin","password":"any-password"}'
            status_l, login_doc = dispatch(
                b"POST /api/login HTTP/1.1\r\n"
                b"Host: app-az01-stg-cloudwiz-msp-configvault-01.azurewebsites.net\r\n"
                b"Origin: https://app-az01-stg-cloudwiz-msp-configvault-01.azurewebsites.net\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(login_body)}\r\n\r\n".encode()
                + login_body
            )
            assert status_l == 503 and login_doc["code"] == "keyvault_unresolved"
    finally:
        stub_console.close()

    # Deferred Blob preflight + Startup Storage bootstrap (container auto-create + bootstrap.json + seed upload + 403 deferral).
    with (
        patch("armbackup.archive.private_storage_check"),
        patch("armbackup.archive.ContainerClient") as client_cls,
        tempfile.TemporaryDirectory(dir=ROOT) as tmp_seed_root,
    ):
        seed_path = Path(tmp_seed_root) / "storage_seed"
        (seed_path / "custom").mkdir(parents=True)
        (seed_path / "custom" / "readme.json").write_bytes(b'{"seeded":true}')

        client = client_cls.return_value
        denied = HttpResponseError("AuthorizationPermissionMismatch")
        denied.status_code = 403
        client.get_container_properties.side_effect = [denied, ResourceNotFoundError("ContainerNotFound")]
        client.list_blobs.return_value = []

        archive = BlobArchive(env_cfg.capture, Mock(), auto_create_container=True, defer_preflight=True)
        boot_console = LiveConsole(env_cfg, LabArm(), archive, lambda _: MemoryEvents(), Mock(spec=LogsReader))
        try:
            client.get_container_properties.assert_not_called()
            # Pre-RBAC 403 defers cleanly without crashing startup or poisoning _ready.
            assert boot_console.bootstrap_storage(seed_path) is False
            assert boot_console.storage_bootstrapped is False
            # Once Storage Blob Data Contributor propagates, startup/collector creates container & seeds blobs.
            assert boot_console.bootstrap_storage(seed_path) is True
            assert boot_console.storage_bootstrapped is True
            client.create_container.assert_called_once_with()
            uploaded_names = [call.args[0] for call in client.upload_blob.call_args_list]
            assert "armbackup/console/bootstrap.json" in uploaded_names
            assert "armbackup/custom/readme.json" in uploaded_names
        finally:
            boot_console.close()

    # Direct App Settings scrypt hash overrides any stale @Microsoft.KeyVault(...) setting without touching Key Vault.
    direct_hash = hash_password("TempTenChr")
    override_auth = load_auth({
        "ARMBACKUP_AUTH_MODE": "password",
        "ARMBACKUP_AUTH_USERNAME": "admin",
        "ARMBACKUP_AUTH_PASSWORD_HASH": direct_hash,
        "ARMBACKUP_ADMIN_PASSWORD": "@Microsoft.KeyVault(SecretUri=https://kv-az01-stg-cloudwiz-msp.vault.azure.net/secrets/app-admin-password)",
    })
    assert override_auth.password is not None and override_auth.password.unresolved_keyvault is False
    assert override_auth.password.login("admin", "TempTenChr", "10.0.0.5")

    # Managed Identity priority chain WITHOUT setting ARMBACKUP_MANAGED_IDENTITY_CLIENT_ID:
    # 1st priority = App Service attached User Assigned Managed Identity; 2nd priority = System Assigned Managed Identity.
    from armbackup.contracts import credential

    assert env_cfg.capture.require_user_assigned_identity is False
    uami_cid = "11111111-2222-3333-4444-555555555555"
    uami_res = (
        "/subscriptions/85917d52-02ad-493b-a2f7-d6180b0750aa"
        "/resourceGroups/rg-az01-og084902-stg-cloudwiz-msp-configvault-01"
        "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/umi-az01-stg-cloudwiz-msp-configvault-01"
    )
    appservice_env = {
        "WEBSITE_SITE_NAME": "app-az01-stg-cloudwiz-msp-configvault-01",
        "WEBSITE_RESOURCE_GROUP": "rg-az01-og084902-stg-cloudwiz-msp-configvault-01",
        "WEBSITE_OWNER_NAME": "85917d52-02ad-493b-a2f7-d6180b0750aa+koreacentralwebspace",
        "IDENTITY_ENDPOINT": "http://127.0.0.1:41234/msi/token",
        "IDENTITY_HEADER": "local-header-secret",
    }

    # Case 1a: Both UserAssigned (arbitrary custom name) & SystemAssigned enabled, NO env client_id -> picks UAMI first.
    def fake_get_site_uami(url: str, *, params: dict[str, str] | None = None, **_: object) -> Mock:
        resp = Mock()
        if url.endswith("/msi/token") and not (params or {}).get("mi_res_id"):
            resp.status_code = 200
            resp.json.return_value = {"access_token": "sys-tok"}
        elif "/providers/Microsoft.Web/sites/" in url:
            resp.status_code = 200
            resp.json.return_value = {
                "identity": {
                    "type": "SystemAssigned,UserAssigned",
                    "userAssignedIdentities": {
                        "/subscriptions/85917d52-02ad-493b-a2f7-d6180b0750aa/resourceGroups/rg-custom/providers/Microsoft.ManagedIdentity/userAssignedIdentities/mi-custom": {
                            "clientId": uami_cid,
                        }
                    },
                }
            }
        else:
            resp.status_code = 400
            resp.json.return_value = {}
        return resp

    with patch("armbackup.contracts.requests.get", side_effect=fake_get_site_uami), patch(
        "azure.identity.ManagedIdentityCredential"
    ) as mi_cls:
        mi_cls.return_value.get_token.return_value = "uami-token"
        chain_cred = credential("managed_identity", environ=appservice_env)
        assert chain_cred.get_token("https://management.azure.com/.default") == "uami-token"
        mi_cls.assert_called_once_with(client_id=uami_cid)

    # Case 1b: SystemAssigned disabled (400), NO env client_id -> local mi_res_id probe finds attached UAMI.
    def fake_get_local_probe(url: str, *, params: dict[str, str] | None = None, **_: object) -> Mock:
        resp = Mock()
        if url.endswith("/msi/token") and (params or {}).get("mi_res_id") == uami_res:
            resp.status_code = 200
            resp.json.return_value = {"access_token": "uami-probe-tok"}
        else:
            resp.status_code = 400
            resp.json.return_value = {}
        return resp

    with patch("armbackup.contracts.requests.get", side_effect=fake_get_local_probe), patch(
        "azure.identity.ManagedIdentityCredential"
    ) as mi_cls:
        mi_cls.return_value.get_token.return_value = "uami-probe-token"
        chain_cred = credential("managed_identity", environ=appservice_env)
        assert chain_cred.get_token("https://management.azure.com/.default") == "uami-probe-token"
        mi_cls.assert_called_once_with(identity_config={"resource_id": uami_res})

    # Case 2: No User Assigned Managed Identity attached -> falls back to System Assigned Managed Identity.
    def fake_get_only_system(url: str, *, params: dict[str, str] | None = None, **_: object) -> Mock:
        resp = Mock()
        if url.endswith("/msi/token") and not (params or {}).get("mi_res_id"):
            resp.status_code = 200
            resp.json.return_value = {"access_token": "sys-tok"}
        else:
            resp.status_code = 403
            resp.json.return_value = {}
        return resp

    with patch("armbackup.contracts.requests.get", side_effect=fake_get_only_system), patch(
        "azure.identity.ManagedIdentityCredential"
    ) as mi_cls:
        mi_cls.return_value.get_token.return_value = "system-token"
        chain_cred = credential("managed_identity", environ=appservice_env)
        assert chain_cred.get_token("https://management.azure.com/.default") == "system-token"
        mi_cls.assert_called_once_with()

    # Shared KT deployment kit metadata check (4 shared resources, Disabled-first App Service -> Enabled with 211.47.20.25/26, Disabled-only Storage, Key Vault secret disabled, SystemAssigned disabled + UAMI umi-* default).
    kit_cfg = json.loads(Path(ROOT / "infra" / "appservice" / "deploy.config.example.json").read_text(encoding="utf-8"))
    assert kit_cfg["subscriptionId"] == "85917d52-02ad-493b-a2f7-d6180b0750aa"
    assert kit_cfg["storageAccount"].endswith("/staz01stgcloudwizmsp01")
    assert kit_cfg["appServicePlan"].endswith("/asp-az01-stg-cloudwiz-msp-web-01")
    assert kit_cfg["logAnalyticsWorkspace"].endswith("/law-az01-stg-cloudwiz-msp")
    assert kit_cfg["webAppPublicNetworkAccess"] == "Enabled"
    assert kit_cfg["allowedIpCidrs"] == ["211.47.20.25/32", "211.47.20.26/32"]
    assert kit_cfg["managedIdentityName"] == "umi-az01-stg-cloudwiz-msp-configvault-01"
    assert kit_cfg["existingManagedIdentityId"] == ""
    assert kit_cfg["useKeyVaultSecret"] is False
    assert kit_cfg["adminUsername"] == "admin"
    assert kit_cfg["adminPasswordHash"].startswith("scrypt:")
    compiled_arm = json.loads(Path(ROOT / "infra" / "appservice" / "azuredeploy.json").read_text(encoding="utf-8"))
    assert "webAppName" in compiled_arm["parameters"]
    assert "existingManagedIdentityId" in compiled_arm["parameters"]
    assert compiled_arm["parameters"]["webAppPublicNetworkAccess"]["defaultValue"] == "Disabled"
    assert compiled_arm["parameters"]["useKeyVaultSecret"]["defaultValue"] is False
    assert compiled_arm["parameters"]["adminPasswordHash"]["defaultValue"].startswith("scrypt:")
    webapp_res = next(r for r in compiled_arm["resources"] if r.get("type") == "Microsoft.Web/sites")
    assert webapp_res["identity"]["type"] == "UserAssigned"
    storage_res = next(r for r in compiled_arm["resources"] if r.get("type") == "Microsoft.Storage/storageAccounts")
    assert storage_res["properties"]["publicNetworkAccess"] == "Disabled"
    assert storage_res["properties"]["networkAcls"]["defaultAction"] == "Deny"


def test_cached_state_view_reuses_pointer_etag_dedupes_collection_and_compresses_http(live_url):
    url, server = live_url
    console = server.console
    console.snapshot_only = True
    console.verify_connection = Mock()
    inventory_spy = Mock(wraps=console.inventory)
    console.inventory = inventory_spy
    try:
        collected = collect_once(console)
        # collect_state() reuses state() inventory & observations for relations instead of re-querying ARM
        assert inventory_spy.call_count == 1
        snap = collected["runs"][0]["snapshots"][0]
        assert "properties" not in snap["raw"]
        assert snap["raw"]["tags"]["customer"] == "alpha"
        assert snap["configSha256"]
        assert snap["prevDiff"]["kind"] == "baseline"
        assert "properties" in collected["current"][RID.lower()]["raw"]

        read_paths: list[str] = []
        orig_read_pointer = console.archive.read_pointer

        def tracked_read_pointer(name: str):
            read_paths.append(name)
            return orig_read_pointer(name)

        console.archive.read_pointer = tracked_read_pointer
        first_read = console.stored_state()
        # First read resolves object directly from in-memory StateRefresher cache without downloading objects/<sha>.json
        assert not any("/objects/" in p for p in read_paths)
        assert first_read["runs"][0]["snapshots"][0]["comparison"]["status"] == "same"

        read_paths.clear()
        second_read = console.stored_state()
        # Second read with unchanged pointer ETag skips both marker and object reads
        assert not any("/complete/" in p or "/objects/" in p for p in read_paths)
        assert second_read["materializedView"]["contentSha256"] == first_read["materializedView"]["contentSha256"]

        headers = {"X-Console-Token": server.session_token, "Accept-Encoding": "gzip"}
        resp_gz = requests.get(url + "/api/state", headers=headers, timeout=5)
        assert resp_gz.status_code == 200
        assert resp_gz.headers.get("Content-Encoding") == "gzip"
        assert resp_gz.json()["resources"][0]["id"] == RID

        resp_plain = requests.get(
            url + "/api/state",
            headers={"X-Console-Token": server.session_token, "Accept-Encoding": "gzip;q=0"},
            timeout=5,
        )
        assert resp_plain.status_code == 200
        assert "Content-Encoding" not in resp_plain.headers
    finally:
        console.snapshot_only = False




