"""Storage Account lifecycle management for Configuration Vault (armbackup).

Provides three coordinated subsystems over BrowseArchive (BlobArchive / LocalArchive):
  1. InternalDataRetention  — Bounds UI view caches, expired plans/claims, job journals,
                              schedule-run logs, old policy revisions, orphan labels, and
                              agent memories without touching backup runs.
  2. DataMigrationManager   — Migrates legacy v1 multi-blob runs (`runs/<runId>/*`) into
                              verified v2 single-blob packs (`runs/v2/YYYY/MM/<runId>.pack`)
                              with mandatory read-back hash verification and catalog indexing.
  3. BackupRetentionManager — Applies GFS (daily/weekly/monthly) + safety/incomplete TTL
                              retention with min-verified, latest-per-resource, and pin
                              guardrails, updating the catalog BEFORE deleting `.pack` blobs
                              and optionally transitioning aged packs to Cool tier.
"""

from __future__ import annotations

import json
import logging
import re
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone

from armbackup.backup import new_run_id
from armbackup.catalog import (
    CATALOG_HEAD,
    LEGACY_RUN_MANIFEST_RE,
    CatalogManager,
    summarize_envelope_for_catalog,
)
from armbackup.config import keys
from armbackup.contracts import (
    BackupError,
    BrowseArchive,
    Events,
    JsonObject,
    digest,
    encode_json,
    object_value,
    utc_now,
)
from armbackup.pack_format import (
    PACK_VERSION,
    build_pack,
    is_pack_blob,
    pack_blob_name,
    read_pack_full,
)
from armbackup.recovery import pending_origin_runs, undecided

LOGGER = logging.getLogger(__name__)
KST = timezone(timedelta(hours=9), "KST")

RETENTION_POLICY_BLOB = "console/retention-policy.json"
STORAGE_FORMAT_BLOB = "console/storage-format.json"
MAINTENANCE_LATEST_BLOB = "console/maintenance/latest.json"
MIGRATIONS_PREFIX = "console/migrations"
PINS_PREFIX = "console/pins"

DEFAULT_INTERNAL_RETENTION: JsonObject = {
    "viewOrphanGraceMinutes": 15,
    "planRetentionHours": 24,
    "claimRetentionDays": 7,
    "jobRetentionDays": 90,
    "jobMaxCount": 100,
    "scheduleRunRetentionDays": 90,
    "configHistoryMaxRevisions": 10,
    "agentMemoryMaxCount": 200,
}

DEFAULT_BACKUP_RETENTION: JsonObject = {
    "dailyKeepDays": 30,
    "weeklyKeepDays": 90,
    "monthlyKeepDays": 365,
    "safetyKeepDays": 14,
    "incompleteKeepDays": 7,
    "minVerifiedRuns": 3,
    "protectLatestPerResource": True,
    "coolTierAfterDays": 30,
}

DEFAULT_RETENTION_POLICY: JsonObject = {
    "enabled": True,
    "internal": deepcopy(DEFAULT_INTERNAL_RETENTION),
    "backup": deepcopy(DEFAULT_BACKUP_RETENTION),
}


def _strict_int(data: JsonObject, field: str, low: int, high: int, label: str) -> int:
    val = data.get(field)
    if type(val) is not int or not low <= val <= high:
        raise BackupError(f"{label}.{field} must be an integer in {low}..{high}")
    return val


def _strict_bool(data: JsonObject, field: str, label: str) -> bool:
    val = data.get(field)
    if type(val) is not bool:
        raise BackupError(f"{label}.{field} must be boolean")
    return val


def validate_retention_policy(raw: object) -> JsonObject:
    doc = object_value(raw, "retention policy")
    keys(doc, {"enabled", "internal", "backup"}, "retention policy")
    enabled = _strict_bool(doc, "enabled", "retention")

    internal_raw = object_value(doc.get("internal"), "internal retention")
    keys(internal_raw, set(DEFAULT_INTERNAL_RETENTION), "internal retention")
    internal: JsonObject = {
        "viewOrphanGraceMinutes": _strict_int(internal_raw, "viewOrphanGraceMinutes", 5, 1440, "internal"),
        "planRetentionHours": _strict_int(internal_raw, "planRetentionHours", 1, 720, "internal"),
        "claimRetentionDays": _strict_int(internal_raw, "claimRetentionDays", 1, 365, "internal"),
        "jobRetentionDays": _strict_int(internal_raw, "jobRetentionDays", 1, 730, "internal"),
        "jobMaxCount": _strict_int(internal_raw, "jobMaxCount", 10, 2000, "internal"),
        "scheduleRunRetentionDays": _strict_int(internal_raw, "scheduleRunRetentionDays", 7, 730, "internal"),
        "configHistoryMaxRevisions": _strict_int(internal_raw, "configHistoryMaxRevisions", 1, 100, "internal"),
        "agentMemoryMaxCount": _strict_int(internal_raw, "agentMemoryMaxCount", 10, 2000, "internal"),
    }

    backup_raw = object_value(doc.get("backup"), "backup retention")
    keys(backup_raw, set(DEFAULT_BACKUP_RETENTION), "backup retention")
    daily = _strict_int(backup_raw, "dailyKeepDays", 1, 365, "backup")
    weekly = _strict_int(backup_raw, "weeklyKeepDays", daily, 730, "backup")
    monthly = _strict_int(backup_raw, "monthlyKeepDays", weekly, 3650, "backup")
    cool_days = _strict_int(backup_raw, "coolTierAfterDays", 0, 3650, "backup")
    if 0 < cool_days < 30:
        raise BackupError("backup.coolTierAfterDays must be 0 (disabled) or >= 30 to avoid early-deletion fees")
    backup: JsonObject = {
        "dailyKeepDays": daily,
        "weeklyKeepDays": weekly,
        "monthlyKeepDays": monthly,
        "safetyKeepDays": _strict_int(backup_raw, "safetyKeepDays", 1, 365, "backup"),
        "incompleteKeepDays": _strict_int(backup_raw, "incompleteKeepDays", 1, 90, "backup"),
        "minVerifiedRuns": _strict_int(backup_raw, "minVerifiedRuns", 1, 100, "backup"),
        "protectLatestPerResource": _strict_bool(backup_raw, "protectLatestPerResource", "backup"),
        "coolTierAfterDays": cool_days,
    }
    return {"enabled": enabled, "internal": internal, "backup": backup}


def read_retention_policy(archive: BrowseArchive) -> JsonObject:
    entry = archive.read_pointer(RETENTION_POLICY_BLOB)
    if entry is None:
        return {
            "policy": deepcopy(DEFAULT_RETENTION_POLICY),
            "revision": 0,
            "savedAt": "",
            "default": True,
        }
    doc = object_value(json.loads(entry[0]), "stored retention policy")
    rev = doc.get("revision")
    if type(rev) is not int or rev < 1:
        raise BackupError("Stored retention policy revision is invalid")
    return {
        "policy": validate_retention_policy(doc.get("policy")),
        "revision": rev,
        "savedAt": str(doc.get("savedAt") or ""),
        "default": False,
    }


def write_retention_policy(archive: BrowseArchive, policy: JsonObject, operation_id: str) -> JsonObject:
    validated = validate_retention_policy(policy)
    existing = archive.read_pointer(RETENTION_POLICY_BLOB)
    prev_rev = 0
    prev_etag: str | None = None
    if existing is not None:
        prev_doc = object_value(json.loads(existing[0]), "stored retention policy")
        if type(prev_doc.get("revision")) is not int:
            raise BackupError("Stored retention policy revision is invalid")
        prev_rev = int(prev_doc["revision"])
        prev_etag = existing[1]
    revision = prev_rev + 1
    saved_at = utc_now()
    payload = encode_json({
        "schemaVersion": 1,
        "policy": validated,
        "revision": revision,
        "savedAt": saved_at,
        "operationId": operation_id,
    })
    if not archive.replace_mutable(RETENTION_POLICY_BLOB, payload, prev_etag):
        raise BackupError("Retention policy changed concurrently; reload and retry")
    return {"policy": validated, "revision": revision, "savedAt": saved_at, "default": False}


def _parse_iso(value: object, fallback: datetime | None = None) -> datetime | None:
    if isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                return dt.astimezone(UTC)
        except ValueError:
            pass
    return fallback


class InternalDataRetention:
    """Manages retention of operational & cache blobs under `console/` (never touches backups)."""

    def __init__(self, archive: BrowseArchive) -> None:
        self.archive = archive

    def evaluate(
        self,
        internal_policy: JsonObject,
        *,
        now: datetime,
        active_job_ids: set[str] | None = None,
        known_run_ids: set[str] | None = None,
    ) -> JsonObject:
        active_jobs = {jid.lower() for jid in (active_job_ids or set())}
        console_entries = self.archive.list_entries("console", limit=50000)
        by_name = {str(item["name"]): item for item in console_entries}

        candidates: dict[str, list[JsonObject]] = {
            "viewCache": [],
            "plansAndClaims": [],
            "operationJournal": [],
            "scheduleHistory": [],
            "configRevisions": [],
            "orphanMetadata": [],
            "agentMemory": [],
        }
        kept_counts: dict[str, int] = {key: 0 for key in candidates}

        # 1. console/views/* (keep pointers + active markers/objects + grace window)
        grace_cutoff = now - timedelta(minutes=int(internal_policy["viewOrphanGraceMinutes"]))
        protected_view_blobs: set[str] = set()
        for name in by_name:
            if name.startswith("console/views/heads/"):
                protected_view_blobs.add(name)
                ptr = self.archive.read_pointer(name)
                if ptr is None:
                    continue
                try:
                    head_doc = object_value(json.loads(ptr[0]), "view head")
                    marker_name = str(head_doc.get("marker") or "")
                    if marker_name:
                        protected_view_blobs.add(marker_name)
                        m_ptr = self.archive.read_pointer(marker_name)
                        if m_ptr is not None:
                            m_doc = object_value(json.loads(m_ptr[0]), "view marker")
                            sha = str(m_doc.get("sha256") or "")
                            if len(sha) == 64:
                                protected_view_blobs.add(f"console/views/objects/{sha}.json")
                except (ValueError, UnicodeError, BackupError):
                    continue
            elif name.startswith("console/views/status/"):
                protected_view_blobs.add(name)

        for name, entry in by_name.items():
            if not name.startswith("console/views/"):
                continue
            if name in protected_view_blobs:
                kept_counts["viewCache"] += 1
                continue
            mod = _parse_iso(entry.get("lastModified"))
            if mod is not None and mod > grace_cutoff:
                kept_counts["viewCache"] += 1
                continue
            candidates["viewCache"].append(entry)

        # 2. console/plans/, console/bundle-plans/, console/claims/, console/bundle-claims/
        plan_cutoff = now - timedelta(hours=int(internal_policy["planRetentionHours"]))
        claim_cutoff = now - timedelta(days=int(internal_policy["claimRetentionDays"]))
        kept_plan_ids: set[str] = set()
        for prefix in ("console/plans/", "console/bundle-plans/"):
            for name, entry in by_name.items():
                if not name.startswith(prefix) or not name.endswith(".json"):
                    continue
                plan_id = name[len(prefix):-5].lower()
                mod = _parse_iso(entry.get("lastModified"))
                created = mod
                try:
                    p_doc = object_value(json.loads(self.archive.get(name)), "stored plan")
                    created = _parse_iso(p_doc.get("createdAt"), mod)
                except (ValueError, UnicodeError, BackupError):
                    pass
                if created is not None and created <= plan_cutoff:
                    candidates["plansAndClaims"].append(entry)
                else:
                    kept_plan_ids.add(plan_id)
                    kept_counts["plansAndClaims"] += 1

        for prefix in ("console/claims/", "console/bundle-claims/"):
            for name, entry in by_name.items():
                if not name.startswith(prefix) or not name.endswith(".json"):
                    continue
                claim_id = name[len(prefix):-5].lower()
                mod = _parse_iso(entry.get("lastModified"))
                if claim_id not in kept_plan_ids and mod is not None and mod <= claim_cutoff:
                    candidates["plansAndClaims"].append(entry)
                else:
                    kept_counts["plansAndClaims"] += 1

        # 3. console/jobs/<jobId>/*
        job_cutoff = now - timedelta(days=int(internal_policy["jobRetentionDays"]))
        job_max = int(internal_policy["jobMaxCount"])
        jobs_grouped: dict[str, list[JsonObject]] = {}
        for name, entry in by_name.items():
            if not name.startswith("console/jobs/"):
                continue
            parts = name.split("/")
            if len(parts) >= 3:
                jobs_grouped.setdefault(parts[2], []).append(entry)

        sortable_jobs: list[tuple[datetime, str, list[JsonObject], bool]] = []
        recent_inflight_cutoff = now - timedelta(hours=2)
        for job_id, job_blobs in jobs_grouped.items():
            has_finished = any(str(b["name"]).endswith("/finished.json") for b in job_blobs)
            latest_mod = max(
                (_parse_iso(b.get("lastModified")) or datetime.min.replace(tzinfo=UTC))
                for b in job_blobs
            )
            protected = (
                job_id.lower() in active_jobs
                or undecided({str(b["name"]).rsplit("/", 1)[1] for b in job_blobs})
                or (not has_finished and latest_mod > recent_inflight_cutoff)
            )
            sortable_jobs.append((latest_mod, job_id, job_blobs, protected))

        sortable_jobs.sort(key=lambda item: (item[0], item[1]), reverse=True)
        non_protected_seen = 0
        for latest_mod, _, job_blobs, protected in sortable_jobs:
            if protected:
                kept_counts["operationJournal"] += len(job_blobs)
                continue
            non_protected_seen += 1
            if non_protected_seen <= job_max and latest_mod > job_cutoff:
                kept_counts["operationJournal"] += len(job_blobs)
            else:
                candidates["operationJournal"].extend(job_blobs)

        # 4. console/schedule-runs/<YYYY-MM-DD>-*
        sched_cutoff_date = (
            now.astimezone(KST) - timedelta(days=int(internal_policy["scheduleRunRetentionDays"]))
        ).strftime("%Y-%m-%d")
        today_kst = now.astimezone(KST).strftime("%Y-%m-%d")
        for name, entry in by_name.items():
            if not name.startswith("console/schedule-runs/"):
                continue
            tail = name[len("console/schedule-runs/"):]
            day_match = re.match(r"^(\d{4}-\d{2}-\d{2})-", tail)
            if day_match and day_match.group(1) < sched_cutoff_date and day_match.group(1) != today_kst:
                candidates["scheduleHistory"].append(entry)
            else:
                kept_counts["scheduleHistory"] += 1

        # 5. console/policies/* and console/schedule-settings/*
        max_revs = int(internal_policy["configHistoryMaxRevisions"])
        for folder in ("console/policies/", "console/schedule-settings/"):
            rev_items: list[tuple[int, str, JsonObject]] = []
            for name, entry in by_name.items():
                if not name.startswith(folder) or not name.endswith(".json"):
                    continue
                try:
                    doc = object_value(json.loads(self.archive.get(name)), "config revision")
                    rev = int(doc.get("revision") or 0)
                    saved_at = str(doc.get("savedAt") or entry.get("lastModified") or "")
                except (ValueError, UnicodeError, BackupError):
                    kept_counts["configRevisions"] += 1
                    continue
                rev_items.append((rev, saved_at, entry))
            rev_items.sort(key=lambda item: (item[0], item[1]), reverse=True)
            for idx, (_, _, entry) in enumerate(rev_items):
                if idx == 0 or idx < max_revs:
                    kept_counts["configRevisions"] += 1
                else:
                    candidates["configRevisions"].append(entry)

        # 6. console/labels/* (orphan labels or labels superseded by v2 packs) and console/migrations/*
        if known_run_ids is None:
            run_names = set(self.archive.names("runs", limit=10000))
            v1_ids = {
                m.group(1)
                for n in run_names
                for m in [LEGACY_RUN_MANIFEST_RE.fullmatch(n)]
                if m is not None
            }
        else:
            v1_ids = set(known_run_ids)

        label_grace = now - timedelta(hours=1)
        for name, entry in by_name.items():
            if not name.startswith("console/labels/") or not name.endswith(".json"):
                continue
            run_id = name[len("console/labels/"):-5]
            mod = _parse_iso(entry.get("lastModified"))
            if run_id not in v1_ids and (mod is None or mod <= label_grace):
                candidates["orphanMetadata"].append(entry)
            else:
                kept_counts["orphanMetadata"] += 1

        mig_entries = [
            entry for name, entry in by_name.items()
            if name.startswith(f"{MIGRATIONS_PREFIX}/") and name.endswith(".json")
        ]
        mig_entries.sort(key=lambda item: str(item.get("lastModified") or ""), reverse=True)
        for idx, entry in enumerate(mig_entries):
            if idx < 20:
                kept_counts["orphanMetadata"] += 1
            else:
                candidates["orphanMetadata"].append(entry)

        # 7. console/agent-memory/* and console/agent-plans/*
        mem_max = int(internal_policy["agentMemoryMaxCount"])
        mem_entries = [
            entry for name, entry in by_name.items()
            if name.startswith("console/agent-memory/") and name.endswith(".json")
        ]
        mem_entries.sort(key=lambda item: str(item.get("lastModified") or ""), reverse=True)
        for idx, entry in enumerate(mem_entries):
            if idx < mem_max:
                kept_counts["agentMemory"] += 1
            else:
                candidates["agentMemory"].append(entry)

        # Keep latest generation per blueprint + up to mem_max recent plan cache snapshots
        plan_cache_entries = [
            entry for name, entry in by_name.items()
            if name.startswith("console/agent-plans/cache/") and name.endswith(".json")
        ]
        plan_cache_entries.sort(key=lambda item: str(item.get("lastModified") or ""), reverse=True)
        for idx, entry in enumerate(plan_cache_entries):
            if idx < mem_max:
                kept_counts["agentMemory"] += 1
            else:
                candidates["agentMemory"].append(entry)

        bp_groups: dict[str, list[JsonObject]] = {}
        for name, entry in by_name.items():
            if name.startswith("console/agent-plans/blueprints/") and name.endswith(".json"):
                parts = name.split("/")
                bkey = parts[3] if len(parts) >= 5 else name
                bp_groups.setdefault(bkey, []).append(entry)
        for group_items in bp_groups.values():
            group_items.sort(key=lambda item: str(item.get("name") or ""), reverse=True)
            for idx, entry in enumerate(group_items):
                if idx < 5:
                    kept_counts["agentMemory"] += 1
                else:
                    candidates["agentMemory"].append(entry)

        categories: list[JsonObject] = []
        all_to_delete: list[JsonObject] = []
        for cat, items in candidates.items():
            cat_bytes = sum(int(item["size"]) for item in items)
            all_to_delete.extend(items)
            categories.append({
                "category": cat,
                "candidateCount": len(items),
                "candidateBytes": cat_bytes,
                "keptCount": kept_counts[cat],
                "samplePaths": [str(item["name"]) for item in items[:5]],
            })

        return {
            "totalConsoleBlobs": len(console_entries),
            "totalConsoleBytes": sum(int(item["size"]) for item in console_entries),
            "candidateCount": len(all_to_delete),
            "candidateBytes": sum(int(item["size"]) for item in all_to_delete),
            "categories": categories,
            "_entriesToDelete": all_to_delete,
        }


class BackupRetentionManager:
    """Evaluates GFS + safety/incomplete TTL retention with guardrails over backup runs."""

    def __init__(self, archive: BrowseArchive, catalog: CatalogManager) -> None:
        self.archive = archive
        self.catalog = catalog

    def pinned_run_ids(self) -> set[str]:
        entries = self.archive.list_entries(PINS_PREFIX, limit=5000)
        pinned: set[str] = set()
        for entry in entries:
            name = str(entry["name"])
            if name.startswith(f"{PINS_PREFIX}/") and name.endswith(".json"):
                pinned.add(name[len(PINS_PREFIX) + 1:-5])
        return pinned

    def set_pin(self, run_id: str, pinned: bool) -> JsonObject:
        if not re.fullmatch(r"\d{8}T\d{6}Z-[a-f0-9]{12}", run_id):
            raise BackupError("Invalid backup run ID")
        pin_blob = f"{PINS_PREFIX}/{run_id}.json"
        if pinned:
            if self.archive.read_pointer(pin_blob) is None:
                self.archive.put(pin_blob, encode_json({"runId": run_id, "pinnedAt": utc_now()}))
        else:
            self.archive.delete_managed(pin_blob)
        return {"runId": run_id, "pinned": pinned}

    def evaluate(
        self,
        backup_policy: JsonObject,
        *,
        now: datetime,
    ) -> JsonObject:
        pinned_ids = self.pinned_run_ids()
        undecided_ids = pending_origin_runs(self.archive)
        v2_runs = self.catalog.reconcile(locked=False)
        v2_ids = {str(item["runId"]) for item in v2_runs}

        # Include unmigrated v1 runs so retention manages both formats uniformly.
        run_entries = self.archive.list_entries("runs", limit=50000)
        v1_blobs_by_run: dict[str, list[JsonObject]] = {}
        for entry in run_entries:
            name = str(entry["name"])
            if name.startswith("runs/v2/"):
                continue
            parts = name.split("/")
            if len(parts) >= 3 and re.fullmatch(r"\d{8}T\d{6}Z-[a-f0-9]{12}", parts[1]):
                v1_blobs_by_run.setdefault(parts[1], []).append(entry)

        unified_runs: list[JsonObject] = []
        for run in v2_runs:
            unified_runs.append({
                "runId": str(run["runId"]),
                "formatVersion": 2,
                "kind": str(run.get("kind") or "manual"),
                "verified": bool(run.get("verified")),
                "capturedAt": str(run.get("capturedAt") or run.get("startedAt") or ""),
                "packBlob": str(run.get("packBlob") or ""),
                "bytes": int(run.get("packSize") or 0),
                "blobs": [str(run["packBlob"])] if run.get("packBlob") else [],
                "resourceKeys": [str(res["resourceIdKey"]).lower() for res in run.get("resources", [])],
            })

        for run_id, blobs in sorted(v1_blobs_by_run.items()):
            if run_id in v2_ids:
                continue
            manifest_name = f"runs/{run_id}/manifest.json"
            complete_name = f"runs/{run_id}/COMPLETE.json"
            blob_names = {str(b["name"]) for b in blobs}
            kind = "manual"
            verified = False
            captured_at = ""
            res_keys: list[str] = []
            if manifest_name in blob_names:
                try:
                    m_raw = self.archive.get(manifest_name)
                    m_doc = object_value(json.loads(m_raw), "v1 manifest")
                    kind = str(m_doc.get("kind") or "manual")
                    captured_at = str(m_doc.get("finishedAt") or m_doc.get("startedAt") or "")
                    if complete_name in blob_names and m_doc.get("status") == "Captured":
                        c_doc = object_value(json.loads(self.archive.get(complete_name)), "v1 complete")
                        verified = c_doc.get("runId") == run_id and c_doc.get("manifestSha256") == digest(m_raw)
                    res_keys = [
                        str(r["id"]).lower()
                        for r in m_doc.get("resources", [])
                        if isinstance(r, dict) and r.get("status") == "Captured" and isinstance(r.get("id"), str)
                    ]
                except (ValueError, UnicodeError, BackupError):
                    verified = False
            if not captured_at and len(run_id) >= 16:
                try:
                    captured_at = datetime.strptime(run_id[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")
                except ValueError:
                    captured_at = ""
            unified_runs.append({
                "runId": run_id,
                "formatVersion": 1,
                "kind": kind,
                "verified": verified,
                "capturedAt": captured_at,
                "packBlob": "",
                "bytes": sum(int(b["size"]) for b in blobs),
                "blobs": sorted(blob_names),
                "resourceKeys": res_keys,
            })

        def _run_dt(item: JsonObject) -> datetime:
            parsed = _parse_iso(item.get("capturedAt"))
            if parsed is not None:
                return parsed
            rid = str(item["runId"])
            if len(rid) >= 16 and rid[:8].isdigit():
                try:
                    return datetime.strptime(rid[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
                except ValueError:
                    pass
            return now

        unified_runs.sort(key=lambda item: (_run_dt(item), str(item["runId"])), reverse=True)

        daily_days = int(backup_policy["dailyKeepDays"])
        weekly_days = int(backup_policy["weeklyKeepDays"])
        monthly_days = int(backup_policy["monthlyKeepDays"])
        safety_days = int(backup_policy["safetyKeepDays"])
        incomplete_days = int(backup_policy["incompleteKeepDays"])
        min_verified = int(backup_policy["minVerifiedRuns"])
        protect_latest_res = bool(backup_policy["protectLatestPerResource"])
        cool_after_days = int(backup_policy["coolTierAfterDays"])

        # Precompute guardrails across verified normal runs (newest-first).
        verified_normal = [r for r in unified_runs if r["verified"] and r["kind"] != "safety"]
        min_keep_ids = {str(r["runId"]) for r in verified_normal[:min_verified]}
        latest_resource_owner_ids: set[str] = set()
        if protect_latest_res:
            seen_resources: set[str] = set()
            for r in verified_normal:
                new_res = set(r["resourceKeys"]) - seen_resources
                if new_res:
                    latest_resource_owner_ids.add(str(r["runId"]))
                    seen_resources.update(new_res)

        seen_weeks: set[tuple[int, int]] = set()
        seen_months: set[tuple[int, int]] = set()
        decisions: list[JsonObject] = []
        expired_runs: list[JsonObject] = []
        kept_runs: list[JsonObject] = []

        for r in unified_runs:
            run_id = str(r["runId"])
            dt = _run_dt(r)
            age_seconds = max(0.0, (now - dt).total_seconds())
            age_days = age_seconds / 86400.0
            kst_dt = dt.astimezone(KST)

            keep = True
            reason = "daily"

            if run_id in pinned_ids:
                keep, reason = True, "pinned"
            elif run_id in undecided_ids:
                keep, reason = True, "recovery-pending"
            elif not r["verified"]:
                if age_seconds <= 7200:
                    keep, reason = True, "recent-grace"
                elif age_days <= incomplete_days:
                    keep, reason = True, "incomplete-window"
                else:
                    keep, reason = False, "incomplete-expired"
            elif r["kind"] == "safety":
                if age_days <= safety_days:
                    keep, reason = True, "safety-window"
                else:
                    keep, reason = False, "safety-expired"
            else:
                # Verified normal backup: GFS evaluation + guardrails.
                # Partial/single-item bundle backups keep daily retention and per-resource latest
                # guardrails without displacing weekly/monthly full-backup archive slots.
                if age_days <= daily_days:
                    keep, reason = True, "daily"
                elif r["kind"] == "bundle":
                    keep, reason = False, "bundle-daily-expired"
                elif age_days <= weekly_days:
                    iso_year, iso_week, _ = kst_dt.isocalendar()
                    week_key = (iso_year, iso_week)
                    if week_key not in seen_weeks:
                        seen_weeks.add(week_key)
                        keep, reason = True, "weekly"
                    else:
                        keep, reason = False, "weekly-superseded"
                elif age_days <= monthly_days:
                    month_key = (kst_dt.year, kst_dt.month)
                    if month_key not in seen_months:
                        seen_months.add(month_key)
                        keep, reason = True, "monthly"
                    else:
                        keep, reason = False, "monthly-superseded"
                else:
                    keep, reason = False, "expired-beyond-monthly"

                if not keep:
                    if run_id in min_keep_ids:
                        keep, reason = True, "min-verified-guardrail"
                    elif run_id in latest_resource_owner_ids:
                        keep, reason = True, "latest-per-resource"

            record: JsonObject = {
                "runId": run_id,
                "formatVersion": r["formatVersion"],
                "kind": r["kind"],
                "verified": r["verified"],
                "capturedAt": r["capturedAt"],
                "ageDays": round(age_days, 1),
                "bytes": r["bytes"],
                "keep": keep,
                "reason": reason,
                "packBlob": r["packBlob"],
                "blobs": r["blobs"],
            }
            decisions.append(record)
            if keep:
                kept_runs.append(record)
            else:
                expired_runs.append(record)

        # Evaluate Cool tier transitions for kept v2 packs.
        v2_tier_by_blob = {
            str(entry["name"]): str(entry.get("tier") or "")
            for entry in run_entries
            if is_pack_blob(str(entry["name"]))
        }
        cool_candidates: list[str] = []
        if cool_after_days >= 30:
            for kept in kept_runs:
                p_blob = str(kept.get("packBlob") or "")
                if (
                    p_blob
                    and float(kept["ageDays"]) >= cool_after_days
                    and v2_tier_by_blob.get(p_blob, "") not in {"Cool", "Cold", "Archive"}
                ):
                    cool_candidates.append(p_blob)

        return {
            "totalRuns": len(unified_runs),
            "keptRunCount": len(kept_runs),
            "expiredRunCount": len(expired_runs),
            "expiredBlobCount": sum(len(item["blobs"]) for item in expired_runs),
            "expiredBytes": sum(int(item["bytes"]) for item in expired_runs),
            "coolTierCandidateCount": len(cool_candidates),
            "pinnedRunCount": len(pinned_ids),
            "expiredRuns": [
                {k: v for k, v in item.items() if k != "blobs"}
                for item in expired_runs[:50]
            ],
            "protectedRuns": [
                {k: v for k, v in item.items() if k != "blobs"}
                for item in kept_runs
                if item["reason"] in {"pinned", "min-verified-guardrail", "latest-per-resource"}
            ][:50],
            "_expiredInternal": expired_runs,
            "_coolCandidates": cool_candidates,
        }


class DataMigrationManager:
    """Migrates legacy v1 backup directories to verified v2 `.pack` files + catalog."""

    def __init__(
        self,
        archive: BrowseArchive,
        catalog: CatalogManager,
        *,
        inventory_scope: str = "subscription",
        lab_id: str = "",
    ) -> None:
        self.archive = archive
        self.catalog = catalog
        self.inventory_scope = inventory_scope
        self.lab_id = lab_id

    def format_status(self) -> JsonObject:
        run_entries = self.archive.list_entries("runs", limit=50000)
        v2_entries = [e for e in run_entries if is_pack_blob(str(e["name"]))]
        v1_entries = [e for e in run_entries if not str(e["name"]).startswith("runs/v2/")]
        v1_run_ids = {
            m.group(1)
            for e in v1_entries
            for m in [LEGACY_RUN_MANIFEST_RE.fullmatch(str(e["name"]))]
            if m is not None
        }
        head = self.archive.read_pointer(CATALOG_HEAD)
        catalog_months = 0
        catalog_healthy = len(v2_entries) == 0
        if head is not None:
            try:
                head_doc = object_value(json.loads(head[0]), "catalog head")
                months_dict = head_doc.get("months")
                pack_idx = head_doc.get("packIndex")
                if isinstance(months_dict, dict) and isinstance(pack_idx, dict):
                    catalog_months = len(months_dict)
                    catalog_healthy = set(pack_idx) == {str(e["name"]) for e in v2_entries}
            except (ValueError, UnicodeError, BackupError):
                catalog_healthy = False

        fmt_ptr = self.archive.read_pointer(STORAGE_FORMAT_BLOB)
        last_migrated_at = ""
        if fmt_ptr is not None:
            try:
                fmt_doc = object_value(json.loads(fmt_ptr[0]), "storage format")
                last_migrated_at = str(fmt_doc.get("lastMigratedAt") or "")
            except (ValueError, UnicodeError, BackupError):
                pass

        return {
            "currentFormatVersion": PACK_VERSION,
            "minReadableVersion": 1,
            "v2RunCount": len(v2_entries),
            "v2Bytes": sum(int(e["size"]) for e in v2_entries),
            "legacyV1RunCount": len(v1_run_ids),
            "legacyV1BlobCount": len(v1_entries),
            "legacyV1Bytes": sum(int(e["size"]) for e in v1_entries),
            "catalogHealthy": catalog_healthy,
            "catalogMonthCount": catalog_months,
            "lastMigratedAt": last_migrated_at,
        }

    def run(self, *, dry_run: bool = False, prune_legacy: bool = True) -> JsonObject:
        run_entries = self.archive.list_entries("runs", limit=50000)
        by_name = {str(e["name"]): e for e in run_entries}
        label_entries = {str(e["name"]): e for e in self.archive.list_entries("console/labels", limit=10000)}

        v1_blobs_by_run: dict[str, list[str]] = {}
        for name in by_name:
            if name.startswith("runs/v2/"):
                continue
            parts = name.split("/")
            if len(parts) >= 3 and re.fullmatch(r"\d{8}T\d{6}Z-[a-f0-9]{12}", parts[1]):
                v1_blobs_by_run.setdefault(parts[1], []).append(name)

        legacy_run_ids = sorted(v1_blobs_by_run)
        migrated_runs: list[str] = []
        already_packed_runs: list[str] = []
        skipped_corrupt: list[JsonObject] = []
        deleted_legacy_blobs = 0
        legacy_bytes_total = 0
        v2_bytes_written = 0

        def _inspect_v1_run(run_id: str) -> tuple[JsonObject, list[JsonObject], JsonObject | None, JsonObject | None]:
            root = f"runs/{run_id}"
            manifest_name = f"{root}/manifest.json"
            if manifest_name not in by_name:
                raise BackupError("Missing v1 manifest.json")
            manifest_raw = self.archive.get(manifest_name)
            manifest = object_value(json.loads(manifest_raw), "v1 manifest")
            if manifest.get("runId") != run_id or manifest.get("schemaVersion") != 1:
                raise BackupError("v1 manifest runId or schemaVersion mismatch")

            label_blob = f"console/labels/{run_id}.json"
            if not manifest.get("label") and label_blob in label_entries:
                l_doc = object_value(json.loads(self.archive.get(label_blob)), "v1 label")
                lbl = l_doc.get("label", "")
                if isinstance(lbl, str) and lbl:
                    manifest["label"] = lbl

            discovery_name = f"{root}/discovery.json"
            discovery = (
                object_value(json.loads(self.archive.get(discovery_name)), "v1 discovery")
                if discovery_name in by_name else None
            )

            complete_name = f"{root}/COMPLETE.json"
            complete: JsonObject | None = None
            if complete_name in by_name:
                c_doc = object_value(json.loads(self.archive.get(complete_name)), "v1 complete")
                if (
                    c_doc.get("runId") != run_id
                    or c_doc.get("manifestSha256") != digest(manifest_raw)
                    or manifest.get("status") != "Captured"
                ):
                    raise BackupError("v1 COMPLETE.json hash mismatch against manifest.json")
                complete = c_doc

            envelopes: list[JsonObject] = []
            for entry in manifest.get("resources", []):
                entry_obj = object_value(entry, "v1 manifest resource")
                if entry_obj.get("status") != "Captured":
                    continue
                rid = str(entry_obj.get("id", ""))
                expected_blob = f"{root}/resources/{digest(rid.lower().encode())}.json"
                if entry_obj.get("blob") != expected_blob or expected_blob not in by_name:
                    raise BackupError(f"Missing or mismatched v1 snapshot blob for {rid}")
                raw_snap = self.archive.get(expected_blob)
                if digest(raw_snap) != entry_obj.get("sha256"):
                    raise BackupError(f"v1 snapshot SHA-256 mismatch for {rid}")
                env = object_value(json.loads(raw_snap), "v1 snapshot")
                envelopes.append(env)

            return manifest, envelopes, complete, discovery

        if dry_run:
            for run_id in legacy_run_ids:
                run_blobs = v1_blobs_by_run[run_id]
                label_blob = f"console/labels/{run_id}.json"
                run_bytes = sum(int(by_name[b]["size"]) for b in run_blobs) + (
                    int(label_entries[label_blob]["size"]) if label_blob in label_entries else 0
                )
                pack_target = pack_blob_name(run_id)
                if pack_target in by_name:
                    already_packed_runs.append(run_id)
                    legacy_bytes_total += run_bytes
                    if prune_legacy:
                        deleted_legacy_blobs += len(run_blobs) + int(label_blob in label_entries)
                    continue
                try:
                    manifest, envelopes, complete, discovery = _inspect_v1_run(run_id)
                    chunk_summaries = {
                        str(env["resourceId"]).lower(): summarize_envelope_for_catalog(
                            env, inventory_scope=self.inventory_scope, lab_id=self.lab_id,
                        )
                        for env in envelopes
                    }
                    _, pack_bytes, _ = build_pack(
                        run_id, manifest, envelopes,
                        complete=complete, discovery=discovery, chunk_summaries=chunk_summaries,
                    )
                    migrated_runs.append(run_id)
                    legacy_bytes_total += run_bytes
                    v2_bytes_written += len(pack_bytes)
                    if prune_legacy:
                        deleted_legacy_blobs += len(run_blobs) + int(label_blob in label_entries)
                except (ValueError, UnicodeError, BackupError) as exc:
                    skipped_corrupt.append({"runId": run_id, "error": str(exc)})

            return {
                "dryRun": True,
                "pruneLegacy": prune_legacy,
                "legacyRunCount": len(legacy_run_ids),
                "migratedCount": len(migrated_runs),
                "alreadyPackedCount": len(already_packed_runs),
                "corruptSkippedCount": len(skipped_corrupt),
                "corruptSkipped": skipped_corrupt[:25],
                "legacyBlobsRemoved": deleted_legacy_blobs,
                "legacyBytes": legacy_bytes_total,
                "estimatedV2Bytes": v2_bytes_written,
                "migratedRunIds": migrated_runs[:50],
            }

        migration_id = new_run_id()
        with self.archive.guard("capture"):
            for run_id in legacy_run_ids:
                run_blobs = v1_blobs_by_run[run_id]
                label_blob = f"console/labels/{run_id}.json"
                run_bytes = sum(int(by_name[b]["size"]) for b in run_blobs) + (
                    int(label_entries[label_blob]["size"]) if label_blob in label_entries else 0
                )
                pack_target = pack_blob_name(run_id)

                try:
                    manifest, envelopes, complete, discovery = _inspect_v1_run(run_id)
                    expected_env_digests = {
                        str(env["resourceId"]).lower(): digest(encode_json(env))
                        for env in envelopes
                    }
                    expected_verified = complete is not None

                    if self.archive.read_pointer(pack_target) is not None:
                        already_packed_runs.append(run_id)
                    else:
                        chunk_summaries = {
                            str(env["resourceId"]).lower(): summarize_envelope_for_catalog(
                                env, inventory_scope=self.inventory_scope, lab_id=self.lab_id,
                            )
                            for env in envelopes
                        }
                        _, pack_bytes, _ = build_pack(
                            run_id, manifest, envelopes,
                            complete=complete, discovery=discovery, chunk_summaries=chunk_summaries,
                        )
                        self.archive.put(pack_target, pack_bytes)
                        v2_bytes_written += len(pack_bytes)
                        migrated_runs.append(run_id)

                    # Mandatory full read-back verification before deleting any v1 source blob.
                    verified_back = read_pack_full(self.archive, pack_target, expected_run_id=run_id)
                    if bool(verified_back["verified"]) != expected_verified:
                        raise BackupError("Read-back verification status mismatch on migrated pack")
                    actual_digests = {
                        str(env["resourceId"]).lower(): digest(encode_json(env))
                        for env in verified_back["envelopes"]
                    }
                    if actual_digests != expected_env_digests:
                        raise BackupError("Read-back resource envelope digest mismatch on migrated pack")

                    legacy_bytes_total += run_bytes
                    if prune_legacy:
                        for legacy_blob in sorted(run_blobs):
                            if self.archive.delete_managed(legacy_blob):
                                deleted_legacy_blobs += 1
                        if label_blob in label_entries and self.archive.delete_managed(label_blob):
                            deleted_legacy_blobs += 1
                except (ValueError, UnicodeError, BackupError) as exc:
                    skipped_corrupt.append({"runId": run_id, "error": str(exc)})

            # Rebuild/reconcile catalog over all v2 packs under the same capture lock.
            self.catalog.reconcile(locked=True)

            now_iso = utc_now()
            fmt_existing = self.archive.read_pointer(STORAGE_FORMAT_BLOB)
            self.archive.replace_mutable(
                STORAGE_FORMAT_BLOB,
                encode_json({
                    "schemaVersion": 1,
                    "currentFormatVersion": PACK_VERSION,
                    "minReadableVersion": 1,
                    "lastMigratedAt": now_iso,
                    "lastMigrationId": migration_id,
                }),
                fmt_existing[1] if fmt_existing else None,
            )

            report: JsonObject = {
                "migrationId": migration_id,
                "completedAt": now_iso,
                "dryRun": False,
                "pruneLegacy": prune_legacy,
                "legacyRunCount": len(legacy_run_ids),
                "migratedCount": len(migrated_runs),
                "alreadyPackedCount": len(already_packed_runs),
                "corruptSkippedCount": len(skipped_corrupt),
                "corruptSkipped": skipped_corrupt[:25],
                "legacyBlobsRemoved": deleted_legacy_blobs,
                "legacyBytes": legacy_bytes_total,
                "v2BytesWritten": v2_bytes_written,
                "migratedRunIds": migrated_runs[:50],
            }
            self.archive.replace_mutable(
                f"{MIGRATIONS_PREFIX}/{migration_id}.json",
                encode_json(report),
                None,
            )
            return report


class StorageManager:
    """Facade combining internal data retention, format migration, and backup retention."""

    def __init__(
        self,
        archive: BrowseArchive,
        catalog: CatalogManager,
        *,
        inventory_scope: str = "subscription",
        lab_id: str = "",
    ) -> None:
        self.archive = archive
        self.catalog = catalog
        self.internal = InternalDataRetention(archive)
        self.backups = BackupRetentionManager(archive, catalog)
        self.migration = DataMigrationManager(
            archive, catalog, inventory_scope=inventory_scope, lab_id=lab_id,
        )

    def read_policy(self) -> JsonObject:
        return read_retention_policy(self.archive)

    def save_policy(self, raw_policy: object, operation_id: str) -> JsonObject:
        with self.archive.guard("capture"):
            return write_retention_policy(self.archive, validate_retention_policy(raw_policy), operation_id)

    def last_maintenance(self) -> JsonObject | None:
        ptr = self.archive.read_pointer(MAINTENANCE_LATEST_BLOB)
        if ptr is None:
            return None
        try:
            return object_value(json.loads(ptr[0]), "maintenance record")
        except (ValueError, UnicodeError, BackupError):
            return None

    def overview(self, *, now: datetime | None = None, active_job_ids: set[str] | None = None) -> JsonObject:
        ref_now = now or datetime.now(UTC)
        policy_rec = self.read_policy()
        fmt = self.migration.format_status()
        internal_eval = self.internal.evaluate(
            policy_rec["policy"]["internal"],
            now=ref_now,
            active_job_ids=active_job_ids,
        )
        backup_eval = self.backups.evaluate(policy_rec["policy"]["backup"], now=ref_now)
        return {
            "retention": policy_rec,
            "format": fmt,
            "internalSummary": {
                "totalBlobs": internal_eval["totalConsoleBlobs"],
                "totalBytes": internal_eval["totalConsoleBytes"],
                "reclaimableBlobs": internal_eval["candidateCount"],
                "reclaimableBytes": internal_eval["candidateBytes"],
                "categories": internal_eval["categories"],
            },
            "backupSummary": {
                "totalRuns": backup_eval["totalRuns"],
                "keptRuns": backup_eval["keptRunCount"],
                "expiredRuns": backup_eval["expiredRunCount"],
                "expiredBytes": backup_eval["expiredBytes"],
                "coolTierCandidates": backup_eval["coolTierCandidateCount"],
                "pinnedRuns": backup_eval["pinnedRunCount"],
            },
            "lastMaintenance": self.last_maintenance(),
        }

    def maintain(
        self,
        *,
        scope: str = "all",
        dry_run: bool = False,
        now: datetime | None = None,
        active_job_ids: set[str] | None = None,
        events: Events | None = None,
        scope_resource_id: str = "",
    ) -> JsonObject:
        if scope not in {"all", "internal", "backup"}:
            raise BackupError("Maintenance scope must be all, internal, or backup")
        ref_now = now or datetime.now(UTC)
        policy = self.read_policy()["policy"]

        if dry_run:
            internal_plan = (
                self.internal.evaluate(policy["internal"], now=ref_now, active_job_ids=active_job_ids)
                if scope in {"all", "internal"} else None
            )
            backup_plan = (
                self.backups.evaluate(policy["backup"], now=ref_now)
                if scope in {"all", "backup"} else None
            )
            return {
                "dryRun": True,
                "scope": scope,
                "evaluatedAt": utc_now(),
                "internal": (
                    {k: v for k, v in internal_plan.items() if not k.startswith("_")}
                    if internal_plan is not None else None
                ),
                "backup": (
                    {k: v for k, v in backup_plan.items() if not k.startswith("_")}
                    if backup_plan is not None else None
                ),
            }

        with self.archive.guard("capture"):
            internal_deleted = 0
            internal_bytes = 0
            internal_report: JsonObject | None = None

            if scope in {"all", "internal"}:
                internal_plan = self.internal.evaluate(
                    policy["internal"], now=ref_now, active_job_ids=active_job_ids,
                )
                for item in internal_plan["_entriesToDelete"]:
                    blob_name = str(item["name"])
                    if self.archive.delete_managed(blob_name):
                        internal_deleted += 1
                        internal_bytes += int(item["size"])
                internal_report = {
                    k: v for k, v in internal_plan.items() if not k.startswith("_")
                }
                internal_report.update({
                    "deletedCount": internal_deleted,
                    "deletedBytes": internal_bytes,
                })

            backup_deleted_runs = 0
            backup_deleted_blobs = 0
            backup_deleted_bytes = 0
            cool_transitioned = 0
            backup_report: JsonObject | None = None

            if scope in {"all", "backup"}:
                backup_plan = self.backups.evaluate(policy["backup"], now=ref_now)
                expired_items: list[JsonObject] = backup_plan["_expiredInternal"]
                expired_v2_ids = {
                    str(item["runId"]) for item in expired_items if int(item["formatVersion"]) == 2
                }
                # Consistency invariant: remove from catalog BEFORE deleting `.pack` blobs.
                if expired_v2_ids:
                    self.catalog.remove_runs_from_catalog(expired_v2_ids, locked=True)

                for item in expired_items:
                    run_id = str(item["runId"])
                    blobs: list[str] = item["blobs"]
                    all_ok = True
                    for b_name in blobs:
                        if self.archive.delete_managed(b_name):
                            backup_deleted_blobs += 1
                        else:
                            all_ok = False
                    # Clean up any legacy label or pin sidecar if present.
                    self.archive.delete_managed(f"console/labels/{run_id}.json")
                    if all_ok:
                        backup_deleted_runs += 1
                        backup_deleted_bytes += int(item["bytes"])

                for pack_blob in backup_plan["_coolCandidates"]:
                    if self.archive.set_tier(str(pack_blob), "Cool"):
                        cool_transitioned += 1

                # Verify catalog remains synchronized after deletions.
                self.catalog.reconcile(locked=True)

                backup_report = {
                    k: v for k, v in backup_plan.items() if not k.startswith("_")
                }
                backup_report.update({
                    "deletedRunCount": backup_deleted_runs,
                    "deletedBlobCount": backup_deleted_blobs,
                    "deletedBytes": backup_deleted_bytes,
                    "coolTierTransitioned": cool_transitioned,
                })

            summary: JsonObject = {
                "dryRun": False,
                "scope": scope,
                "completedAt": utc_now(),
                "internalDeletedBlobs": internal_deleted,
                "internalDeletedBytes": internal_bytes,
                "backupDeletedRuns": backup_deleted_runs,
                "backupDeletedBlobs": backup_deleted_blobs,
                "backupDeletedBytes": backup_deleted_bytes,
                "coolTierTransitioned": cool_transitioned,
                "internal": internal_report,
                "backup": backup_report,
            }
            existing_latest = self.archive.read_pointer(MAINTENANCE_LATEST_BLOB)
            self.archive.replace_mutable(
                MAINTENANCE_LATEST_BLOB,
                encode_json(summary),
                existing_latest[1] if existing_latest else None,
            )
            if events is not None:
                events.emit(
                    "storage_maintenance_completed",
                    status="Succeeded",
                    resource_id=scope_resource_id,
                    maintenanceScope=scope,
                    internalDeleted=internal_deleted,
                    backupDeletedRuns=backup_deleted_runs,
                    coolTransitioned=cool_transitioned,
                )
                events.flush()
            return summary
