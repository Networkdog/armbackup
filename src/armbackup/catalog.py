"""Self-healing segmented backup catalog (catalog/v2/) with legacy v1 Dual-Read.

Storage layout under archive prefix:
  catalog/v2/head.json                  Pointer with month segment hashes + packIndex (size/etag)
  catalog/v2/months/<YYYY-MM>.json.gz   Per-month run & resource summaries + cached prevDiff

Design invariants:
  1. Immutable `runs/v2/<YYYY>/<MM>/<runId>.pack` blobs are the single source of truth.
  2. Write order on capture:   upload .pack -> write month segment -> CAS update head.json.
  3. Delete order on retention: update month segment + head.json -> delete .pack blob.
  4. On reconcile, a single `list_entries("runs/v2")` is compared against `head.json["packIndex"]`:
     - Unchanged packs require 0 blob reads.
     - Missing/orphan packs (crash or manual deletion) self-heal automatically.
     - Corrupt or missing catalog segments rebuild automatically from `.pack` headers/bodies.
  5. Unmigrated legacy v1 runs (`runs/<runId>/manifest.json`) are merged transparently (Dual-Read).
"""

from __future__ import annotations

import json
import logging
import re
import threading
from copy import deepcopy
from datetime import UTC, datetime

from armbackup.change_history import captured_time, selection_key
from armbackup.comparison import TYPE_LABELS, compare, configuration
from armbackup.contracts import (
    BackupError,
    BrowseArchive,
    JsonObject,
    digest,
    encode_json,
    is_in_progress_provisioning,
    object_value,
    utc_now,
)
from armbackup.pack_format import (
    compress_deterministic,
    decompress_bounded,
    is_pack_blob,
    pack_blob_name,
    read_pack_chunk,
    read_pack_full,
    run_id_from_pack_blob,
)
from armbackup.resource_profiles import restore_body, snapshot_tags
from armbackup.support import restore_omissions, restore_profile_reason

LOGGER = logging.getLogger(__name__)

CATALOG_HEAD = "catalog/v2/head.json"
CATALOG_MONTH_PREFIX = "catalog/v2/months"
LEGACY_RUN_MANIFEST_RE = re.compile(r"^runs/(\d{8}T\d{6}Z-[a-f0-9]{12})/manifest\.json$")


def _extract_created_at(raw: object) -> str:
    if not isinstance(raw, dict):
        return ""
    system_data = raw.get("systemData")
    for candidate in (
        raw.get("createdTime"),
        system_data.get("createdAt") if isinstance(system_data, dict) else None,
    ):
        if isinstance(candidate, str) and candidate.strip():
            try:
                return captured_time(candidate.strip(), "resource createdAt")
            except BackupError:
                continue
    return ""


def summarize_envelope_for_catalog(
    envelope: JsonObject,
    *,
    inventory_scope: str = "subscription",
    lab_id: str = "",
) -> JsonObject:
    """Extracts compact catalog & comparison metadata from a full resource envelope."""
    rid = str(envelope.get("resourceId", ""))
    rtype = str(envelope.get("resourceType", "")).lower()
    raw = object_value(envelope.get("raw"), "snapshot raw")
    tags = snapshot_tags(envelope)
    props = raw.get("properties") if isinstance(raw.get("properties"), dict) else {}
    prov_state = props.get("provisioningState") if isinstance(props, dict) else None

    valid_config = True
    invalid_reason = ""
    config_sha = ""
    try:
        cfg_body = configuration(raw, rtype)
        config_sha = digest(encode_json(cfg_body))
        if is_in_progress_provisioning(prov_state):
            valid_config = False
            invalid_reason = "History snapshot captured unstable provisioning"
    except BackupError as exc:
        valid_config = False
        invalid_reason = str(exc)

    blocked_reason = ""
    omitted_count = 0
    try:
        restore_body(raw, rtype)
        omitted_count = len(restore_omissions(raw, rtype))
        if inventory_scope != "lab":
            unsupported = restore_profile_reason(raw)
            if unsupported:
                raise BackupError(unsupported)
        elif tags.get("armbackupLab") != lab_id or tags.get("armbackupWorkload") != "true":
            raise BackupError("Restore requires an explicitly marked LAB workload")
    except BackupError as exc:
        blocked_reason = str(exc)

    customers = [tags["customer"]] if isinstance(tags.get("customer"), str) and tags["customer"] else []
    return {
        "resourceId": rid,
        "resourceIdKey": rid.lower(),
        "name": str(raw.get("name") or rid.rsplit("/", 1)[-1]),
        "resourceType": rtype,
        "typeLabel": TYPE_LABELS.get(rtype, rtype),
        "location": str(raw.get("location") or ""),
        "tags": dict(tags),
        "customers": customers,
        "createdAt": _extract_created_at(raw),
        "captureApiVersion": str(envelope.get("captureApiVersion", "")),
        "capturedAt": str(envelope.get("capturedAt", "")),
        "provisioningState": prov_state if isinstance(prov_state, str) else None,
        "configSha256": config_sha,
        "validConfig": valid_config,
        "invalidReason": invalid_reason,
        "restoreSupported": not blocked_reason,
        "blockedReason": blocked_reason,
        "omittedCount": omitted_count,
    }


def run_month_key(run_id: str, manifest: JsonObject | None = None) -> str:
    if len(run_id) >= 6 and run_id[:6].isdigit():
        year, month = run_id[:4], run_id[4:6]
        if "01" <= month <= "12":
            return f"{year}-{month}"
    for key in ("finishedAt", "startedAt"):
        ts = (manifest or {}).get(key)
        if isinstance(ts, str) and len(ts) >= 7 and re.match(r"^\d{4}-\d{2}", ts):
            return ts[:7]
    return "0000-00"


def month_blob_name(month: str) -> str:
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        raise BackupError(f"Invalid catalog month key: {month}")
    return f"{CATALOG_MONTH_PREFIX}/{month}.json.gz"


def build_run_catalog_entry(
    pack_data: JsonObject,
    *,
    pack_blob: str,
    pack_etag: str = "",
    pack_size: int = 0,
    inventory_scope: str = "subscription",
    lab_id: str = "",
) -> JsonObject:
    manifest = object_value(pack_data["manifest"], "pack manifest")
    run_id = str(manifest["runId"])
    verified = bool(pack_data.get("verified"))
    chunks_by_key = {
        str(chunk["resourceIdKey"]).lower(): chunk
        for chunk in pack_data.get("chunks", [])
    }
    envelopes_by_key = {
        str(env["resourceId"]).lower(): env
        for env in pack_data.get("envelopes", [])
    }

    resources_summary: list[JsonObject] = []
    for rid_key, chunk in sorted(chunks_by_key.items()):
        env = envelopes_by_key.get(rid_key)
        if env is not None:
            summary = summarize_envelope_for_catalog(
                env, inventory_scope=inventory_scope, lab_id=lab_id,
            )
        else:
            # Header already carries chunk summary fields when built via Backup.run.
            summary = {
                "resourceId": chunk["resourceId"],
                "resourceIdKey": rid_key,
                "name": chunk.get("name") or str(chunk["resourceId"]).rsplit("/", 1)[-1],
                "resourceType": str(chunk["resourceType"]).lower(),
                "typeLabel": chunk.get("typeLabel") or TYPE_LABELS.get(str(chunk["resourceType"]).lower(), str(chunk["resourceType"])),
                "location": chunk.get("location", ""),
                "tags": dict(chunk.get("tags") or {}),
                "customers": list(chunk.get("customers") or []),
                "createdAt": chunk.get("createdAt", ""),
                "captureApiVersion": str(chunk.get("captureApiVersion", "")),
                "capturedAt": str(chunk.get("capturedAt", "")),
                "provisioningState": chunk.get("provisioningState"),
                "configSha256": chunk.get("configSha256", ""),
                "validConfig": bool(chunk.get("validConfig", True)),
                "invalidReason": str(chunk.get("invalidReason", "")),
                "restoreSupported": bool(chunk.get("restoreSupported", False)),
                "blockedReason": str(chunk.get("blockedReason", "")),
                "omittedCount": int(chunk.get("omittedCount", 0)),
            }
        summary.update({
            "offset": int(chunk["offset"]),
            "length": int(chunk["length"]),
            "compressedSha256": str(chunk["compressedSha256"]),
            "envelopeSha256": str(chunk["envelopeSha256"]),
            "uncompressedBytes": int(chunk.get("uncompressedBytes", 0)),
        })
        resources_summary.append(summary)

    complete_doc = pack_data.get("complete")
    return {
        "runId": run_id,
        "formatVersion": 2,
        "month": run_month_key(run_id, manifest),
        "packBlob": pack_blob,
        "packEtag": pack_etag,
        "packSize": pack_size or int(pack_data.get("packSize", 0)),
        "kind": str(manifest.get("kind") or "manual"),
        "status": str(manifest.get("status") or "Incomplete"),
        "verified": verified,
        "partial": bool(manifest.get("partial")),
        "label": str(manifest.get("label") or ""),
        "startedAt": str(manifest.get("startedAt") or ""),
        "finishedAt": str(manifest.get("finishedAt") or ""),
        "capturedAt": str(manifest.get("finishedAt") or manifest.get("startedAt") or ""),
        "inventorySource": str(manifest.get("inventorySource") or ""),
        "selection": deepcopy(manifest.get("selection")),
        "selectionKey": selection_key(manifest),
        "captureFailures": list(manifest.get("captureFailures") or []),
        "discoveryFailures": list(manifest.get("discoveryFailures") or []),
        "absences": list(manifest.get("absences") or []),
        "logsIngestion": str(complete_doc.get("logsIngestion", "")) if isinstance(complete_doc, dict) else "",
        "resourceAttempts": [
            {"resourceId": entry["id"], "status": entry["status"]}
            for entry in manifest.get("resources", [])
            if isinstance(entry, dict) and isinstance(entry.get("id"), str)
        ] + [
            {"resourceId": entry["id"], "status": "Failed"}
            for entry in manifest.get("captureFailures", [])
            if isinstance(entry, dict) and isinstance(entry.get("id"), str)
        ],
        "resources": resources_summary,
        "error": str(pack_data.get("error") or ""),
    }


def _corrupt_pack_entry(run_id: str, pack_blob: str, pack_etag: str, pack_size: int, error: str) -> JsonObject:
    fallback_at = ""
    if len(run_id) >= 16 and re.match(r"^\d{8}T\d{6}Z", run_id[:16]):
        try:
            fallback_at = datetime.strptime(run_id[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")
        except ValueError:
            fallback_at = ""
    return {
        "runId": run_id,
        "formatVersion": 2,
        "month": run_month_key(run_id),
        "packBlob": pack_blob,
        "packEtag": pack_etag,
        "packSize": pack_size,
        "kind": "manual",
        "status": "IntegrityError",
        "verified": False,
        "partial": False,
        "label": "",
        "startedAt": fallback_at,
        "finishedAt": fallback_at,
        "capturedAt": fallback_at,
        "inventorySource": "",
        "selection": None,
        "selectionKey": None,
        "captureFailures": [],
        "discoveryFailures": [],
        "absences": [],
        "logsIngestion": "",
        "resourceAttempts": [],
        "resources": [],
        "error": error,
    }


class CatalogManager:
    """Manages catalog/v2/ segments, guarantees consistency with runs/v2/, and merges legacy v1."""

    def __init__(
        self,
        archive: BrowseArchive,
        *,
        inventory_scope: str = "subscription",
        lab_id: str = "",
    ) -> None:
        self.archive = archive
        self.inventory_scope = inventory_scope
        self.lab_id = lab_id
        self._mem_lock = threading.Lock()
        self._month_cache: dict[str, tuple[str, list[JsonObject]]] = {}

    def _read_head(self) -> tuple[JsonObject | None, str | None]:
        entry = self.archive.read_pointer(CATALOG_HEAD)
        if entry is None:
            return None, None
        raw, etag = entry
        try:
            doc = object_value(json.loads(raw), "catalog head")
            if (
                doc.get("schemaVersion") != 2
                or not isinstance(doc.get("months"), dict)
                or not isinstance(doc.get("packIndex"), dict)
            ):
                return None, etag
            return doc, etag
        except (ValueError, UnicodeError, BackupError):
            return None, etag

    def _read_month_segment(self, month: str, expected_sha256: str) -> list[JsonObject] | None:
        with self._mem_lock:
            cached = self._month_cache.get(month)
            if cached is not None and cached[0] == expected_sha256:
                return deepcopy(cached[1])
        blob_name = month_blob_name(month)
        entry = self.archive.read_pointer(blob_name)
        if entry is None:
            return None
        raw_gz, _ = entry
        if digest(raw_gz) != expected_sha256:
            return None
        try:
            decoded = decompress_bounded(raw_gz, f"catalog month {month}")
            doc = object_value(json.loads(decoded), f"catalog month {month}")
            runs = doc.get("runs")
            if doc.get("schemaVersion") != 2 or doc.get("month") != month or not isinstance(runs, list):
                return None
            typed_runs = [object_value(item, "catalog run") for item in runs]
        except (ValueError, UnicodeError, BackupError):
            return None
        with self._mem_lock:
            self._month_cache[month] = (expected_sha256, deepcopy(typed_runs))
        return typed_runs

    def _load_envelope_from_entry(
        self,
        run_entry: JsonObject,
        res_entry: JsonObject,
        envelope_cache: dict[str, JsonObject] | None = None,
    ) -> JsonObject:
        env_sha = str(res_entry.get("envelopeSha256", ""))
        if envelope_cache is not None and env_sha and env_sha in envelope_cache:
            return envelope_cache[env_sha]
        envelope = read_pack_chunk(
            self.archive,
            str(run_entry["packBlob"]),
            offset=int(res_entry["offset"]),
            length=int(res_entry["length"]),
            compressed_sha256=str(res_entry["compressedSha256"]),
            envelope_sha256=env_sha,
            expected_resource_id=str(res_entry["resourceId"]),
            expected_resource_type=str(res_entry["resourceType"]),
        )
        if envelope_cache is not None and env_sha:
            envelope_cache[env_sha] = envelope
        return envelope

    def _ensure_prev_diffs(
        self,
        ordered_runs: list[JsonObject],
        *,
        envelope_cache: dict[str, JsonObject] | None = None,
    ) -> set[str]:
        """Verifies and updates `prevDiff` links across ordered v2 runs, returning dirty month keys."""
        dirty_months: set[str] = set()
        last_valid: dict[str, tuple[JsonObject, JsonObject]] = {}

        for run in ordered_runs:
            if run.get("kind") == "safety" or not run.get("verified"):
                continue
            month = str(run["month"])
            for res in run.get("resources", []):
                rid_key = str(res["resourceIdKey"]).lower()
                old_pair = last_valid.get(rid_key)
                valid_current = bool(res.get("validConfig")) and not is_in_progress_provisioning(
                    res.get("provisioningState"),
                )
                expected_before_run = str(old_pair[0]["runId"]) if old_pair is not None else ""
                existing_prev = res.get("prevDiff")
                if (
                    isinstance(existing_prev, dict)
                    and existing_prev.get("beforeRunId") == expected_before_run
                    and (not valid_current or existing_prev.get("afterConfigSha256") == res.get("configSha256"))
                ):
                    if valid_current:
                        last_valid[rid_key] = (run, res)
                    continue

                before_at = str(old_pair[1].get("capturedAt") or "") if old_pair is not None else ""
                status = "unknown"
                diffs_count = 0
                truncated = False
                paths: list[str] = []
                reason = ""
                merged_customers = list(res.get("customers") or [])

                if not valid_current:
                    reason = str(res.get("invalidReason") or "History snapshot configuration is unverified")
                elif old_pair is not None:
                    old_run, old_res = old_pair
                    merged_customers = sorted(set(merged_customers) | set(old_res.get("customers") or []))
                    old_api = str(old_res.get("captureApiVersion") or "")
                    new_api = str(res.get("captureApiVersion") or "")
                    if old_api != new_api:
                        status = "unknown"
                        reason = "API 버전이 달라 비교할 수 없습니다."
                    elif (
                        res.get("configSha256")
                        and res.get("configSha256") == old_res.get("configSha256")
                    ):
                        status = "same"
                        reason = "비교 범위 내 동일"
                    else:
                        try:
                            old_env = self._load_envelope_from_entry(old_run, old_res, envelope_cache)
                            new_env = self._load_envelope_from_entry(run, res, envelope_cache)
                            comp = compare(
                                old_env,
                                {
                                    "status": "present",
                                    "raw": new_env["raw"],
                                    "apiVersion": new_env["captureApiVersion"],
                                },
                                str(res["resourceType"]),
                                complete=True,
                            )
                            status = str(comp["status"])
                            diffs_count = len(comp["diffs"])
                            truncated = bool(comp["truncated"])
                            paths = [str(item["path"]) for item in comp["diffs"][:3]]
                            reason = str(comp.get("reason") or "")
                        except BackupError as exc:
                            status = "unknown"
                            reason = str(exc)

                if old_pair is None:
                    kind = "baseline" if valid_current else "unknown"
                    if kind == "baseline" and not reason:
                        reason = "첫 검증된 형상 관측"
                else:
                    kind = (
                        "unchanged" if status == "same"
                        else "unknown" if status == "unknown"
                        else "changed"
                    )

                res["prevDiff"] = {
                    "beforeRunId": expected_before_run,
                    "beforeAt": before_at,
                    "afterConfigSha256": str(res.get("configSha256") or ""),
                    "kind": kind,
                    "status": status,
                    "propertyCount": diffs_count,
                    "truncated": truncated,
                    "paths": paths,
                    "reason": reason,
                    "customers": merged_customers,
                }
                dirty_months.add(month)
                if valid_current:
                    last_valid[rid_key] = (run, res)

        return dirty_months

    def _persist_locked(
        self,
        months_map: dict[str, list[JsonObject]],
        existing_head: JsonObject | None,
        head_etag: str | None,
        dirty_months: set[str],
    ) -> bool:
        new_months_meta: dict[str, JsonObject] = {}
        old_months_meta = (existing_head or {}).get("months") or {}
        pack_index: dict[str, JsonObject] = {}

        for month in sorted(months_map):
            runs = sorted(months_map[month], key=lambda item: str(item["runId"]))
            if not runs:
                if month in old_months_meta:
                    self.archive.delete_managed(month_blob_name(month))
                    with self._mem_lock:
                        self._month_cache.pop(month, None)
                continue
            for run in runs:
                pack_index[str(run["packBlob"])] = {
                    "runId": str(run["runId"]),
                    "month": month,
                    "size": int(run.get("packSize") or 0),
                    "etag": str(run.get("packEtag") or ""),
                }
            if month not in dirty_months and month in old_months_meta:
                new_months_meta[month] = old_months_meta[month]
                continue
            doc: JsonObject = {"schemaVersion": 2, "month": month, "runs": runs}
            raw_gz = compress_deterministic(encode_json(doc))
            sha = digest(raw_gz)
            blob_name = month_blob_name(month)
            if not self.archive.replace_mutable(blob_name, raw_gz, "*"):
                return False
            with self._mem_lock:
                self._month_cache[month] = (sha, deepcopy(runs))
            new_months_meta[month] = {"blob": blob_name, "sha256": sha, "runCount": len(runs)}

        for stale_month in set(old_months_meta) - set(new_months_meta):
            self.archive.delete_managed(month_blob_name(stale_month))
            with self._mem_lock:
                self._month_cache.pop(stale_month, None)

        head_doc: JsonObject = {
            "schemaVersion": 2,
            "updatedAt": utc_now(),
            "months": new_months_meta,
            "packIndex": pack_index,
        }
        return self.archive.replace_mutable(CATALOG_HEAD, encode_json(head_doc), head_etag)

    def reconcile(
        self,
        *,
        locked: bool = False,
        preloaded_packs: dict[str, JsonObject] | None = None,
        envelope_cache: dict[str, JsonObject] | None = None,
    ) -> list[JsonObject]:
        """Returns all v2 catalog runs sorted chronologically, self-healing any drift with runs/v2/."""
        pack_entries = [
            entry for entry in self.archive.list_entries("runs/v2", limit=50000)
            if is_pack_blob(str(entry["name"]))
        ]
        actual_by_blob = {str(entry["name"]): entry for entry in pack_entries}
        head, head_etag = self._read_head()

        months_map: dict[str, list[JsonObject]] = {}
        dirty_months: set[str] = set()
        needs_persist = False

        if not actual_by_blob:
            if head is not None and (head.get("packIndex") or head.get("months")):
                if locked:
                    self._persist_locked({}, head, head_etag, set())
                else:
                    try:
                        with self.archive.guard("catalog"):
                            fresh_head, fresh_etag = self._read_head()
                            self._persist_locked({}, fresh_head, fresh_etag, set())
                    except BackupError:
                        pass
            return []

        loaded_by_blob: dict[str, JsonObject] = {}
        if head is not None:
            months_meta = head.get("months") or {}
            all_segments_valid = True
            for month, meta in months_meta.items():
                if not isinstance(meta, dict) or not isinstance(meta.get("sha256"), str):
                    all_segments_valid = False
                    break
                seg_runs = self._read_month_segment(month, str(meta["sha256"]))
                if seg_runs is None:
                    all_segments_valid = False
                    break
                for run in seg_runs:
                    loaded_by_blob[str(run.get("packBlob", ""))] = run
            if not all_segments_valid:
                loaded_by_blob.clear()
                needs_persist = True
        else:
            needs_persist = True

        # Detect removed or modified packs vs actual runs/v2/ blobs.
        kept_runs: list[JsonObject] = []
        for pack_blob, actual in sorted(actual_by_blob.items()):
            actual_size = int(actual["size"])
            actual_etag = str(actual.get("etag") or "")
            existing = loaded_by_blob.get(pack_blob)
            if (
                existing is not None
                and int(existing.get("packSize") or 0) == actual_size
                and (not actual_etag or str(existing.get("packEtag") or "") == actual_etag)
            ):
                kept_runs.append(existing)
                continue

            needs_persist = True
            run_id = run_id_from_pack_blob(pack_blob)
            preloaded = (preloaded_packs or {}).get(pack_blob)
            try:
                pack_data = preloaded if preloaded is not None else read_pack_full(
                    self.archive, pack_blob, expected_run_id=run_id,
                )
                if envelope_cache is not None:
                    for env in pack_data.get("envelopes", []):
                        env_sha = digest(encode_json(env))
                        envelope_cache[env_sha] = env
                entry = build_run_catalog_entry(
                    pack_data,
                    pack_blob=pack_blob,
                    pack_etag=actual_etag,
                    pack_size=actual_size,
                    inventory_scope=self.inventory_scope,
                    lab_id=self.lab_id,
                )
            except BackupError as exc:
                entry = _corrupt_pack_entry(run_id, pack_blob, actual_etag, actual_size, str(exc))
            kept_runs.append(entry)
            dirty_months.add(str(entry["month"]))

        if len(loaded_by_blob) != len(kept_runs) or set(loaded_by_blob) != set(actual_by_blob):
            needs_persist = True
            for removed_blob in set(loaded_by_blob) - set(actual_by_blob):
                dirty_months.add(str(loaded_by_blob[removed_blob].get("month") or ""))

        def _sort_key(run: JsonObject) -> tuple[str, str]:
            ts = str(run.get("finishedAt") or run.get("startedAt") or "")
            try:
                norm = captured_time(ts, "catalog run") if ts else ""
            except BackupError:
                norm = ts
            return (norm, str(run.get("runId") or ""))

        ordered = sorted(kept_runs, key=_sort_key)
        diff_dirty = self._ensure_prev_diffs(ordered, envelope_cache=envelope_cache)
        if diff_dirty:
            dirty_months.update(diff_dirty)
            needs_persist = True

        for run in ordered:
            months_map.setdefault(str(run["month"]), []).append(run)

        if needs_persist:
            if locked:
                self._persist_locked(months_map, head, head_etag, dirty_months or set(months_map))
            else:
                try:
                    with self.archive.guard("catalog"):
                        fresh_head, fresh_etag = self._read_head()
                        self._persist_locked(
                            months_map, fresh_head, fresh_etag, dirty_months or set(months_map),
                        )
                except BackupError:
                    LOGGER.debug("Deferred catalog self-heal persistence while archive lock is busy")

        return ordered

    def record_pack(
        self,
        pack_blob: str,
        pack_bytes: bytes,
        *,
        locked: bool = True,
    ) -> JsonObject:
        """Verifies a newly written .pack buffer and updates the catalog immediately."""
        from armbackup.pack_format import verify_pack_bytes

        verified_pack = verify_pack_bytes(pack_bytes, pack_name=pack_blob)
        env_cache = {digest(encode_json(env)): env for env in verified_pack.get("envelopes", [])}
        runs = self.reconcile(
            locked=locked,
            preloaded_packs={pack_blob: verified_pack},
            envelope_cache=env_cache,
        )
        run_id = str(verified_pack["runId"])
        return next((item for item in runs if item["runId"] == run_id), verified_pack["manifest"])

    def remove_runs_from_catalog(self, run_ids: set[str], *, locked: bool = True) -> None:
        """Removes `run_ids` from catalog segments BEFORE deleting their `.pack` blobs."""
        if not run_ids:
            return
        head, head_etag = self._read_head()
        if head is None:
            return
        months_meta = head.get("months") or {}
        all_runs: list[JsonObject] = []
        dirty_months: set[str] = set()
        for month, meta in months_meta.items():
            if not isinstance(meta, dict) or not isinstance(meta.get("sha256"), str):
                continue
            seg_runs = self._read_month_segment(month, str(meta["sha256"]))
            if seg_runs is None:
                continue
            for run in seg_runs:
                if str(run.get("runId")) in run_ids:
                    dirty_months.add(month)
                else:
                    all_runs.append(run)
        if not dirty_months:
            return
        all_runs.sort(key=lambda item: (str(item.get("capturedAt") or ""), str(item.get("runId") or "")))
        dirty_months.update(self._ensure_prev_diffs(all_runs))
        months_map: dict[str, list[JsonObject]] = {}
        for run in all_runs:
            months_map.setdefault(str(run["month"]), []).append(run)
        if locked:
            self._persist_locked(months_map, head, head_etag, dirty_months)
        else:
            with self.archive.guard("catalog"):
                fresh_head, fresh_etag = self._read_head()
                self._persist_locked(months_map, fresh_head, fresh_etag, dirty_months)

    def legacy_v1_run_ids(self, names: set[str] | None = None) -> list[str]:
        """Discovers legacy v1 run IDs (`runs/<runId>/manifest.json`)."""
        if names is None:
            names = set(self.archive.names("runs", limit=10000))
        found: set[str] = set()
        for name in names:
            match = LEGACY_RUN_MANIFEST_RE.fullmatch(name)
            if match is not None:
                found.add(match.group(1))
        return sorted(found)

    def build_history_records(
        self,
        *,
        legacy_runs: list[JsonObject] | None = None,
        run_limit: int = 500,
    ) -> JsonObject:
        """Builds full change-history DTO from catalog summaries (+ any unmigrated legacy v1 runs)."""
        v2_runs = self.reconcile(locked=False)
        v2_ids = {str(item["runId"]) for item in v2_runs}

        # Convert any unmigrated legacy v1 runs (not already superseded by a v2 pack) into catalog shape.
        combined: list[JsonObject] = list(v2_runs)
        for leg in legacy_runs or []:
            manifest = leg.get("manifest") or {}
            run_id = str(manifest.get("runId") or "")
            if not run_id or run_id in v2_ids:
                continue
            combined.append(self._legacy_run_to_summary(leg))

        def _time_key(item: JsonObject) -> str:
            raw_ts = item.get("finishedAt") or item.get("startedAt") or item.get("capturedAt")
            return captured_time(raw_ts, "history run")

        total_non_safety = [item for item in combined if item.get("kind") != "safety"]
        ordered_all = sorted(combined, key=_time_key)
        window = ordered_all[-run_limit:] if run_limit > 0 else ordered_all

        # If legacy v1 runs are mixed in, ensure prevDiff across the merged sequence.
        if legacy_runs:
            self._recompute_mixed_prev_diffs(window)

        records: list[JsonObject] = []
        observations: list[JsonObject] = []
        warnings: list[str] = []
        last_seen_run_id: dict[str, str] = {}
        previous: JsonObject | None = None
        verified_runs = 0
        scope_changes = 0

        for run in window:
            if run.get("kind") == "safety":
                continue
            run_kind = str(run.get("kind") or "manual")
            run_id = str(run["runId"])
            run_at = _time_key(run)
            if not run.get("verified"):
                warnings.append(f"{run_id}: {run.get('error') or 'backup completion/integrity unverified'}")
                observations.append({
                    "runId": run_id,
                    "at": run_at,
                    "runKind": run_kind,
                    "verified": False,
                    "scopeChanged": False,
                })
                previous = None
                continue

            verified_runs += 1
            current_sel = run.get("selectionKey")
            comparable_inventory = (
                previous is not None
                and current_sel is not None
                and current_sel == previous.get("selectionKey")
            )
            changed_scope = previous is not None and not comparable_inventory
            if changed_scope:
                scope_changes += 1
            observations.append({
                "runId": run_id,
                "at": run_at,
                "runKind": run_kind,
                "verified": True,
                "scopeChanged": changed_scope,
            })

            prior_inventory = (
                {str(res["resourceIdKey"]).lower(): res for res in previous.get("resources", [])}
                if previous is not None else {}
            )
            current_inventory = {
                str(res["resourceIdKey"]).lower(): res for res in run.get("resources", [])
            }

            for rid_key, res in current_inventory.items():
                at = captured_time(res.get("capturedAt"), "history snapshot")
                prev_diff = object_value(res.get("prevDiff") or {}, "catalog prevDiff")
                old_run_id = last_seen_run_id.get(rid_key, "")
                before_run = str(prev_diff.get("beforeRunId") or "")
                before_at = str(prev_diff.get("beforeAt") or "")
                kind = str(prev_diff.get("kind") or "unknown")
                added = bool(comparable_inventory and rid_key not in prior_inventory)
                if kind == "baseline" and added:
                    kind = "inventory_added"

                valid_current = bool(res.get("validConfig")) and not is_in_progress_provisioning(
                    res.get("provisioningState"),
                )
                prev_run_id = str(previous["runId"]) if previous is not None else None
                obs_gap = bool(old_run_id and old_run_id != prev_run_id)
                if valid_current:
                    last_seen_run_id[rid_key] = run_id

                records.append({
                    "resourceId": res["resourceId"],
                    "name": res["name"],
                    "resourceType": res["resourceType"],
                    "typeLabel": res["typeLabel"],
                    "customers": list(prev_diff.get("customers") or res.get("customers") or []),
                    "id": digest(encode_json([run_id, rid_key, kind]))[:24],
                    "at": at,
                    "beforeAt": before_at,
                    "beforeRunId": before_run,
                    "afterRunId": run_id,
                    "runKind": run_kind,
                    "kind": kind,
                    "inventoryAdded": added,
                    "status": str(prev_diff.get("status") or "unknown"),
                    "propertyCount": int(prev_diff.get("propertyCount") or 0),
                    "truncated": bool(prev_diff.get("truncated")),
                    "paths": list(prev_diff.get("paths") or []),
                    "reason": str(prev_diff.get("reason") or ("첫 검증된 형상 관측" if kind == "baseline" else "")),
                    "observationGap": obs_gap,
                })

            if comparable_inventory and previous is not None:
                for rid_key in sorted(prior_inventory.keys() - current_inventory.keys()):
                    prior_res = prior_inventory[rid_key]
                    records.append({
                        "resourceId": prior_res["resourceId"],
                        "name": prior_res["name"],
                        "resourceType": prior_res["resourceType"],
                        "typeLabel": prior_res["typeLabel"],
                        "customers": list(prior_res.get("customers") or []),
                        "id": digest(encode_json([run_id, rid_key, "inventory_removed"]))[:24],
                        "at": run_at,
                        "beforeAt": captured_time(prior_res.get("capturedAt"), "inventory snapshot"),
                        "beforeRunId": str(previous["runId"]),
                        "afterRunId": run_id,
                        "runKind": run_kind,
                        "kind": "inventory_removed",
                        "inventoryAdded": False,
                        "status": "unknown",
                        "propertyCount": 0,
                        "truncated": False,
                        "paths": [],
                        "reason": "같은 대상 정책의 이후 백업 목록에 없습니다. 리소스 삭제를 확인한 기록은 아닙니다.",
                        "observationGap": False,
                    })
            previous = run

        return {
            "records": records,
            "observations": observations,
            "warnings": warnings,
            "verifiedRuns": verified_runs,
            "scopeChanges": scope_changes,
            "timestampMeaning": "later-backup-observation-not-operation-time",
            "totalRuns": len(total_non_safety),
            "historyLimited": len(total_non_safety) > run_limit,
            "runLimit": run_limit,
        }

    def _legacy_run_to_summary(self, leg: JsonObject) -> JsonObject:
        manifest = object_value(leg["manifest"], "legacy manifest")
        run_id = str(manifest["runId"])
        verified = bool(leg.get("verified"))
        resources_summary: list[JsonObject] = []
        envelopes_by_key: dict[str, JsonObject] = {}
        for env in leg.get("envelopes", []):
            summary = summarize_envelope_for_catalog(
                env, inventory_scope=self.inventory_scope, lab_id=self.lab_id,
            )
            envelopes_by_key[summary["resourceIdKey"]] = env
            summary["_legacyEnvelope"] = env
            resources_summary.append(summary)
        return {
            "runId": run_id,
            "formatVersion": 1,
            "month": run_month_key(run_id, manifest),
            "packBlob": "",
            "kind": str(manifest.get("kind") or "manual"),
            "status": str(manifest.get("status") or "Incomplete"),
            "verified": verified,
            "partial": bool(manifest.get("partial")),
            "label": str(manifest.get("label") or ""),
            "startedAt": str(manifest.get("startedAt") or ""),
            "finishedAt": str(manifest.get("finishedAt") or ""),
            "capturedAt": str(manifest.get("finishedAt") or manifest.get("startedAt") or ""),
            "selection": deepcopy(manifest.get("selection")),
            "selectionKey": selection_key(manifest),
            "resources": resources_summary,
            "error": str(leg.get("error") or ""),
        }

    def _recompute_mixed_prev_diffs(self, ordered_runs: list[JsonObject]) -> None:
        last_valid: dict[str, tuple[JsonObject, JsonObject]] = {}
        env_cache: dict[str, JsonObject] = {}
        for run in ordered_runs:
            if run.get("kind") == "safety" or not run.get("verified"):
                continue
            for res in run.get("resources", []):
                rid_key = str(res["resourceIdKey"]).lower()
                old_pair = last_valid.get(rid_key)
                valid_current = bool(res.get("validConfig")) and not is_in_progress_provisioning(
                    res.get("provisioningState"),
                )
                expected_before = str(old_pair[0]["runId"]) if old_pair is not None else ""
                existing_prev = res.get("prevDiff")
                if isinstance(existing_prev, dict) and existing_prev.get("beforeRunId") == expected_before:
                    if valid_current:
                        last_valid[rid_key] = (run, res)
                    continue
                before_at = str(old_pair[1].get("capturedAt") or "") if old_pair is not None else ""
                status = "unknown"
                diffs_count = 0
                truncated = False
                paths: list[str] = []
                reason = ""
                merged_customers = list(res.get("customers") or [])
                if not valid_current:
                    reason = str(res.get("invalidReason") or "History snapshot configuration is unverified")
                elif old_pair is not None:
                    old_run, old_res = old_pair
                    merged_customers = sorted(set(merged_customers) | set(old_res.get("customers") or []))
                    if str(old_res.get("captureApiVersion") or "") != str(res.get("captureApiVersion") or ""):
                        status = "unknown"
                        reason = "API 버전이 달라 비교할 수 없습니다."
                    elif res.get("configSha256") and res.get("configSha256") == old_res.get("configSha256"):
                        status = "same"
                        reason = "비교 범위 내 동일"
                    else:
                        old_env = old_res.get("_legacyEnvelope") or self._load_envelope_from_entry(old_run, old_res, env_cache)
                        new_env = res.get("_legacyEnvelope") or self._load_envelope_from_entry(run, res, env_cache)
                        comp = compare(
                            old_env,
                            {"status": "present", "raw": new_env["raw"], "apiVersion": new_env["captureApiVersion"]},
                            str(res["resourceType"]),
                            complete=True,
                        )
                        status = str(comp["status"])
                        diffs_count = len(comp["diffs"])
                        truncated = bool(comp["truncated"])
                        paths = [str(item["path"]) for item in comp["diffs"][:3]]
                        reason = str(comp.get("reason") or "")
                kind = (
                    ("baseline" if valid_current else "unknown")
                    if old_pair is None
                    else ("unchanged" if status == "same" else "unknown" if status == "unknown" else "changed")
                )
                res["prevDiff"] = {
                    "beforeRunId": expected_before,
                    "beforeAt": before_at,
                    "afterConfigSha256": str(res.get("configSha256") or ""),
                    "kind": kind,
                    "status": status,
                    "propertyCount": diffs_count,
                    "truncated": truncated,
                    "paths": paths,
                    "reason": reason,
                    "customers": merged_customers,
                }
                if valid_current:
                    last_valid[rid_key] = (run, res)


def has_v2_pack(archive: BrowseArchive, run_id: str) -> bool:
    try:
        blob = pack_blob_name(run_id)
    except BackupError:
        return False
    return archive.read_pointer(blob) is not None
