from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import UTC, datetime

from armbackup import __version__
from armbackup.catalog import CatalogManager, summarize_envelope_for_catalog
from armbackup.config import Config
from armbackup.contracts import (
    Archive,
    Arm,
    BackupError,
    BrowseArchive,
    Events,
    JsonObject,
    digest,
    encode_json,
    utc_now,
)
from armbackup.discovery import ApiResolver, Resource, discover, subscriptions
from armbackup.pack_format import PACK_VERSION, build_pack


def _is_browse_archive(archive: Archive) -> bool:
    return all(
        callable(getattr(archive, method, None))
        for method in ("list_entries", "read_pointer", "replace_mutable", "delete_managed")
    )


_RUN_ID_LOCK = threading.Lock()
_LAST_RUN_SEC = ""
_LAST_RUN_SUB = -1


def new_run_id() -> str:
    global _LAST_RUN_SEC, _LAST_RUN_SUB
    now = datetime.now(UTC)
    sec = now.strftime("%Y%m%dT%H%M%SZ")
    sub = min(0xFFFFFF, now.microsecond << 4)
    with _RUN_ID_LOCK:
        if sec == _LAST_RUN_SEC and sub <= _LAST_RUN_SUB:
            sub = min(0xFFFFFF, _LAST_RUN_SUB + 1)
        _LAST_RUN_SEC = sec
        _LAST_RUN_SUB = sub
    return f"{sec}-{sub:06x}{uuid.uuid4().hex[:6]}"


class Backup:
    def __init__(
        self,
        config: Config,
        arm: Arm,
        archive: Archive,
        events: Events,
        *,
        format_version: int = PACK_VERSION,
        catalog: CatalogManager | None = None,
        inventory_scope: str = "subscription",
        lab_id: str = "",
    ) -> None:
        if format_version not in {1, PACK_VERSION}:
            raise BackupError(f"Unsupported backup format_version: {format_version}")
        self.config, self.arm, self.archive, self.events = config, arm, archive, events
        self.format_version = format_version
        self.catalog = catalog
        self.inventory_scope = inventory_scope
        self.lab_id = lab_id

    def capture_envelope(
        self, resource: Resource, api_version: str, metadata: JsonObject | None = None,
    ) -> tuple[JsonObject, JsonObject, bytes]:
        self.archive.assert_lock()
        collected = utc_now()
        primary = self.arm.request("GET", resource.id, api_version)
        supplemental: dict[str, JsonObject] = {}
        for collection in self.config.collections.get(resource.type, ()):
            path = resource.id + "/" + collection.path
            value = (
                {"value": list(self.arm.pages(path, collection.api_version))}
                if collection.mode == "list"
                else self.arm.request("GET", path, collection.api_version)
            )
            supplemental[collection.name] = {
                "path": collection.path, "apiVersion": collection.api_version,
                "mode": collection.mode, "response": value,
            }
        envelope: JsonObject = {
            "schemaVersion": 1, "sourceKind": "arm-rest", "resourceId": resource.id,
            "resourceType": resource.type, "subscriptionId": resource.subscription,
            "captureApiVersion": api_version, "capturedAt": collected,
            "raw": primary, "collections": supplemental,
            "restoreStatus": "Unverified",
            **({"metadata": metadata} if metadata is not None else {}),
        }
        content = encode_json(envelope)
        entry: JsonObject = {
            "id": resource.id,
            "type": resource.type,
            "status": "Captured",
            "sha256": digest(content),
            "bytes": len(content),
            "captureApiVersion": api_version,
            "restoreStatus": "Unverified",
        }
        return entry, envelope, content

    def capture_resource(
        self, resource: Resource, api_version: str, run_id: str, metadata: JsonObject | None = None,
    ) -> JsonObject:
        entry, _, content = self.capture_envelope(resource, api_version, metadata)
        name = f"runs/{run_id}/resources/{digest(resource.id.lower().encode())}.json"
        self.archive.put(name, content)
        self.events.emit("resource_captured", resource_id=resource.id, status="Succeeded",
                         bytes=len(content), apiVersion=api_version)
        return {**entry, "blob": name}

    def _capture_for_pack(
        self, resource: Resource, api_version: str, metadata: JsonObject | None = None,
    ) -> tuple[JsonObject, JsonObject]:
        entry, envelope, content = self.capture_envelope(resource, api_version, metadata)
        self.events.emit("resource_captured", resource_id=resource.id, status="Succeeded",
                         bytes=len(content), apiVersion=api_version)
        return entry, envelope

    def run(
        self, run_id: str, *, inventory: list[Resource] | None = None,
        inventory_source: str = "azure-resource-graph", selection: JsonObject | None = None,
        resource_metadata: dict[str, JsonObject] | None = None,
        bundle: JsonObject | None = None, kind: str | None = None,
        label: str = "",
        verify_capture: Callable[[JsonObject, set[str]], None] | None = None,
        allow_partial: bool = False,
        required_any_ids: set[str] | None = None,
        extra_failures: list[JsonObject] | None = None,
    ) -> JsonObject:
        manifest: JsonObject = {
            "schemaVersion": 1, "runId": run_id, "toolVersion": __version__,
            "startedAt": utc_now(), "status": "Running", "resources": [],
            "discoveryFailures": [], "captureFailures": [],
            "inventorySource": inventory_source, "selection": selection,
            **({"kind": "bundle", "bundle": bundle} if bundle is not None
               else {"kind": kind} if kind else {}),
            **({"label": label} if label else {}),
            "coverage": "ARG-visible subscription scopes and configured supplemental GETs; not all control-plane settings",
            "configurationSha256": digest(encode_json({
                "tables": self.config.tables, "groups": self.config.resource_groups,
                "excludeTypes": self.config.exclude_types, "apiVersions": self.config.api_versions,
                "collections": {t: [vars(c) for c in cs] for t, cs in self.config.collections.items()},
                **({"selection": selection} if selection is not None else {}),
            })),
        }
        self.events.emit("run_started", status="Running", toolVersion=__version__)
        self.events.flush()
        scope, excluded = subscriptions(self.arm, self.config)
        manifest["subscriptions"], manifest["excludedSubscriptions"] = scope, excluded
        # A coarse container-wide lock prevents overlapping jobs with intersecting scopes.
        with self.archive.guard("capture"):
            if inventory is None:
                resources, failures = discover(self.arm, self.config, scope, self.events)
            else:
                if not self.config.subscriptions or not self.config.resource_groups:
                    raise BackupError("Explicit inventory requires configured subscriptions and resource groups")
                if (len({r.id.lower() for r in inventory}) != len(inventory) or any(
                    r.subscription.lower() not in {s.lower() for s in scope}
                    or r.group.lower() not in self.config.resource_groups for r in inventory
                ) or any(
                    not r.id.lower().startswith(
                        f"/subscriptions/{r.subscription}/resourceGroups/{r.group}/".lower(),
                    ) for r in inventory
                )):
                    raise BackupError("Explicit inventory contains duplicates or resources outside configured scope")
                resources, failures = inventory, []
            manifest["discoveryFailures"] = failures
            discovery_doc: JsonObject = {
                "schemaVersion": 1, "runId": run_id, "subscriptions": scope,
                "tables": self.config.tables, "resources": [vars(r) for r in resources],
                "failures": failures, "inventorySource": inventory_source, "selection": selection,
            }
            if self.format_version == 1:
                self.archive.put(f"runs/{run_id}/discovery.json", encode_json(discovery_doc))
            resolver = ApiResolver(self.arm, self.config)
            jobs: list[tuple[Resource, str]] = []
            entries: list[JsonObject] = manifest["resources"]
            errors: list[JsonObject] = manifest["captureFailures"]
            seen_error_ids: set[str] = set()
            for pre_err in extra_failures or []:
                err_id = str(pre_err.get("id", ""))
                if err_id and err_id.lower() not in seen_error_ids:
                    seen_error_ids.add(err_id.lower())
                    errors.append({"id": err_id, "error": str(pre_err.get("error", "Capture precheck failed"))})
                    self.events.emit("capture_failed", level="Error",
                                     resource_id=err_id, status="Failed", code="BackupError")
            for resource in resources:
                reason = (
                    "ConfiguredTypeExclusion" if resource.type in self.config.exclude_types
                    else "OutsideConfiguredResourceGroups"
                    if self.config.resource_groups and resource.group not in self.config.resource_groups
                    else ""
                )
                if reason:
                    entries.append({"id": resource.id, "type": resource.type,
                                    "status": "Excluded", "reason": reason})
                    continue
                try:
                    jobs.append((resource, resolver.resolve(resource)))
                except BackupError as exc:
                    errors.append({"id": resource.id, "error": str(exc)})
                    self.events.emit("capture_version_failed", level="Error",
                                     resource_id=resource.id, status="Failed",
                                     code=type(exc).__name__)

            envelopes_by_id: dict[str, JsonObject] = {}
            if self.format_version == 1:
                with ThreadPoolExecutor(max_workers=self.config.workers) as pool:
                    pending_v1: dict[Future[JsonObject], Resource] = {}
                    remaining = iter(jobs)
                    exhausted = False
                    while pending_v1 or not exhausted:
                        while len(pending_v1) < self.config.workers * 2 and not exhausted:
                            job = next(remaining, None)
                            if job is None:
                                exhausted = True
                                break
                            resource, api = job
                            pending_v1[pool.submit(
                                self.capture_resource, resource, api, run_id,
                                (resource_metadata or {}).get(resource.id.lower()),
                            )] = resource
                        if not pending_v1:
                            break
                        finished_v1, _ = wait(pending_v1, return_when=FIRST_COMPLETED)
                        for future in finished_v1:
                            resource = pending_v1.pop(future)
                            try:
                                entries.append(future.result())
                            except BackupError as exc:
                                errors.append({"id": resource.id, "error": str(exc)})
                                self.events.emit("capture_failed", level="Error",
                                                 resource_id=resource.id, status="Failed",
                                                 code=type(exc).__name__)
            else:
                with ThreadPoolExecutor(max_workers=self.config.workers) as pool:
                    pending_v2: dict[Future[tuple[JsonObject, JsonObject]], Resource] = {}
                    remaining = iter(jobs)
                    exhausted = False
                    while pending_v2 or not exhausted:
                        while len(pending_v2) < self.config.workers * 2 and not exhausted:
                            job = next(remaining, None)
                            if job is None:
                                exhausted = True
                                break
                            resource, api = job
                            pending_v2[pool.submit(
                                self._capture_for_pack, resource, api,
                                (resource_metadata or {}).get(resource.id.lower()),
                            )] = resource
                        if not pending_v2:
                            break
                        finished_v2, _ = wait(pending_v2, return_when=FIRST_COMPLETED)
                        for fut_v2 in finished_v2:
                            resource = pending_v2.pop(fut_v2)
                            try:
                                cap_entry, cap_env = fut_v2.result()
                                entries.append(cap_entry)
                                envelopes_by_id[resource.id.lower()] = cap_env
                            except BackupError as exc:
                                errors.append({"id": resource.id, "error": str(exc)})
                                self.events.emit("capture_failed", level="Error",
                                                 resource_id=resource.id, status="Failed",
                                                 code=type(exc).__name__)

            if verify_capture is not None:
                # Re-verify iteratively so if a companion/pool fails validation, any dependent root is re-checked.
                while True:
                    captured_ids = {item["id"].lower() for item in entries if item["status"] == "Captured"}
                    invalid_ids: set[str] = set()
                    for item in list(entries):
                        if item["status"] != "Captured":
                            continue
                        try:
                            if self.format_version == 1:
                                content = self.archive.get(item["blob"])
                                if digest(content) != item["sha256"]:
                                    raise BackupError("Capture readback hash mismatch")
                                parsed_env = json.loads(content)
                            else:
                                parsed_env = envelopes_by_id[str(item["id"]).lower()]
                            verify_capture(parsed_env, captured_ids)
                        except BackupError as exc:
                            invalid_ids.add(str(item["id"]).lower())
                            if str(item["id"]).lower() not in seen_error_ids:
                                seen_error_ids.add(str(item["id"]).lower())
                                errors.append({"id": item["id"], "error": str(exc)})
                            self.events.emit("capture_validation_failed", level="Error",
                                             resource_id=item["id"], status="Failed", code=type(exc).__name__)
                    if not invalid_ids:
                        break
                    entries[:] = [item for item in entries if str(item["id"]).lower() not in invalid_ids]
                    for bad_id in invalid_ids:
                        envelopes_by_id.pop(bad_id, None)

            manifest["resources"] = sorted(entries, key=lambda e: str(e["id"]).lower())
            final_captured_ids = {str(e["id"]).lower() for e in entries if e["status"] == "Captured"}
            captured = len(final_captured_ids)
            has_valid_target = captured > 0 and (
                required_any_ids is None
                or bool(final_captured_ids & {rid.lower() for rid in required_any_ids})
            )
            partial_captured = bool(allow_partial and not failures and has_valid_target and errors)
            discovered_total = len({r.id.lower() for r in resources} | seen_error_ids)
            manifest.update({
                "finishedAt": utc_now(), "discoveredCount": discovered_total,
                "capturedCount": captured, "excludedCount": len(entries) - captured,
                "status": "Captured" if ((not failures and not errors) or partial_captured) else "Incomplete",
                **({"partial": True} if partial_captured else {}),
            })
            self.events.emit("capture_finished", status=manifest["status"],
                             discovered=discovered_total, captured=captured, failed=len(errors),
                             discoveryFailed=len(failures))

            if self.format_version == 1:
                self.archive.put(f"runs/{run_id}/manifest.json", encode_json(manifest))
                # The success marker requires both durable capture and accepted log ingestion.
                self.events.flush()
                if manifest["status"] == "Captured":
                    ingestion = (
                        "Degraded" if getattr(self.events, "degraded", False)
                        else ("Accepted" if self.config.logging_enabled else "Disabled")
                    )
                    self.archive.put(f"runs/{run_id}/COMPLETE.json", encode_json({
                        "runId": run_id, "manifestSha256": digest(encode_json(manifest)),
                        "completedAt": utc_now(),
                        "logsIngestion": ingestion,
                        "restoreStatus": "Unverified",
                        **({"partial": True, "failedCount": len(errors)} if partial_captured else {}),
                    }))
                return manifest

            # Format v2: flush logs first so completion status is known before writing the single atomic .pack.
            flush_error: BaseException | None = None
            try:
                self.events.flush()
            except BaseException as exc:
                flush_error = exc

            complete_doc: JsonObject | None = None
            if manifest["status"] == "Captured" and flush_error is None:
                ingestion = (
                    "Degraded" if getattr(self.events, "degraded", False)
                    else ("Accepted" if self.config.logging_enabled else "Disabled")
                )
                complete_doc = {
                    "runId": run_id,
                    "completedAt": utc_now(),
                    "logsIngestion": ingestion,
                    "restoreStatus": "Unverified",
                    **({"partial": True, "failedCount": len(errors)} if partial_captured else {}),
                }

            ordered_envelopes = [envelopes_by_id[rid] for rid in sorted(envelopes_by_id)]
            chunk_summaries = {
                str(env["resourceId"]).lower(): summarize_envelope_for_catalog(
                    env, inventory_scope=self.inventory_scope, lab_id=self.lab_id,
                )
                for env in ordered_envelopes
            }
            pack_name, pack_bytes, final_manifest = build_pack(
                run_id,
                manifest,
                ordered_envelopes,
                complete=complete_doc,
                discovery=discovery_doc,
                chunk_summaries=chunk_summaries,
            )
            self.archive.put(pack_name, pack_bytes)
            active_catalog = self.catalog
            if active_catalog is None and _is_browse_archive(self.archive):
                browse_archive: BrowseArchive = self.archive  # type: ignore[assignment]
                active_catalog = CatalogManager(
                    browse_archive, inventory_scope=self.inventory_scope, lab_id=self.lab_id,
                )
            if active_catalog is not None:
                active_catalog.record_pack(pack_name, pack_bytes, locked=True)

            if flush_error is not None:
                raise flush_error
            return final_manifest
