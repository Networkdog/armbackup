"""What a stopped restore or clone changed, and how the operator closes it.

A job that fails after it changed Azure is never rolled back automatically. It leaves a
write-once record and waits for a decision: continue the approved plan, put the changed resources
back, or keep everything as it is. None of these deletes an Azure resource; resources the job
created are only listed so that the operator can decide about them in the portal.

``console/jobs/<jobId>/started.json``   right before the first Azure write of the job
``console/jobs/<jobId>/stopped.json``   when the job stops and something in Azure is different
``console/jobs/<jobId>/decision.json``  the operator's choice; a record without it is pending
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from armbackup.azure_semantics import inspect_runtime_state
from armbackup.comparison import compare
from armbackup.config import UUID, keys
from armbackup.contracts import (
    BackupError,
    BrowseArchive,
    JsonObject,
    digest,
    encode_json,
    object_value,
    utc_now,
)
from armbackup.procedure_store import delete_path_value, read_path_value
from armbackup.resource_bundles import topology
from armbackup.resource_profiles import (
    AGW,
    LB,
    LB_POOL,
    PROFILE_LABELS,
    arm_identity,
    configuration_body,
)

if TYPE_CHECKING:
    from armbackup.bundle_console import BundleConsole

STARTED, STOPPED, DECISION = "started.json", "stopped.json", "decision.json"


def _blob(job_id: str, kind: str) -> str:
    return f"console/jobs/{job_id}/{kind}"


def _files(archive: BrowseArchive, job_id: str) -> set[str]:
    return {name.rsplit("/", 1)[1] for name in archive.names(f"console/jobs/{job_id}", limit=10)}


def write_record(archive: BrowseArchive, kind: str, record: JsonObject) -> None:
    archive.put(_blob(str(record["jobId"]), kind), encode_json(record))


def decide(archive: BrowseArchive, job_id: str, choice: str, operation_id: str = "") -> JsonObject:
    decision: JsonObject = {
        "schemaVersion": 1, "jobId": job_id, "choice": choice, "decidedAt": utc_now(),
        **({"operationId": operation_id} if operation_id else {}),
    }
    archive.put(_blob(job_id, DECISION), encode_json(decision))
    return decision


def undecided(files: Collection[str]) -> bool:
    """Whether the files of a job that no longer runs still wait for the operator's decision."""
    return DECISION not in files and (STOPPED in files or (STARTED in files and "finished.json" not in files))


def _read_record(archive: BrowseArchive, job_id: str, files: Collection[str]) -> JsonObject | None:
    if not undecided(files):
        return None
    if STOPPED in files:
        return object_value(json.loads(archive.get(_blob(job_id, STOPPED))), "stopped operation record")
    record = object_value(json.loads(archive.get(_blob(job_id, STARTED))), "started operation record")
    # The server went away before the job could report: anything may have been written, and what an
    # earlier job of the chain left behind says nothing about it.
    for item in record["resources"]:
        item["written"] = True
        item.pop("stopped", None)
    return {**record, "interrupted": True}


def pending_records(
    archive: BrowseArchive, scope: str = "", active_ids: Collection[str] = (),
) -> list[JsonObject]:
    folders: dict[str, set[str]] = {}
    for name in archive.names("console/jobs", limit=10000):
        parts = name.split("/")
        if len(parts) == 4:
            folders.setdefault(parts[2], set()).add(parts[3])
    records = []
    for job_id, files in folders.items():
        record = None if job_id in active_ids else _read_record(archive, job_id, files)
        if record is not None and scope in {"", record.get("scope")}:
            records.append(record)
    return sorted(records, key=lambda item: str(item.get("stoppedAt") or item["startedAt"]), reverse=True)


def find_pending(archive: BrowseArchive, job_id: str, scope: str) -> JsonObject | None:
    record = _read_record(archive, job_id, _files(archive, job_id))
    return record if record is not None and record.get("scope") == scope else None


def load_pending(archive: BrowseArchive, job_id: object, scope: str) -> JsonObject:
    if not isinstance(job_id, str) or not UUID.fullmatch(job_id):
        raise BackupError("Invalid operation ID")
    record = find_pending(archive, job_id, scope)
    if record is None:
        raise BackupError("이미 처리 방법을 정했거나 중단된 작업이 아닙니다. 새로고침한 뒤 다시 확인하세요.")
    return record


def pending_origin_runs(archive: BrowseArchive) -> set[str]:
    """Safety backups that an undecided operation still needs."""
    return {
        str(item["originRunId"])
        for record in pending_records(archive) for item in record["resources"]
    }


def _config_digest(observed: JsonObject, resource_type: str) -> str:
    try:
        raw = object_value(observed.get("raw"), "observed resource")
        return digest(encode_json(configuration_body(raw, resource_type)))
    except BackupError:
        return ""


def compare_written(action: JsonObject, observed: JsonObject) -> JsonObject:
    """The post-write check. Paths a Runbook keeps out of the request stay as Azure has them, so they are not judged."""
    if action.get("unsentPaths") and isinstance(observed.get("raw"), dict):
        observed = {**observed, "raw": deepcopy(observed["raw"])}
        for path in action["unsentPaths"]:
            if not read_path_value(action["body"], path)[0]:
                delete_path_value(observed["raw"], path)
    return compare(
        {"raw": {**action["body"], "id": action["resourceId"]}, "captureApiVersion": action["apiVersion"]},
        observed, action["resourceType"], complete=True,
    )


def matches_plan(action: JsonObject | None, observed: JsonObject) -> bool:
    """Whether the resource itself has the planned configuration; its children have their own actions."""
    if action is None:
        return False
    if action["resourceType"] == LB and observed["status"] == "present":
        # A load balancer lists its pools, but only the pool's own PUT changes what is in them.
        action, observed = deepcopy(action), deepcopy(observed)
        for value in (action["body"], observed["raw"]):
            delete_path_value(value, "properties.backendAddressPools[*].properties")
    return bool(compare_written(action, observed)["status"] == "same")


def _settled(observed: JsonObject) -> bool:
    return (observed["raw"].get("properties") or {}).get("provisioningState") in {None, "Succeeded"}


def already_applied(action: JsonObject, observed: JsonObject) -> bool:
    """A settled resource that already has the planned configuration needs no second write."""
    return observed["status"] == "present" and _settled(observed) and matches_plan(action, observed)


class ChangeLedger:
    """Where every resource stood before the first write of a job chain, and what was written since."""

    def __init__(self, entries: list[JsonObject] | None = None) -> None:
        self.entries = {str(item["resourceId"]).lower(): deepcopy(item) for item in entries or []}

    def register(self, action: JsonObject, safety_run_id: str) -> None:
        # A follow-up job keeps the first origin, so "undo" returns to the state before the chain began.
        self.entries.setdefault(str(action["resourceId"]).lower(), {
            "resourceId": action["resourceId"],
            "name": action["name"],
            "resourceType": action["resourceType"],
            "apiVersion": action["apiVersion"],
            "originRunId": safety_run_id,
            "originPresent": bool(action.get("wasPresent")),
            "originConfig": action.get("expectedConfigurationFingerprint") or "",
            "written": False,
        })

    def mark_written(self, resource_id: str) -> None:
        self.entries[resource_id.lower()]["written"] = True

    def touched(self) -> list[JsonObject]:
        """Written resources and their children, because a parent PUT can change its children too."""
        written = tuple(key + "/" for key, item in self.entries.items() if item["written"])
        return [item for key, item in self.entries.items() if item["written"] or key.startswith(written)]

    def settle(self, observe: Callable[[JsonObject], JsonObject], actions: list[JsonObject]) -> None:
        """Record how the job left each touched resource, to notice later changes made by someone else."""
        planned = {str(action["resourceId"]).lower(): action for action in actions}
        for item in self.touched():
            observed = observe(item)
            item["stopped"] = {
                "status": observed["status"],
                "settled": observed["status"] == "present" and _settled(observed),
                "config": _config_digest(observed, item["resourceType"]),
                "matchesPlan": matches_plan(planned.get(str(item["resourceId"]).lower()), observed),
            }

    def unchanged(self) -> bool:
        """Azure rejected every write, so each resource is confirmed to be as it was before the chain."""
        return all(
            item["stopped"]["settled"] and item["stopped"]["config"] == item["originConfig"] if item["originPresent"]
            else item["stopped"]["status"] == "missing"
            for item in self.touched()
        )


def _state(item: JsonObject, touched: bool) -> str:
    if not touched:
        return "waiting"
    stopped = item.get("stopped") or {}
    if stopped.get("status") not in {"present", "missing"}:
        return "unknown"
    if stopped["status"] == "missing":
        return "absent"
    if not item["originPresent"]:
        return "created"
    if stopped["matchesPlan"]:
        return "applied"
    return "unchanged" if stopped["config"] == item["originConfig"] else "partial"


def public_record(record: JsonObject) -> JsonObject:
    ledger = ChangeLedger(record["resources"])
    touched = {str(item["resourceId"]).lower() for item in ledger.touched()}
    resources: list[JsonObject] = []
    remaining = revertable = 0
    for key, item in ledger.entries.items():
        state = _state(item, key in touched)
        stopped = item.get("stopped") or {}
        remaining += not stopped.get("matchesPlan")
        revertable += item["originPresent"] and (
            state == "unknown" or (key in touched and state != "absent"
                                   and stopped.get("config") != item["originConfig"]))
        resources.append({
            "resourceId": item["resourceId"], "name": item["name"], "resourceType": item["resourceType"],
            "label": PROFILE_LABELS.get(item["resourceType"], (item["resourceType"], ""))[0],
            "state": state,
        })
    forward = record["forward"]
    return {
        **{field: record.get(field) for field in (
            "jobId", "choice", "ticket", "safetyRunId", "startedAt", "stoppedAt", "failure")},
        "interrupted": record.get("interrupted") is True,
        # What "continue" means: the plan the operator approved first, also after a failed undo.
        "mode": forward["operationMode"], "sourceRunId": forward["sourceRunId"],
        "rootResourceIds": forward["bundle"]["rootResourceIds"],
        "resources": resources,
        "remaining": remaining,
        "revertable": revertable,
        "created": sum(item["state"] == "created" for item in resources),
    }


@dataclass(frozen=True)
class OriginSource:
    """Pre-job snapshots an undo plan writes back; a job chain can have more than one safety run."""

    envelopes: list[JsonObject]
    runs: dict[str, str]
    only: frozenset[str]
    link: JsonObject


def _changed_since(item: JsonObject, observed: JsonObject, touched: bool) -> bool | None:
    """Whether someone changed the resource after the job last saw it; None when that is unknown."""
    before = item.get("stopped") if touched else {
        "status": "present" if item["originPresent"] else "missing", "config": item["originConfig"],
    }
    if not isinstance(before, dict) or before["status"] not in {"present", "missing"}:
        return None
    if before["status"] != observed["status"]:
        return True
    if observed["status"] == "missing":
        return False
    now = _config_digest(observed, item["resourceType"])
    return None if not now or not before["config"] else now != before["config"]


def _was_stopped(origin: JsonObject, observed: JsonObject) -> bool:
    """Writing to a stopped gateway starts it, and putting its configuration back does not stop it again."""
    before, now = ((raw.get("properties") or {}).get("operationalState") for raw in (origin["raw"], observed["raw"]))
    return bool(before == "Stopped" and now != "Stopped")


def _unit(item: JsonObject) -> str:
    """A load balancer body embeds its pools, so both are put back together or not at all."""
    if item["resourceType"] == LB_POOL:
        return str(arm_identity(item["resourceId"])[2]).lower()
    return str(item["resourceId"]).lower()


class RecoveryDesk:
    """Reviews and records the operator's decision about a stopped restore or clone."""

    def __init__(self, bundle: BundleConsole) -> None:
        self.bundle, self.console, self.config = bundle, bundle.console, bundle.config

    def pending(self) -> JsonObject:
        with self.console.jobs_lock:
            active = {job_id for job_id, future in self.console.futures.items() if not future.done()}
        return {"pending": [
            public_record(record)
            for record in pending_records(self.console.archive, self.config.scope, active)[:20]
        ]}

    def keep(self, payload: JsonObject) -> JsonObject:
        keys(payload, {"jobId"}, "recovery decision")
        self._idle()
        with self.console.archive.guard("capture"):
            record = load_pending(self.console.archive, payload.get("jobId"), self.config.scope)
            events = self.console.events(record["jobId"], record["jobId"], str(record.get("ticket") or ""))
            events.emit("bundle_recovery_decided", status="Succeeded", resource_id=self.config.scope,
                        choice="keep")
            events.flush()
            decision = decide(self.console.archive, record["jobId"], "keep")
        self.console.views.mark_dirty()
        return decision

    def review(self, payload: JsonObject) -> JsonObject:
        keys(payload, {"jobId", "choice", "overwriteChanged"}, "recovery review")
        choice, overwrite = payload.get("choice"), payload.get("overwriteChanged", [])
        if choice not in {"continue", "undo"}:
            raise BackupError("Recovery choice must be continue or undo")
        if (not isinstance(overwrite, list) or len(overwrite) > 50
                or not all(isinstance(value, str) for value in overwrite)):
            raise BackupError("overwriteChanged must be a list of resource IDs")
        if not self.config.restore_enabled:
            raise BackupError("Restore is disabled")
        self._idle()
        self.console.guard_scope()
        record = load_pending(self.console.archive, payload.get("jobId"), self.config.scope)
        if choice == "continue":
            return self._review_continue(record)
        return self._review_undo(record, {value.lower() for value in overwrite})

    def _idle(self) -> None:
        if self.console.operation_running():
            raise BackupError("진행 중인 작업이 끝난 뒤 다시 확인하세요.")
        if self.console.archive.held("capture"):
            # During a restart the previous process may still be writing, and its lock outlives it by up to a minute.
            raise BackupError("다른 서버 프로세스가 작업 중이거나 방금 종료되었습니다. 1분 뒤 다시 확인하세요.")

    def _observe(self, item: JsonObject, api_version: str, scope: str | None) -> JsonObject:
        observed = self.console.observe(
            self.config.resource(item["resourceId"], scope), api_version, target_scope=scope)
        if observed["status"] not in {"present", "missing"}:
            raise BackupError(f"{item['name']}: 현재 상태를 확인하지 못했습니다. ({observed.get('code', 'Unknown')})")
        if observed["status"] == "present":
            blocked, _ = inspect_runtime_state(item["resourceType"], observed["raw"], "update")
            if blocked:
                raise BackupError(f"{item['name']}: Azure에서 변경이 아직 끝나지 않았습니다. 잠시 뒤 다시 확인하세요.")
        return observed

    def _observe_all(self, items: list[tuple[JsonObject, str]], scope: str | None) -> list[JsonObject]:
        if not items:
            return []
        with ThreadPoolExecutor(max_workers=min(len(items), max(1, self.config.capture.workers))) as pool:
            pending = [pool.submit(copy_context().run, self._observe, item, api, scope) for item, api in items]
            return [future.result() for future in pending]

    @staticmethod
    def _public(item: JsonObject, state: str, **extra: object) -> JsonObject:
        return {
            "resourceId": item["resourceId"], "name": item["name"], "resourceType": item["resourceType"],
            "label": PROFILE_LABELS.get(item["resourceType"], (item["resourceType"], ""))[0],
            "state": state, **extra,
        }

    def _review_continue(self, record: JsonObject) -> JsonObject:
        """Reuse the approved bodies, skip what is already in place and refresh only the preconditions."""
        plan = deepcopy(record["forward"])
        scope = plan.get("targetScope")
        ledger = ChangeLedger(record["resources"])
        touched = {str(item["resourceId"]).lower() for item in ledger.touched()}
        items = [ledger.entries[str(action["resourceId"]).lower()] for action in plan["actions"]]
        apis = [str(action["apiVersion"]) for action in plan["actions"]]
        recorded = [str(item["apiVersion"]) for item in items]
        live = self._observe_all(list(zip(items, apis, strict=True)), scope)
        # The job may have moved to a newer API version; recorded digests only compare within the old one.
        seen = live if apis == recorded else self._observe_all(list(zip(items, recorded, strict=True)), scope)
        resources: list[JsonObject] = []
        changed: list[str] = []
        for action, item, observed, before in zip(plan["actions"], items, live, seen, strict=True):
            done = already_applied(action, observed)
            drift = _changed_since(item, before, str(item["resourceId"]).lower() in touched)
            if drift is None:
                # Nothing recorded what the job left behind; only the untouched original is safe to write over.
                drift = _changed_since(item, before, False)
            if drift and not done:
                changed.append(item["name"])
            present = observed["status"] == "present"
            action.update({
                "noChange": done, "wasPresent": present,
                "operation": "update" if present else ("clone" if plan["operationMode"] == "clone" else "create"),
                "expectedFingerprint": observed.get("fingerprint"),
                "expectedConfigurationFingerprint": (
                    _config_digest(observed, action["resourceType"]) if present else None),
            })
            if action["apiVersion"] != self.bundle._expected_action_api(
                    action["resourceType"], str(action.get("sourceCaptureApiVersion") or "")):
                action["procedureApiOverride"] = action["apiVersion"]
            state = "skip" if done else "changed" if drift else "apply" if present else "create"
            comparison = compare_written(action, observed) if present and not done else {"diffs": [], "truncated": False}
            resources.append(self._public(
                item, state, diffs=comparison["diffs"], truncated=comparison["truncated"]))
        result: JsonObject = {"choice": "continue", "jobId": record["jobId"], "resources": resources, "plan": None}
        if changed:
            return {**result, "reason": f"작업이 멈춘 뒤 {', '.join(changed)}의 설정이 바뀌었습니다. "
                                        "같은 계획으로 이어갈 수 없으니 계획을 다시 세우세요."}
        allowed = plan["target"]["subscriptionId"] if isinstance(plan.get("target"), dict) else None
        plan["sharedDependencies"] = [
            entry if entry.get("unverifiedContract") else self.bundle._external(
                {"to": entry["id"], "ownershipRequired": entry["ownershipRequired"]}, allowed_subscription=allowed)
            for entry in plan["sharedDependencies"]
        ]
        for step, action in zip(plan["agentPlan"]["steps"], plan["actions"], strict=True):
            step.update({"status": "skipped" if action["noChange"] else "planned", "attempts": 0, "feedback": [],
                         "noChange": action["noChange"], "apiVersion": action["apiVersion"],
                         "operation": action["operation"]})
        plan.update({
            "id": str(uuid.uuid4()), "createdAt": utc_now(),
            "expiresAt": (datetime.now(UTC) + timedelta(minutes=60)).isoformat().replace("+00:00", "Z"),
            "recovery": {"choice": "continue", "jobId": record["jobId"]},
        })
        return {**result, "plan": self.bundle.save_plan(plan)}

    def _origins(self, items: list[JsonObject]) -> dict[str, JsonObject]:
        """Snapshots taken right before the job chain wrote anything, by resource key."""
        found: dict[str, JsonObject] = {}
        for run_id in dict.fromkeys(str(item["originRunId"]) for item in items):
            try:
                run = self.console.read_run(run_id)
            except BackupError as exc:
                raise BackupError(f"작업 전 안전 백업({run_id})을 읽지 못해 되돌릴 수 없습니다. "
                                  "보존 기간이 지나 정리되었을 수 있습니다.") from exc
            if not run["verified"]:
                raise BackupError(f"작업 전 안전 백업({run_id})의 무결성을 확인하지 못해 되돌릴 수 없습니다.")
            wanted = {str(item["resourceId"]).lower() for item in items if item["originRunId"] == run_id}
            found.update({key: envelope for envelope in run["envelopes"]
                          if (key := str(envelope["resourceId"]).lower()) in wanted})
        return found

    def _review_undo(self, record: JsonObject, overwrite: set[str]) -> JsonObject:
        """Put back only what this job chain wrote; ask first when someone changed it afterwards."""
        ledger = ChangeLedger(record["resources"])
        items = ledger.touched()
        planned = {str(action["resourceId"]).lower(): action for action in record["forward"]["actions"]}
        origins = self._origins([item for item in items if item["originPresent"]])
        graph = topology(list(origins.values()))
        self.bundle._mark_profile(graph, list(origins.values()))
        blocked = {node["id"].lower(): node["blockedReason"] or "지원하지 않는 구성입니다."
                   for node in graph["nodes"] if not node["restoreSupported"]}
        scope = record["forward"].get("targetScope")
        live = self._observe_all([(item, item["apiVersion"]) for item in items], scope)
        resources: list[JsonObject] = []
        for item, observed in zip(items, live, strict=True):
            key = str(item["resourceId"]).lower()
            if not item["originPresent"]:
                if observed["status"] == "present":
                    resources.append(self._public(item, "created"))
                continue
            if observed["status"] == "missing" or key not in origins:
                resources.append(self._public(item, "missing"))
                continue
            comparison = compare(origins[key], observed, item["resourceType"], complete=True)
            state, note = "revert", ""
            if comparison["status"] == "same":
                state = "unchanged"
            elif key in blocked or comparison["status"] == "unknown":
                state, note = "unsupported", blocked.get(key) or str(comparison["reason"])
            elif not (matches_plan(planned.get(key), observed) or _unit(item) in overwrite):
                drift = _changed_since(item, observed, True)
                state = "changed" if drift else "unsure" if drift is None else "revert"
            if item["resourceType"] == AGW and not note and _was_stopped(origins[key], observed):
                note = "작업 전에는 중지되어 있었습니다. 되돌려도 켜진 채로 남으니 필요하면 포털에서 중지하세요."
            resources.append(self._public(
                item, state, unit=_unit(item), note=note,
                diffs=comparison["diffs"], truncated=comparison["truncated"]))
        asked = {entry["unit"] for entry in resources if entry["state"] in {"changed", "unsure"}}
        for entry in resources:
            if entry["state"] == "revert" and entry["unit"] in asked:
                entry["state"] = "changed"
        chosen = {str(entry["resourceId"]).lower() for entry in resources if entry["state"] == "revert"}
        # A parent PUT can reset an embedded child, so the child is written and verified again with it.
        chosen |= {key for entry in resources if entry["state"] == "unchanged"
                   and (key := str(entry["resourceId"]).lower()) != entry["unit"] and entry["unit"] in chosen}
        result: JsonObject = {"choice": "undo", "jobId": record["jobId"], "resources": resources, "plan": None}
        if not chosen:
            return {**result, "reason": (
                "확인이 필요한 리소스만 남았습니다. 덮어쓸 리소스를 선택하면 되돌릴 수 있습니다." if asked
                else "작업 전부터 있던 리소스 중 되돌릴 변경이 없습니다.")}
        roots = [str(origins[key]["resourceId"]) for key in sorted(chosen)
                 if not any(key.startswith(other + "/") for other in chosen)]
        plan = self.bundle.prepare({
            "runId": next(item["originRunId"] for item in items if str(item["resourceId"]).lower() in chosen),
            "resourceIds": roots, "mode": "update", "includeRelated": False,
            "acknowledgeExternal": True, "immutableConflict": "keep-current",
            "ticket": record["ticket"], "reason": f"중단된 작업 {record['jobId']} 되돌리기",
        }, _origin=OriginSource(
            envelopes=[origins[key] for key in sorted(chosen)],
            runs={key: str(ledger.entries[key]["originRunId"]) for key in chosen},
            only=frozenset(chosen),
            # Resources the job added stay in Azure; the result lists them for the operator.
            link={"choice": "undo", "jobId": record["jobId"], "created": [
                {key: entry[key] for key in ("resourceId", "name", "resourceType")}
                for entry in resources if entry["state"] == "created"
            ]},
        ))
        return {**result, "plan": plan}
