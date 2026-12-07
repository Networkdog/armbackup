from __future__ import annotations

import copy
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests
import test_console
from conftest import RID, SID, CaptureArm, MemoryEvents, nsg
from test_console import GROUP, SCOPE, LabArm
from test_console import RID as LAB_RID

from armbackup.archive import BlobArchive
from armbackup.backup import Backup
from armbackup.catalog import CATALOG_HEAD, CatalogManager, month_blob_name
from armbackup.change_history import history_records
from armbackup.cli import main as cli_main
from armbackup.comparison import VNET
from armbackup.console import ConsoleConfig, LiveConsole
from armbackup.contracts import BackupError, encode_json
from armbackup.discovery import Resource
from armbackup.local_archive import LocalArchive
from armbackup.monitoring import LogsReader
from armbackup.pack_format import (
    INITIAL_HEADER_READ_BYTES,
    build_pack,
    pack_blob_name,
    read_pack_header,
)
from armbackup.restore import NSG, ROUTES, load_snapshot
from armbackup.state_view import StateView
from armbackup.storage_manager import StorageManager, validate_retention_policy

console = test_console.console
live_url = test_console.live_url


class RangeTrackingBlobContainer:
    """In-memory Azure ContainerClient mock recording full vs byte-range downloads and tier transitions."""

    def __init__(self) -> None:
        self.blobs: dict[str, dict[str, object]] = {}
        self.range_reads: list[tuple[str, int | None, int | None]] = []
        self.uploads: list[str] = []
        self.deletes: list[str] = []
        self.tier_changes: list[tuple[str, str]] = []

    def get_container_properties(self) -> dict[str, object]:
        return {}

    def get_blob_client(self, name: str) -> SimpleNamespace:
        def set_tier(tier: str) -> None:
            if name in self.blobs:
                self.blobs[name]["tier"] = tier
                self.tier_changes.append((name, tier))

        def upload_lock(content: bytes, *, overwrite: bool = False) -> None:
            if name not in self.blobs or overwrite:
                self.blobs[name] = {
                    "content": bytes(content),
                    "etag": '"lock-etag"',
                    "modified": datetime.now(UTC),
                    "tier": "Hot",
                }

        return SimpleNamespace(set_standard_blob_tier=set_tier, upload_blob=upload_lock)

    def upload_blob(self, name: str, content: bytes, *, overwrite: bool = False, etag: str | None = None, match_condition: object = None) -> None:
        from azure.core.exceptions import ResourceExistsError, ResourceModifiedError

        existing = self.blobs.get(name)
        if existing is not None and not overwrite:
            raise ResourceExistsError()
        if etag is not None and (existing is None or existing["etag"] != etag):
            raise ResourceModifiedError()
        new_etag = f'"etag-{len(self.uploads) + 1}"'
        self.blobs[name] = {
            "content": bytes(content),
            "etag": new_etag,
            "modified": datetime.now(UTC),
            "tier": "Hot",
        }
        self.uploads.append(name)

    def download_blob(self, name: str, offset: int | None = None, length: int | None = None) -> SimpleNamespace:
        from azure.core.exceptions import ResourceNotFoundError

        self.range_reads.append((name, offset, length))
        entry = self.blobs.get(name)
        if entry is None:
            raise ResourceNotFoundError()
        raw = bytes(entry["content"])  # type: ignore[arg-type]
        if offset is not None:
            sliced = raw[offset:] if length is None else raw[offset: offset + length]
        else:
            sliced = raw
        return SimpleNamespace(
            readall=lambda: sliced,
            properties=SimpleNamespace(etag=entry["etag"]),
        )

    def delete_blob(self, name: str, *, etag: str | None = None, match_condition: object = None) -> None:
        from azure.core.exceptions import ResourceModifiedError, ResourceNotFoundError

        entry = self.blobs.get(name)
        if entry is None:
            raise ResourceNotFoundError()
        if etag is not None and entry["etag"] != etag:
            raise ResourceModifiedError()
        del self.blobs[name]
        self.deletes.append(name)

    def list_blobs(self, *, name_starts_with: str | None = None) -> list[SimpleNamespace]:
        out = []
        for name in sorted(self.blobs):
            if name_starts_with is None or name.startswith(name_starts_with):
                info = self.blobs[name]
                raw = bytes(info["content"])  # type: ignore[arg-type]
                out.append(SimpleNamespace(
                    name=name,
                    size=len(raw),
                    etag=info["etag"],
                    last_modified=info["modified"],
                    blob_tier=info["tier"],
                    content_settings=SimpleNamespace(content_type="application/octet-stream"),
                ))
        return out


def _make_run_id(dt: datetime, seq: int) -> str:
    return dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ") + f"-{seq:012x}"


def _make_envelope(resource_id: str, captured_at: str, *, port: str = "443", customer: str = "alpha") -> dict[str, object]:
    raw = nsg()
    raw.update({"id": resource_id, "name": resource_id.rsplit("/", 1)[-1]})
    raw["tags"].update({
        "armbackupLab": "unit-lab",
        "armbackupWorkload": "true",
        "customer": customer,
        "environment": "lab",
    })
    raw["properties"]["securityRules"][0]["properties"]["destinationPortRange"] = port
    return {
        "schemaVersion": 1,
        "sourceKind": "arm-rest",
        "resourceId": resource_id,
        "resourceType": NSG,
        "subscriptionId": SID,
        "captureApiVersion": "2024-05-01",
        "capturedAt": captured_at,
        "raw": raw,
        "collections": {},
        "restoreStatus": "Unverified",
    }


def _write_synthetic_pack(
    archive: LocalArchive | BlobArchive,
    catalog: CatalogManager,
    run_id: str,
    captured_at: str,
    envelopes: list[dict[str, object]],
    *,
    kind: str = "scheduled",
    verified: bool = True,
    selection_tag: str = "alpha",
    label: str = "",
) -> str:
    manifest: dict[str, object] = {
        "schemaVersion": 1,
        "runId": run_id,
        "startedAt": captured_at,
        "finishedAt": captured_at,
        "status": "Captured" if verified else "Incomplete",
        "kind": kind,
        "label": label,
        "resources": [
            {
                "id": env["resourceId"],
                "type": env["resourceType"],
                "status": "Captured",
                "captureApiVersion": env["captureApiVersion"],
                "restoreStatus": "Unverified",
            }
            for env in envelopes
        ],
        "captureFailures": [] if verified else [{"id": RID, "error": "Simulated failure"}],
        "discoveryFailures": [],
        "selection": {
            "scope": SCOPE,
            "scopeIds": ["resource-group"],
            "types": [NSG],
            "tags": [{"key": "customer", "operator": "equals", "value": selection_tag}],
        },
    }
    complete = {"completedAt": captured_at, "logsIngestion": "Disabled"} if verified else None
    pack_name, pack_bytes, _ = build_pack(run_id, manifest, envelopes, complete=complete)
    with archive.guard("capture"):
        archive.put(pack_name, pack_bytes)
        catalog.record_pack(pack_name, pack_bytes, locked=True)
    return pack_name


def test_pack_range_reads_download_only_header_and_single_resource_slice(config):
    container = RangeTrackingBlobContainer()
    rid2 = RID + "-secondary"
    arm = CaptureArm()
    arm.arg_rows = [
        {"id": RID, "type": NSG, "resourceGroup": "test"},
        {"id": rid2, "type": NSG, "resourceGroup": "test"},
    ]
    run_id = "20261202T020000Z-000000000001"

    with patch("armbackup.archive.private_storage_check"), patch(
        "armbackup.archive.ContainerClient", return_value=container,
    ), patch("armbackup.archive.BlobLeaseClient"):
        archive = BlobArchive(config, Mock())
        manifest = Backup(config, arm, archive, MemoryEvents()).run(run_id)
        assert manifest["status"] == "Captured" and manifest["capturedCount"] == 2

        # Exactly 1 .pack blob + catalog/v2/months/2026-12.json.gz + catalog/v2/head.json
        run_blobs = [b for b in container.blobs if "/runs/" in b]
        assert run_blobs == [f"{config.prefix}/{pack_blob_name(run_id)}"]

        container.range_reads.clear()
        snap = load_snapshot(archive, run_id, rid2)
        assert snap["resourceId"] == rid2
        # Only 2 Range GETs (64 KiB header read + exact compressed chunk slice), zero full-blob GETs!
        assert len(container.range_reads) == 2
        assert container.range_reads[0][1:] == (0, INITIAL_HEADER_READ_BYTES)
        chunk_offset, chunk_len = container.range_reads[1][1], container.range_reads[1][2]
        assert isinstance(chunk_offset, int) and chunk_offset >= 64
        assert isinstance(chunk_len, int) and 0 < chunk_len < len(container.blobs[run_blobs[0]]["content"])  # type: ignore[arg-type]


def test_self_healing_catalog_matches_history_records_and_recovers_from_drift_or_corruption(tmp_path):
    archive = LocalArchive(tmp_path / "catalog-test")
    catalog = CatalogManager(archive, inventory_scope="lab", lab_id="unit-lab")
    rid_b = RID + "-b"

    t1 = "2026-10-29T02:00:00Z"
    t2 = "2026-10-30T02:00:00Z"
    t3 = "2026-11-01T02:00:00Z"
    t4 = "2026-11-02T02:00:00Z"
    r1 = _make_run_id(datetime.fromisoformat(t1), 1)
    r2 = _make_run_id(datetime.fromisoformat(t2), 2)
    r3 = _make_run_id(datetime.fromisoformat(t3), 3)
    r4 = _make_run_id(datetime.fromisoformat(t4), 4)

    env1 = [_make_envelope(RID, t1, port="443"), _make_envelope(rid_b, t1, port="80")]
    env2 = []  # unverified run creates observationGap
    env3 = [_make_envelope(RID, t3, port="8443")]  # RID changed, rid_b removed (with gap -> not inventory_removed)
    env4 = []  # comparable selection -> RID becomes inventory_removed

    _write_synthetic_pack(archive, catalog, r1, t1, env1, verified=True)
    _write_synthetic_pack(archive, catalog, r2, t2, env2, verified=False)
    _write_synthetic_pack(archive, catalog, r3, t3, env3, verified=True)
    _write_synthetic_pack(archive, catalog, r4, t4, env4, verified=True)

    # Compare catalog output against ground-truth change_history.history_records
    raw_runs = [
        {"manifest": read_pack_header(archive, pack_blob_name(rid))["manifest"],
         "envelopes": env, "verified": ver}
        for rid, env, ver in [(r1, env1, True), (r2, env2, False), (r3, env3, True), (r4, env4, True)]
    ]
    expected = history_records(raw_runs)
    actual = catalog.build_history_records()
    assert actual["records"] == expected["records"]
    assert actual["observations"] == expected["observations"]
    assert actual["verifiedRuns"] == expected["verifiedRuns"] == 3

    # Corrupting or deleting catalog/v2/* self-heals automatically from the .pack source of truth
    (archive.root / CATALOG_HEAD).unlink()
    (archive.root / month_blob_name("2026-10")).write_bytes(b"corrupted-gzip")
    healed = catalog.build_history_records()
    assert healed["records"] == expected["records"]
    assert (archive.root / CATALOG_HEAD).is_file()

    # Out-of-band deletion of r3 pack updates catalog and relinks prevDiff cleanly
    (archive.root / pack_blob_name(r3)).unlink()
    after_delete = catalog.build_history_records()
    assert all(rec["afterRunId"] != r3 for rec in after_delete["records"])
    assert after_delete["verifiedRuns"] == 2


def test_state_view_inline_gc_and_zero_io_unchanged_snapshot_comparison(tmp_path, config):
    capture = replace(config, resource_groups=(GROUP,), collections={},
                      api_versions={NSG: "2024-05-01", ROUTES: "2024-05-01", VNET: "2024-05-01"})
    settings = ConsoleConfig(capture, "MSP Test", "Lab", "unit-lab", SID, True, 2,
                             "local", tmp_path / "archive", "lab")
    arm, archive, events = LabArm(), LocalArchive(settings.local_archive), MemoryEvents()
    client = LiveConsole(settings, arm, archive, lambda _: events, Mock(spec=LogsReader))
    try:
        for seq in range(1, 5):
            dt = datetime(2026, 11, seq, 2, 0, tzinfo=UTC)
            _write_synthetic_pack(
                archive, client.catalog, _make_run_id(dt, seq), dt.isoformat().replace("+00:00", "Z"),
                [_make_envelope(LAB_RID, dt.isoformat().replace("+00:00", "Z"), port="443")],
            )

        # Because live LabArm NSG has port="443" (matching configSha256), state() needs ZERO get_range calls!
        with patch.object(archive, "get_range", wraps=archive.get_range) as spy_range:
            state = client.state()
            assert len(state["runs"]) == 4
            assert all(r["snapshots"][0]["comparison"]["status"] == "same" for r in state["runs"])
            assert spy_range.call_count == 0

        # Multiple StateView.build() cycles inline-prune superseded markers & objects (staying at 1 each)
        view = StateView(archive, settings.scope, "id-1")
        for minute in range(3):
            ts = f"2026-11-10T00:0{minute}:00Z"
            snap = {**state, "startedAt": ts, "observedAt": ts}
            assert view.build(lambda s=snap: s)["materializedView"]["persisted"]
        assert len(archive.names("console/views/complete")) == 1
        assert len(archive.names("console/views/objects")) == 1
    finally:
        client.close()


def test_dual_read_and_v1_to_v2_migration_preserve_snapshots_labels_and_skip_corrupt(tmp_path, config):
    capture = replace(config, resource_groups=(GROUP,), collections={},
                      api_versions={NSG: "2024-05-01", ROUTES: "2024-05-01", VNET: "2024-05-01"})
    settings = ConsoleConfig(capture, "MSP Test", "Lab", "unit-lab", SID, True, 2,
                             "local", tmp_path / "archive", "lab")
    arm, archive, events = LabArm(), LocalArchive(settings.local_archive), MemoryEvents()
    client = LiveConsole(settings, arm, archive, lambda _: events, Mock(spec=LogsReader))
    try:
        v1_run = "20261020T020000Z-111111111111"
        corrupt_v1_run = "20261021T020000Z-222222222222"
        v2_run = "20261025T020000Z-333333333333"

        # Create a valid legacy v1 backup + separate console/labels file
        Backup(capture, arm, archive, events, format_version=1).run(
            v1_run, inventory=[Resource(LAB_RID, NSG, SID, GROUP)], inventory_source="v1 test",
        )
        archive.put(f"console/labels/{v1_run}.json", encode_json({"label": "Legacy Oct 20"}))

        # Create a corrupted v1 backup (tampered snapshot bytes)
        Backup(capture, arm, archive, events, format_version=1).run(
            corrupt_v1_run, inventory=[Resource(LAB_RID, NSG, SID, GROUP)], inventory_source="v1 corrupt",
        )
        corrupt_snap = next(n for n in archive.names(f"runs/{corrupt_v1_run}/resources"))
        archive._path(corrupt_snap).write_bytes(b'{"tampered": true}')

        # Create a native v2 backup after drifting port to 8443
        arm.resources[LAB_RID.lower()]["properties"]["securityRules"][0]["properties"]["destinationPortRange"] = "8443"
        Backup(
            capture, arm, archive, events, format_version=2,
            catalog=client.catalog, inventory_scope="lab", lab_id="unit-lab",
        ).run(v2_run, inventory=[Resource(LAB_RID, NSG, SID, GROUP)], label="Native v2")

        # Dual-Read before migration sees both v1 and v2 seamlessly
        pre_state = client.state()
        by_id = {r["id"]: r for r in pre_state["runs"]}
        assert by_id[v1_run]["status"] == "Captured" and by_id[v1_run]["label"] == "Legacy Oct 20"
        assert by_id[corrupt_v1_run]["status"] == "IntegrityError"
        assert by_id[v2_run]["status"] == "Captured" and by_id[v2_run]["label"] == "Native v2"
        pre_hist = client.archive_history()
        assert pre_hist["verifiedRuns"] == 2

        # Dry-run migration preview does not mutate storage
        preview = client.preview_migration({"pruneLegacy": True})
        assert preview["dryRun"] is True
        assert preview["legacyRunCount"] == 2
        assert preview["migratedCount"] == 1
        assert preview["corruptSkippedCount"] == 1
        assert archive.names(f"runs/{v1_run}")

        # Execute migration: valid v1 converts to .pack and prunes v1 files; corrupt v1 is preserved
        mig_job = client.submit("migration", {"pruneLegacy": True})
        client.futures[mig_job["id"]].result(timeout=30)
        outcome = client.job(mig_job["id"])
        assert outcome["status"] == "Succeeded"
        res = outcome["result"]
        assert res["migratedCount"] == 1
        assert res["corruptSkippedCount"] == 1
        assert res["legacyBlobsRemoved"] == 5  # discovery + manifest + COMPLETE + resource + label
        assert not archive.names(f"runs/{v1_run}")
        assert not archive.names(f"console/labels/{v1_run}.json")
        assert archive.names(pack_blob_name(v1_run))
        assert archive.names(f"runs/{corrupt_v1_run}")  # corrupt evidence preserved!

        # Post-migration snapshot load & label & history match pre-migration 100%
        migrated_snap = load_snapshot(archive, v1_run, LAB_RID)
        assert migrated_snap["raw"]["properties"]["securityRules"][0]["properties"]["destinationPortRange"] == "443"
        post_state = client.state()
        assert {r["id"]: r["label"] for r in post_state["runs"]}[v1_run] == "Legacy Oct 20"
    finally:
        client.close()


def test_internal_data_retention_and_backup_gfs_retention_with_guardrails_and_cool_tier(config):
    container = RangeTrackingBlobContainer()
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)

    with patch("armbackup.archive.private_storage_check"), patch(
        "armbackup.archive.ContainerClient", return_value=container,
    ), patch("armbackup.archive.BlobLeaseClient"):
        archive = BlobArchive(config, Mock())
        catalog = CatalogManager(archive, inventory_scope="lab", lab_id="unit-lab")
        manager = StorageManager(archive, catalog, inventory_scope="lab", lab_id="unit-lab")

        # Validate retention policy bounds (reject coolTierAfterDays in 1..29 or weekly < daily)
        for bad in (
            {"enabled": True, "internal": {}, "backup": {}},
            {
                **manager.read_policy()["policy"],
                "backup": {**manager.read_policy()["policy"]["backup"], "coolTierAfterDays": 15},
            },
            {
                **manager.read_policy()["policy"],
                "backup": {**manager.read_policy()["policy"]["backup"], "dailyKeepDays": 60, "weeklyKeepDays": 30},
            },
        ):
            with pytest.raises(BackupError):
                validate_retention_policy(bad)

        # Seed internal operational bloat
        def _put_aged(rel_name: str, payload: dict[str, object], age_days: float) -> None:
            with archive.guard("capture"):
                archive.put(rel_name, encode_json(payload))
            container.blobs[f"{config.prefix}/{rel_name}"]["modified"] = now - timedelta(days=age_days)

        _put_aged("console/views/objects/" + "f" * 64 + ".json", {"orphan": True}, age_days=2)
        _put_aged("console/views/complete/old-marker.json", {"orphan": True}, age_days=2)
        _put_aged("console/plans/expired-plan.json", {"createdAt": (now - timedelta(days=3)).isoformat()}, age_days=3)
        _put_aged("console/claims/expired-plan.json", {"operationId": "op-1"}, age_days=10)
        _put_aged("console/schedule-runs/2026-01-01-1.result.json", {"status": "Succeeded"}, age_days=300)
        _put_aged("console/labels/20250101T000000Z-deadbeef0000.json", {"label": "orphan"}, age_days=30)
        for rev in range(1, 15):
            _put_aged(
                f"console/policies/pol-{rev:02d}.json",
                {"policy": {}, "revision": rev, "savedAt": f"2026-11-{rev:02d}T00:00:00Z"},
                age_days=30 - rev,
            )
        for j in range(1, 15):
            _put_aged(f"console/jobs/job-{j:02d}/requested.json", {"id": f"job-{j:02d}"}, age_days=j * 10)
            _put_aged(f"console/jobs/job-{j:02d}/finished.json", {"id": f"job-{j:02d}"}, age_days=j * 10)
        _put_aged("console/jobs/active-job/requested.json", {"id": "active-job"}, age_days=120)

        # Seed backup runs across GFS horizons:
        # 1) Unique legacy resource only backed up 400 days ago -> protected by latest-per-resource!
        rare_rid = RID + "-rare-legacy"
        dt_400 = now - timedelta(days=400)
        run_400_protected = _make_run_id(dt_400, 1)
        _write_synthetic_pack(archive, catalog, run_400_protected, dt_400.isoformat(), [_make_envelope(rare_rid, dt_400.isoformat())])

        # 2) Expired 410-day-old run of standard RID -> should be deleted!
        dt_410 = now - timedelta(days=410)
        run_410_expired = _make_run_id(dt_410, 2)
        _write_synthetic_pack(archive, catalog, run_410_expired, dt_410.isoformat(), [_make_envelope(RID, dt_410.isoformat())])

        # 3) Pinned 420-day-old run -> protected by pin!
        dt_420 = now - timedelta(days=420)
        run_420_pinned = _make_run_id(dt_420, 3)
        _write_synthetic_pack(archive, catalog, run_420_pinned, dt_420.isoformat(), [_make_envelope(RID, dt_420.isoformat())])
        with archive.guard("capture"):
            manager.backups.set_pin(run_420_pinned, True)

        # 4) Two runs in the same weekly-tier ISO week (~45 days ago) -> newer kept, older expired!
        dt_w_old = datetime(2026, 10, 13, 2, 0, tzinfo=UTC)  # Tue
        dt_w_new = datetime(2026, 10, 15, 2, 0, tzinfo=UTC)  # Thu (same ISO week)
        run_w_old = _make_run_id(dt_w_old, 4)
        run_w_new = _make_run_id(dt_w_new, 5)
        _write_synthetic_pack(archive, catalog, run_w_old, dt_w_old.isoformat(), [_make_envelope(RID, dt_w_old.isoformat())])
        _write_synthetic_pack(archive, catalog, run_w_new, dt_w_new.isoformat(), [_make_envelope(RID, dt_w_new.isoformat())])

        # 5) Two runs in the same monthly-tier month (~150 days ago, July 2026) -> newer kept, older expired!
        dt_m_old = datetime(2026, 7, 5, 2, 0, tzinfo=UTC)
        dt_m_new = datetime(2026, 7, 20, 2, 0, tzinfo=UTC)
        run_m_old = _make_run_id(dt_m_old, 6)
        run_m_new = _make_run_id(dt_m_new, 7)
        _write_synthetic_pack(archive, catalog, run_m_old, dt_m_old.isoformat(), [_make_envelope(RID, dt_m_old.isoformat())])
        _write_synthetic_pack(archive, catalog, run_m_new, dt_m_new.isoformat(), [_make_envelope(RID, dt_m_new.isoformat())])

        # 6) Recent daily runs (5d and 1d ago) -> both kept!
        dt_d5 = now - timedelta(days=5)
        dt_d1 = now - timedelta(days=1)
        run_d5 = _make_run_id(dt_d5, 8)
        run_d1 = _make_run_id(dt_d1, 9)
        _write_synthetic_pack(archive, catalog, run_d5, dt_d5.isoformat(), [_make_envelope(RID, dt_d5.isoformat())])
        _write_synthetic_pack(archive, catalog, run_d1, dt_d1.isoformat(), [_make_envelope(RID, dt_d1.isoformat())])

        # 7) Expired safety run (20d ago) & expired incomplete run (10d ago) -> both deleted!
        dt_safe_old = now - timedelta(days=20)
        run_safe_old = _make_run_id(dt_safe_old, 10)
        _write_synthetic_pack(archive, catalog, run_safe_old, dt_safe_old.isoformat(), [_make_envelope(RID, dt_safe_old.isoformat())], kind="safety")

        dt_inc_old = now - timedelta(days=10)
        run_inc_old = _make_run_id(dt_inc_old, 11)
        _write_synthetic_pack(archive, catalog, run_inc_old, dt_inc_old.isoformat(), [], verified=False)

        report = manager.maintain(
            scope="all",
            dry_run=False,
            now=now,
            active_job_ids={"active-job"},
        )
        assert report["internalDeletedBlobs"] > 0
        # Highest policy revision (pol-14) and active-job must remain intact
        assert f"{config.prefix}/console/policies/pol-14.json" in container.blobs
        assert f"{config.prefix}/console/policies/pol-01.json" not in container.blobs
        assert f"{config.prefix}/console/jobs/active-job/requested.json" in container.blobs
        assert f"{config.prefix}/console/views/complete/old-marker.json" not in container.blobs

        # Verify exact GFS + guardrail backup retention outcomes
        remaining_run_ids = {item["runId"] for item in catalog.reconcile(locked=False)}
        assert remaining_run_ids == {
            run_400_protected,
            run_420_pinned,
            run_w_new,
            run_m_new,
            run_d5,
            run_d1,
        }
        for deleted_id in (run_410_expired, run_w_old, run_m_old, run_safe_old, run_inc_old):
            assert f"{config.prefix}/{pack_blob_name(deleted_id)}" not in container.blobs

        # Kept packs >= 30 days old transitioned to Cool tier; recent daily packs stayed Hot
        cooled = {name for name, tier in container.tier_changes if tier == "Cool"}
        assert f"{config.prefix}/{pack_blob_name(run_w_new)}" in cooled
        assert f"{config.prefix}/{pack_blob_name(run_m_new)}" in cooled
        assert f"{config.prefix}/{pack_blob_name(run_d1)}" not in cooled


def test_bundle_runs_do_not_displace_weekly_or_monthly_full_backup_slots(tmp_path):
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    archive = LocalArchive(tmp_path / "archive")
    catalog = CatalogManager(archive, inventory_scope="lab", lab_id="unit-lab")
    manager = StorageManager(archive, catalog, inventory_scope="lab", lab_id="unit-lab")

    rid_other = RID + "-other"
    rare_bundle_rid = RID + "-bundle-only"

    # Weekly window (14 < age <= 60): full scheduled backup earlier in the week + single-item bundle backup later in same ISO week
    dt_sched_w = datetime(2026, 10, 13, 2, 0, tzinfo=UTC)  # Tue
    dt_bundle_w = datetime(2026, 10, 15, 2, 0, tzinfo=UTC)  # Thu (same ISO week, newer!)
    run_sched_w = _make_run_id(dt_sched_w, 21)
    run_bundle_w = _make_run_id(dt_bundle_w, 22)
    _write_synthetic_pack(
        archive, catalog, run_sched_w, dt_sched_w.isoformat(),
        [_make_envelope(RID, dt_sched_w.isoformat()), _make_envelope(rid_other, dt_sched_w.isoformat())],
        kind="scheduled",
    )
    _write_synthetic_pack(
        archive, catalog, run_bundle_w, dt_bundle_w.isoformat(),
        [_make_envelope(RID, dt_bundle_w.isoformat())],
        kind="bundle",
    )

    # Monthly window (60 < age <= 365): full scheduled backup earlier in July + bundle backup later in July
    dt_sched_m = datetime(2026, 7, 5, 2, 0, tzinfo=UTC)
    dt_bundle_m = datetime(2026, 7, 20, 2, 0, tzinfo=UTC)
    run_sched_m = _make_run_id(dt_sched_m, 23)
    run_bundle_m = _make_run_id(dt_bundle_m, 24)
    _write_synthetic_pack(
        archive, catalog, run_sched_m, dt_sched_m.isoformat(),
        [_make_envelope(RID, dt_sched_m.isoformat()), _make_envelope(rid_other, dt_sched_m.isoformat())],
        kind="scheduled",
    )
    _write_synthetic_pack(
        archive, catalog, run_bundle_m, dt_bundle_m.isoformat(),
        [_make_envelope(RID, dt_bundle_m.isoformat())],
        kind="bundle",
    )

    # Old bundle run that is STILL the latest verified backup of rare_bundle_rid -> protected by latest-per-resource!
    dt_rare_bundle = datetime(2026, 8, 10, 2, 0, tzinfo=UTC)
    run_rare_bundle = _make_run_id(dt_rare_bundle, 25)
    _write_synthetic_pack(
        archive, catalog, run_rare_bundle, dt_rare_bundle.isoformat(),
        [_make_envelope(rare_bundle_rid, dt_rare_bundle.isoformat())],
        kind="bundle",
    )

    # Recent daily full run + 2 more recent daily runs so minVerifiedRuns=3 is satisfied by recent runs
    for offset in (3, 2, 1):
        dt_recent = now - timedelta(days=offset)
        _write_synthetic_pack(
            archive, catalog, _make_run_id(dt_recent, 30 + offset), dt_recent.isoformat(),
            [_make_envelope(RID, dt_recent.isoformat()), _make_envelope(rid_other, dt_recent.isoformat())],
            kind="scheduled",
        )

    plan = manager.backups.evaluate(manager.read_policy()["policy"]["backup"], now=now)
    expired_by_id = {entry["runId"]: entry for entry in plan["expiredRuns"]}
    protected_by_id = {entry["runId"]: entry for entry in plan["protectedRuns"]}
    assert run_sched_w not in expired_by_id
    assert expired_by_id[run_bundle_w]["reason"] == "bundle-daily-expired"
    assert run_sched_m not in expired_by_id
    assert expired_by_id[run_bundle_m]["reason"] == "bundle-daily-expired"
    assert run_rare_bundle not in expired_by_id
    assert protected_by_id[run_rare_bundle]["reason"] == "latest-per-resource"


def test_admin_retention_migration_http_routes_and_cli_commands(live_url, config, capsys):
    url, server = live_url
    headers = {"X-Console-Token": server.session_token, "Origin": url}

    status = requests.get(url + "/api/admin", headers=headers, timeout=5).json()
    assert "storageManagement" in status
    assert status["storageManagement"]["format"]["currentFormatVersion"] == 2
    assert status["storageManagement"]["format"]["v2RunCount"] >= 1

    # Save updated retention policy via HTTP
    policy = copy.deepcopy(status["storageManagement"]["retention"]["policy"])
    policy["backup"]["dailyKeepDays"] = 14
    saved = requests.post(url + "/api/admin/retention", headers=headers, json=policy, timeout=5)
    assert saved.status_code == 200
    assert saved.json()["storageManagement"]["retention"]["policy"]["backup"]["dailyKeepDays"] == 14
    assert saved.json()["storageManagement"]["retention"]["revision"] == 1

    # Preview & run maintenance via HTTP
    prev_resp = requests.post(url + "/api/admin/maintenance/preview", headers=headers, json={"scope": "all"}, timeout=5)
    assert prev_resp.status_code == 200 and prev_resp.json()["dryRun"] is True

    maint_resp = requests.post(url + "/api/maintenance", headers=headers, json={"scope": "internal"}, timeout=5)
    assert maint_resp.status_code == 202
    job_id = maint_resp.json()["id"]
    server.console.futures[job_id].result(timeout=30)
    assert server.console.job(job_id)["status"] == "Succeeded"

    # CLI storage-maintain --dry-run
    container = RangeTrackingBlobContainer()
    with patch("armbackup.cli.Config.load", return_value=config), patch(
        "armbackup.cli.credential",
    ), patch("armbackup.cli.ArmClient"), patch(
        "armbackup.cli.verify_log_destination",
    ), patch("armbackup.cli.LogAnalyticsEvents", return_value=MemoryEvents()), patch(
        "armbackup.archive.private_storage_check",
    ), patch("armbackup.archive.ContainerClient", return_value=container):
        assert cli_main(["storage-maintain", "--dry-run"]) == 0
        cli_out = json.loads(capsys.readouterr().out)
        assert cli_out["dryRun"] is True
        assert cli_main(["storage-migrate", "--dry-run"]) == 0
        mig_out = json.loads(capsys.readouterr().out)
        assert mig_out["dryRun"] is True
