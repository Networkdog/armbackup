"""A restore or clone that stops halfway waits for the operator; nothing is rolled back or deleted on its own."""

import copy
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
import requests
from conftest import MemoryEvents
from test_console import GROUP, SID, expand_subscription
from test_resource_bundles import RUN2, BundleArm, capture, lb_resources, resource, review
from test_support import gateway

from armbackup.console import ConsoleConfig, LiveConsole
from armbackup.contracts import ArmHttpError, BackupError
from armbackup.local_archive import LocalArchive
from armbackup.monitoring import LogsReader
from armbackup.resource_profiles import AGW, NSG, PIP, PROFILE_APIS
from armbackup.webui import ConsoleServer


class Bench:
    """A subscription-scope console over a fake Azure that can reject writes the way a lock would."""

    def __init__(self, tmp_path, config):
        capture_config = replace(config, resource_groups=(GROUP,), collections={}, api_versions=PROFILE_APIS)
        self.settings = ConsoleConfig(capture_config, "Unit", "Unit", "unit-lab", SID, True, 2,
                                      "local", tmp_path / "archive", "lab")
        self.arm, self.archive = BundleArm(), LocalArchive(tmp_path / "archive")
        self.console = self.open()
        expand_subscription(self.console)
        self.settings = self.console.config
        self.blocked, self.policy = {}, set()
        accept = self.arm.request

        def request(method, path, api_version=None, body=None):
            if method == "PUT" and path.lower() in self.blocked:
                raise self.blocked[path.lower()]
            nat_pools = ((self.live(path) or {}).get("properties") or {}).get("inboundNatPools", [])
            result = accept(method, path, api_version, body)
            if method == "PUT" and path.lower().split("/")[-2] == "loadbalancers":
                # A real load balancer keeps NAT pools that a PUT leaves out and always returns the property.
                self.live(path)["properties"].setdefault("inboundNatPools", nat_pools)
            if method == "PUT" and path.lower() in self.policy:
                self.live(path)["tags"]["policy"] = "appended"
            return result

        self.arm.request = request

    def open(self):
        return LiveConsole(self.settings, self.arm, self.archive, lambda _: MemoryEvents(), Mock(spec=LogsReader))

    def restart(self):
        self.console.close()
        self.console = self.open()

    def block(self, resource_id, error=None):
        self.blocked[resource_id.lower()] = error or ArmHttpError(409, "ScopeLocked")

    def live(self, resource_id):
        return self.arm.resources.get(resource_id.lower())

    def writes(self):
        return [path.rsplit("/", 1)[1] for method, path, *_ in self.arm.calls if method == "PUT"]

    def nsgs(self, *names):
        """Back up NSGs, then change their tags so that restoring the backup really writes every one."""
        raws = [resource(NSG, name, {"securityRules": [], "flushConnection": False}) for name in names]
        capture(self.console, raws)
        for raw in raws:
            self.live(raw["id"])["tags"]["owner"] = "before-job"
        return [raw["id"] for raw in raws]

    def run(self, plan):
        self.arm.calls.clear()
        submitted = self.console.submit("bundle-restore", {
            "planId": plan["id"], "approvalSha256": plan["approvalSha256"], "confirmGroup": SID,
        })
        self.console.futures[submitted["id"]].result(timeout=10)
        return self.console.job(submitted["id"])

    def stop(self, ids, *, at, **extra):
        self.block(at)
        job = self.run(review(self.console, ids, RUN2, **extra))
        assert job["status"] == "Failed" and job["recoveryPending"] is True
        return job

    def pending(self):
        return self.console.pending_recoveries()["pending"]

    def choose(self, job, choice, **extra):
        return self.console.review_recovery({"jobId": job["id"], "choice": choice, **extra})


def states(items):
    return {item["name"]: item["state"] for item in items}


@pytest.fixture
def bench(tmp_path, config):
    bench = Bench(tmp_path, config)
    try:
        yield bench
    finally:
        bench.console.close()


def test_stopped_restore_is_not_rolled_back_and_waits_for_a_decision_across_restarts(bench):
    first, second = bench.nsgs("nsg-a", "nsg-b")
    job = bench.stop([first, second], at=second)
    assert bench.writes() == ["nsg-a"]
    assert "owner" not in bench.live(first)["tags"] and bench.live(second)["tags"]["owner"] == "before-job"
    for _ in range(2):
        [pending] = bench.pending()
        assert pending["jobId"] == job["id"] and pending["safetyRunId"] == job["safetyRunId"]
        assert states(pending["resources"]) == {"nsg-a": "applied", "nsg-b": "unchanged"}
        assert (pending["remaining"], pending["revertable"], pending["created"]) == (1, 1, 0)
        assert (pending["failure"]["name"], pending["failure"]["errorCode"]) == ("nsg-b", "ScopeLocked")
        bench.restart()
    entry = next(item for item in bench.console.state()["journal"] if item["id"] == job["id"])
    assert entry["decision"] == {"choice": "pending"}


def test_continue_reuses_the_approved_plan_and_skips_what_is_already_applied(bench):
    first, second = bench.nsgs("nsg-a", "nsg-b")
    job = bench.stop([first, second], at=second)
    bench.blocked.clear()
    result = bench.choose(job, "continue")
    assert states(result["resources"]) == {"nsg-a": "skip", "nsg-b": "apply"}
    # Same reading direction as an undo: the value about to be written first, the current value second.
    assert [(diff["path"], diff["beforePresent"], diff["after"]) for diff in result["resources"][1]["diffs"]] == [
        ("tags.owner", False, "before-job")]
    finished = bench.run(result["plan"])
    assert finished["status"] == "Succeeded" and bench.writes() == ["nsg-b"]
    assert finished["result"]["resourceIds"] == [first, second]
    assert "owner" not in bench.live(second)["tags"]
    assert bench.pending() == []
    decision = next(item for item in bench.console.state()["journal"] if item["id"] == job["id"])["decision"]
    assert (decision["choice"], decision["operationId"]) == ("continue", finished["id"])


def test_undo_writes_back_only_what_the_job_changed(bench):
    first, second = bench.nsgs("nsg-a", "nsg-b")
    before = copy.deepcopy(bench.live(first)["tags"])
    job = bench.stop([first, second], at=second)
    result = bench.choose(job, "undo")
    assert states(result["resources"]) == {"nsg-a": "revert", "nsg-b": "unchanged"}
    assert [(diff["path"], diff["before"], diff["afterPresent"]) for diff in result["resources"][0]["diffs"]] == [
        ("tags.owner", "before-job", False)]
    finished = bench.run(result["plan"])
    assert finished["status"] == "Succeeded" and bench.writes() == ["nsg-a"]
    assert bench.live(first)["tags"] == before
    assert finished["safetyRunId"] != job["safetyRunId"]
    assert bench.pending() == []


def test_undo_after_a_failed_verification_restores_a_load_balancer_with_its_pools(bench):
    lb, pool = lb_resources()
    lb["properties"]["inboundNatPools"] = [{"name": "ssh", "properties": {
        "protocol": "Tcp", "frontendPortRangeStart": 50000, "frontendPortRangeEnd": 50099, "backendPort": 22}}]
    nsg = resource(NSG, "nsg-z", {"securityRules": [], "flushConnection": False})
    capture(bench.console, [lb, pool, nsg])
    address = {"name": "server", "properties": {"ipAddress": "10.1.0.99"}}
    for target in (bench.live(pool["id"]), bench.live(lb["id"])["properties"]["backendAddressPools"][0]):
        target["properties"]["loadBalancerBackendAddresses"] = [copy.deepcopy(address)]
    bench.live(nsg["id"])["tags"]["owner"] = "before-job"
    bench.policy.add(nsg["id"].lower())
    job = bench.run(review(bench.console, [lb["id"], nsg["id"]], RUN2))
    assert job["status"] == "Failed" and job["phase"] == "verification"
    assert bench.live(pool["id"])["properties"]["loadBalancerBackendAddresses"][0]["properties"]["ipAddress"] == "10.1.0.4"
    assert states(bench.pending()[0]["resources"]) == {"load-balancer": "applied", "http": "applied", "nsg-z": "partial"}
    bench.policy.clear()
    result = bench.choose(job, "undo")
    assert states(result["resources"]) == {"load-balancer": "revert", "http": "revert", "nsg-z": "revert"}
    assert bench.run(result["plan"])["status"] == "Succeeded"
    assert bench.live(pool["id"])["properties"]["loadBalancerBackendAddresses"] == [address]
    assert bench.live(nsg["id"])["tags"]["owner"] == "before-job" and "policy" not in bench.live(nsg["id"])["tags"]


def test_undo_says_that_a_gateway_which_was_stopped_stays_on(bench):
    agw = resource(AGW, "agw", {**gateway()["properties"], "operationalState": "Stopped"})
    nsg = resource(NSG, "nsg-z", {"securityRules": [], "flushConnection": False})
    capture(bench.console, [agw, nsg])
    for raw in (agw, nsg):
        bench.live(raw["id"])["tags"]["owner"] = "before-job"
    job = bench.stop([agw["id"], nsg["id"]], at=nsg["id"])
    # Azure starts a stopped gateway when it is written to.
    bench.live(agw["id"])["properties"]["operationalState"] = "Running"
    reviewed = {item["name"]: item for item in bench.choose(job, "undo")["resources"]}
    assert reviewed["agw"]["state"] == "revert" and "중지되어 있었습니다" in reviewed["agw"]["note"]
    assert reviewed["nsg-z"]["note"] == ""


def test_undo_keeps_and_lists_resources_the_job_created(bench):
    pip = resource(PIP, "ip-new", {"publicIPAllocationMethod": "Static", "publicIPAddressVersion": "IPv4"})
    pip["sku"] = {"name": "Standard"}
    lb, pool = lb_resources()
    lb["sku"] = {"name": "Standard"}
    lb["properties"]["frontendIPConfigurations"] = [
        {"name": "public", "properties": {"publicIPAddress": {"id": pip["id"]}}}]
    capture(bench.console, [pip, lb, pool])
    del bench.arm.resources[pip["id"].lower()]
    bench.live(lb["id"])["properties"]["frontendIPConfigurations"] = []
    job = bench.stop([lb["id"]], at=pool["id"], includeRelated=True)
    [pending] = bench.pending()
    assert states(pending["resources"])["ip-new"] == "created" and pending["created"] == 1
    result = bench.choose(job, "undo")
    assert states(result["resources"])["ip-new"] == "created"
    bench.blocked.clear()
    finished = bench.run(result["plan"])
    assert finished["status"] == "Succeeded"
    assert [item["name"] for item in finished["result"]["recovery"]["created"]] == ["ip-new"]
    assert bench.live(pip["id"]) is not None
    assert bench.live(lb["id"])["properties"]["frontendIPConfigurations"] == []
    assert {method for method, *_ in bench.arm.calls} <= {"GET", "PUT", "POST"}


def test_changes_made_after_the_stop_are_never_overwritten_silently(bench):
    first, second = bench.nsgs("nsg-a", "nsg-b")
    job = bench.stop([first, second], at=second)
    bench.blocked.clear()
    bench.live(first)["tags"]["hotfix"] = "added-by-someone-else"
    asked = bench.choose(job, "undo")
    assert states(asked["resources"])["nsg-a"] == "changed" and asked["plan"] is None
    blocked = bench.choose(job, "continue")
    assert blocked["plan"] is None and "nsg-a" in blocked["reason"]
    assert states(blocked["resources"]) == {"nsg-a": "changed", "nsg-b": "apply"}
    plan = bench.choose(job, "undo", overwriteChanged=[first])["plan"]
    assert bench.run(plan)["status"] == "Succeeded"
    assert "hotfix" not in bench.live(first)["tags"] and bench.live(first)["tags"]["owner"] == "before-job"


def test_failed_undo_can_be_retried_or_turned_back_into_the_original_restore(bench):
    first, second, third = bench.nsgs("nsg-a", "nsg-b", "nsg-c")
    job = bench.stop([first, second, third], at=third)
    bench.block(second)
    failed = bench.run(bench.choose(job, "undo")["plan"])
    assert failed["status"] == "Failed" and bench.writes() == ["nsg-a"]
    [pending] = bench.pending()
    assert (pending["jobId"], pending["choice"]) == (failed["id"], "undo")
    assert pending["sourceRunId"] == RUN2 and failed["sourceRunId"] != RUN2
    assert states(pending["resources"]) == {"nsg-a": "unchanged", "nsg-b": "applied", "nsg-c": "unchanged"}
    bench.blocked.clear()
    assert states(bench.choose(failed, "continue")["resources"]) == {
        "nsg-a": "apply", "nsg-b": "skip", "nsg-c": "apply"}
    retried = bench.run(bench.choose(failed, "undo")["plan"])
    assert retried["status"] == "Succeeded" and bench.writes() == ["nsg-b"]
    assert all(bench.live(rid)["tags"]["owner"] == "before-job" for rid in (first, second, third))
    assert bench.pending() == []


def test_stopped_clone_can_continue_but_has_nothing_to_undo(bench):
    first, second = bench.nsgs("nsg-a", "nsg-b")
    copies = [rid.replace("/nsg-", "/twin-nsg-") for rid in (first, second)]
    job = bench.stop([first, second], at=copies[1], mode="clone", clonePrefix="twin")
    assert [(item["remaining"], item["revertable"], item["created"]) for item in bench.pending()] == [(1, 0, 1)]
    undo = bench.choose(job, "undo")
    assert undo["plan"] is None and undo["reason"] and states(undo["resources"]) == {"twin-nsg-a": "created"}
    bench.blocked.clear()
    result = bench.choose(job, "continue")
    assert states(result["resources"]) == {"twin-nsg-a": "skip", "twin-nsg-b": "create"}
    assert bench.run(result["plan"])["status"] == "Succeeded"
    assert bench.writes() == ["twin-nsg-b"]


def test_replanning_after_a_stop_continues_the_same_chain(bench):
    first, second = bench.nsgs("nsg-a", "nsg-b")
    job = bench.stop([first, second], at=second)
    plan = review(bench.console, [first, second], RUN2, failureContext={"failedJobId": job["id"]})
    assert {action["name"]: action.get("noChange", False) for action in plan["actions"]} == {
        "nsg-a": True, "nsg-b": False}
    failed = bench.run(plan)
    assert failed["status"] == "Failed" and bench.writes() == []
    # The new job wrote nothing durable, yet undo still knows what the first job changed.
    [pending] = bench.pending()
    result = bench.choose({"id": pending["jobId"]}, "undo")
    assert states(result["resources"])["nsg-a"] == "revert"
    bench.blocked.clear()
    assert bench.run(result["plan"])["status"] == "Succeeded"
    assert bench.live(first)["tags"]["owner"] == "before-job"


def test_operation_cut_off_by_a_server_restart_is_offered_too(bench):
    class PowerLoss(BaseException):
        pass

    first, second = bench.nsgs("nsg-a", "nsg-b")
    bench.block(second, PowerLoss())
    plan = review(bench.console, [first, second], RUN2)
    job = {"id": "00000000-0000-4000-8000-000000000001", "writeAttempted": False}
    with pytest.raises(PowerLoss):
        bench.console.bundle_restore(job, {
            "planId": plan["id"], "approvalSha256": plan["approvalSha256"], "confirmGroup": SID})
    bench.restart()
    [pending] = bench.pending()
    assert pending["interrupted"] and set(states(pending["resources"]).values()) == {"unknown"}
    assert pending["mode"] == "update" and pending["sourceRunId"] == RUN2
    bench.blocked.clear()
    result = bench.choose(job, "undo")
    assert states(result["resources"]) == {"nsg-a": "revert", "nsg-b": "unchanged"}
    assert bench.run(result["plan"])["status"] == "Succeeded" and bench.writes() == ["nsg-a"]


def test_a_lock_that_another_server_process_still_holds_defers_the_decision(bench):
    first, second = bench.nsgs("nsg-a", "nsg-b")
    job = bench.stop([first, second], at=second)
    with LocalArchive(bench.archive.root).guard("capture"):
        assert [item["jobId"] for item in bench.pending()] == [job["id"]]
        for decide in (lambda: bench.choose(job, "continue"), lambda: bench.choose(job, "undo"),
                       lambda: bench.console.keep_recovery({"jobId": job["id"]})):
            with pytest.raises(BackupError, match="1분 뒤"):
                decide()
    assert bench.choose(job, "undo")["plan"]


def test_restart_during_an_undo_forgets_what_the_first_job_left_behind(bench):
    class PowerLoss(BaseException):
        pass

    first, second, third = bench.nsgs("nsg-a", "nsg-b", "nsg-c")
    job = bench.stop([first, second, third], at=third)
    plan = bench.choose(job, "undo")["plan"]
    bench.block(second, PowerLoss())
    follow = {"id": "00000000-0000-4000-8000-000000000002", "writeAttempted": False}
    with pytest.raises(PowerLoss):
        bench.console.bundle_restore(follow, {
            "planId": plan["id"], "approvalSha256": plan["approvalSha256"], "confirmGroup": SID})
    bench.restart()
    bench.blocked.clear()
    [pending] = bench.pending()
    assert (pending["jobId"], pending["choice"], pending["interrupted"]) == (follow["id"], "undo", True)
    assert set(states(pending["resources"]).values()) == {"unknown"}
    result = bench.choose(follow, "undo")
    assert states(result["resources"]) == {"nsg-a": "unchanged", "nsg-b": "revert", "nsg-c": "unchanged"}
    assert bench.run(result["plan"])["status"] == "Succeeded" and bench.writes() == ["nsg-b"]


def test_restart_between_a_load_balancer_and_its_pool_can_continue(bench):
    class PowerLoss(BaseException):
        pass

    lb, pool = lb_resources()
    capture(bench.console, [lb, pool])
    address = {"name": "server", "properties": {"ipAddress": "10.1.0.99"}}
    for target in (bench.live(pool["id"]), bench.live(lb["id"])["properties"]["backendAddressPools"][0]):
        target["properties"]["loadBalancerBackendAddresses"] = [copy.deepcopy(address)]
    bench.live(lb["id"])["tags"]["owner"] = "before-job"
    bench.block(pool["id"], PowerLoss())
    plan = review(bench.console, [lb["id"]], RUN2)
    job = {"id": "00000000-0000-4000-8000-000000000001", "writeAttempted": False}
    with pytest.raises(PowerLoss):
        bench.console.bundle_restore(job, {
            "planId": plan["id"], "approvalSha256": plan["approvalSha256"], "confirmGroup": SID})
    bench.restart()
    bench.blocked.clear()
    result = bench.choose(job, "continue")
    assert states(result["resources"]) == {"load-balancer": "skip", "http": "apply"}
    assert bench.run(result["plan"])["status"] == "Succeeded" and bench.writes() == ["http"]
    assert bench.live(pool["id"])["properties"]["loadBalancerBackendAddresses"][0]["properties"]["ipAddress"] == "10.1.0.4"


def test_keep_closes_the_decision_and_invalidates_plans_reviewed_before_it(bench):
    first, second = bench.nsgs("nsg-a", "nsg-b")
    job = bench.stop([first, second], at=second)
    stale = bench.choose(job, "undo")["plan"]
    bench.arm.calls.clear()
    assert bench.console.keep_recovery({"jobId": job["id"]})["choice"] == "keep"
    assert bench.writes() == [] and bench.pending() == []
    rejected = bench.run(stale)
    assert rejected["status"] == "Failed" and not rejected["writeAttempted"] and bench.writes() == []
    for attempt in (lambda: bench.console.keep_recovery({"jobId": job["id"]}), lambda: bench.choose(job, "continue")):
        with pytest.raises(BackupError, match="이미 처리 방법"):
            attempt()


def test_cleanup_keeps_what_an_undecided_job_needs_until_the_operator_decides(bench):
    first, second = bench.nsgs("nsg-a", "nsg-b")
    job = bench.stop([first, second], at=second)
    later = datetime.now(UTC) + timedelta(days=400)
    clean = bench.console.storage_manager.maintain
    clean(scope="all", dry_run=False, now=later)
    assert [item["jobId"] for item in bench.pending()] == [job["id"]]
    assert states(bench.choose(job, "undo")["resources"])["nsg-a"] == "revert"
    bench.console.keep_recovery({"jobId": job["id"]})
    clean(scope="all", dry_run=False, now=later)
    assert bench.archive.names(f"console/jobs/{job['id']}", limit=10) == []


def test_decision_routes_use_the_same_request_guards_as_other_writes(bench):
    first, second = bench.nsgs("nsg-a", "nsg-b")
    job = bench.stop([first, second], at=second)
    server = ConsoleServer(("127.0.0.1", 0), bench.console)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        token = {"X-Console-Token": requests.get(url + "/api/session", timeout=5).json()["sessionToken"]}
        assert requests.get(url + "/api/bundle/recovery", headers=token, timeout=5).json()["pending"][0]["jobId"] == job["id"]
        body = {"jobId": job["id"], "choice": "undo"}
        assert requests.post(url + "/api/bundle/recovery/review", json=body, timeout=5).status_code == 403
        reviewed = requests.post(url + "/api/bundle/recovery/review", json=body, headers=token, timeout=5).json()
        assert reviewed["plan"]["approvalSha256"] and "body" not in reviewed["plan"]["actions"][0]
        kept = requests.post(url + "/api/bundle/recovery/keep", json={"jobId": job["id"]}, headers=token, timeout=5)
        assert kept.json()["choice"] == "keep"
        again = requests.post(url + "/api/bundle/recovery/keep", json={"jobId": job["id"]}, headers=token, timeout=5)
        assert again.status_code == 400
    finally:
        server.shutdown()
        server.server_close()


def test_rejected_writes_that_changed_nothing_leave_nothing_to_decide(bench):
    first, second = bench.nsgs("nsg-a", "nsg-b")
    before = [copy.deepcopy(bench.live(rid)) for rid in (first, second)]
    bench.block(first)
    job = bench.run(review(bench.console, [first, second], RUN2))
    assert job["status"] == "Failed" and job["writeAttempted"] and job["recoveryPending"] is False
    assert [bench.live(rid) for rid in (first, second)] == before and bench.pending() == []
    entry = next(item for item in bench.console.state()["journal"] if item["id"] == job["id"])
    assert "decision" not in entry


def test_failure_before_the_first_write_leaves_nothing_to_decide(bench):
    first, second = bench.nsgs("nsg-a", "nsg-b")
    plan = review(bench.console, [first, second], RUN2)
    bench.live(first)["tags"]["owner"] = "changed-after-review"
    job = bench.run(plan)
    assert job["status"] == "Failed" and "recoveryPending" not in job
    assert bench.writes() == [] and bench.pending() == []
