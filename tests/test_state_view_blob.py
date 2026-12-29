from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from azure.core import MatchConditions
from azure.core.exceptions import (
    HttpResponseError,
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)
from azure.storage.blob import StorageErrorCode

from armbackup.archive import BlobArchive
from armbackup.contracts import BackupError
from armbackup.state_view import StateView


class BlobContainer:
    def __init__(self):
        self.blobs = {}
        self.uploads = []
        self.downloads = []
        self.lists = 0

    def get_container_properties(self):
        return {}

    def get_blob_client(self, name):
        return Mock()

    def list_blobs(self, *, name_starts_with):
        self.lists += 1
        return [SimpleNamespace(name=name) for name in sorted(self.blobs) if name.startswith(name_starts_with)]

    def upload_blob(self, name, content, *, overwrite, etag=None, match_condition=None):
        self.uploads.append((name, overwrite, etag, match_condition))
        existing = self.blobs.get(name)
        if existing and not overwrite:
            raise ResourceExistsError()
        if etag is not None and (not existing or existing[1] != etag):
            raise ResourceModifiedError()
        self.blobs[name] = (content, f'"etag-{len(self.uploads)}"')

    def download_blob(self, name):
        self.downloads.append(name)
        if name not in self.blobs:
            raise ResourceNotFoundError()
        content, etag = self.blobs[name]
        return SimpleNamespace(readall=lambda: content, properties=SimpleNamespace(etag=etag))

    def delete_blob(self, name, *, etag, match_condition):
        assert match_condition is MatchConditions.IfNotModified
        if name not in self.blobs:
            raise ResourceNotFoundError()
        if self.blobs[name][1] != etag:
            raise ResourceModifiedError()
        del self.blobs[name]


def test_blob_view_uses_three_direct_reads_and_conditional_pointer_publication(config):
    container = BlobContainer()
    with patch("armbackup.archive.private_storage_check"), patch(
        "armbackup.archive.ContainerClient", return_value=container,
    ), patch("armbackup.archive.BlobLeaseClient"):
        archive = BlobArchive(config, Mock())
        view = StateView(archive, "/scope", "config-v1")
        state = {"schemaVersion": 1, "mode": "live-lab", "workspace": {"scope": "/scope"},
                 "resources": [], "runs": [], "scopes": [], "current": {}, "policy": {},
                 "observedAt": "2026-11-02T00:00:00Z"}
        assert view.build(lambda: state)["materializedView"]["persisted"]
        container.downloads.clear()
        container.lists = 0
        assert view.read()["materializedView"]["requiresLiveRefresh"]
        assert len(container.downloads) == 3
        assert container.lists == 0
        assert view.build(lambda: state)["materializedView"]["persisted"]
        pointers = [call for call in container.uploads if "/views/heads/" in call[0]]
        assert pointers[0][1:] == (False, None, None)
        assert pointers[1][1] is True and pointers[1][2]
        assert pointers[1][3] is MatchConditions.IfNotModified
        assert all(not call[1] for call in container.uploads if "/views/heads/" not in call[0])


def test_scope_lock_held_by_another_process_is_a_conflict_that_can_be_checked_first(config):
    def failure(status, code):
        error = HttpResponseError("private detail")
        error.status_code, error.error_code = status, code
        return error

    container, lock = BlobContainer(), Mock()
    container.get_blob_client = lambda name: lock
    with patch("armbackup.archive.private_storage_check"), patch(
        "armbackup.archive.ContainerClient", return_value=container,
    ), patch("armbackup.archive.BlobLeaseClient") as leases:
        archive = BlobArchive(config, Mock())
        # What Blob storage really answers while the lock is leased; seen on App Service during a restart.
        lock.upload_blob.side_effect = failure(412, StorageErrorCode.LEASE_ID_MISSING)
        leases.return_value.acquire.side_effect = failure(409, StorageErrorCode.LEASE_ALREADY_PRESENT)
        with pytest.raises(BackupError, match=r"Cannot acquire scope lock: .*\(HTTP 409 LeaseAlreadyPresent\)"):
            with archive.guard("capture"):
                pass
        for state, held in (("leased", True), ("expired", False), ("available", False)):
            lock.get_blob_properties.return_value = SimpleNamespace(lease=SimpleNamespace(state=state))
            assert archive.held("capture") is held
        lock.get_blob_properties.side_effect = ResourceNotFoundError()
        assert archive.held("capture") is False


def test_blob_pointer_conflicts_do_not_overwrite_and_auth_errors_are_not_cache_misses(config):
    container = BlobContainer()
    with patch("armbackup.archive.private_storage_check"), patch(
        "armbackup.archive.ContainerClient", return_value=container,
    ), patch("armbackup.archive.BlobLeaseClient"):
        archive = BlobArchive(config, Mock())
        view = StateView(archive, "/scope", "config-v1")
        with archive.guard("state-view"):
            assert archive.replace_pointer(view.pointer, b"initial", None)
            assert not archive.replace_pointer(view.pointer, b"stale", None)
            assert not archive.replace_pointer(view.pointer, b"stale", "wrong-etag")
            with pytest.raises(BackupError, match="Only state view"):
                archive.replace_pointer("runs/run/manifest.json", b"bad", None)
        assert archive.read_pointer(view.pointer)[0] == b"initial"
        with patch.object(container, "download_blob", side_effect=HttpResponseError("secret-token")):
            with pytest.raises(BackupError, match="pointer read failed") as error:
                archive.read_pointer(view.pointer)
            assert "secret-token" not in str(error.value)


def test_blob_collection_status_survives_new_reader_and_uses_conditional_updates(config):
    container = BlobContainer()
    with patch("armbackup.archive.private_storage_check"), patch(
        "armbackup.archive.ContainerClient", return_value=container,
    ), patch("armbackup.archive.BlobLeaseClient"):
        archive = BlobArchive(config, Mock())
        view = StateView(archive, "/scope", "config-v1")
        view.record_collection({"id": "attempt", "status": "Running"})
        view.record_collection({"id": "attempt", "status": "Failed", "error": "ARM denied"})
        reader = StateView(archive, "/scope", "config-v1")
        container.downloads.clear()
        container.lists = 0
        assert reader.collection_status()["error"] == "ARM denied"
        assert len(container.downloads) == 1
        assert container.lists == 0
        updates = [call for call in container.uploads if "/views/status/" in call[0]]
        assert updates[0][1:] == (False, None, None)
        assert updates[1][1] is True and updates[1][2]
        assert updates[1][3] is MatchConditions.IfNotModified
        with pytest.raises(BackupError, match="Another collector"):
            view.record_collection({"id": "older-attempt", "status": "Succeeded"})
        assert reader.collection_status()["status"] == "Failed"


def test_blob_cache_delete_requires_matching_etag_and_rejects_original_backup_paths(config):
    container = BlobContainer()
    with patch("armbackup.archive.private_storage_check"), patch(
        "armbackup.archive.ContainerClient", return_value=container,
    ), patch("armbackup.archive.BlobLeaseClient"):
        archive = BlobArchive(config, Mock())
        name = "console/views/objects/" + "a" * 64 + ".json"
        archive.put(name, b"partial")
        etag = archive.read_pointer(name)[1]
        with archive.guard("state-view"):
            assert not archive.delete_view_artifact(name, "stale")
            assert archive.read_pointer(name)[0] == b"partial"
            assert archive.delete_view_artifact(name, etag)
            with pytest.raises(BackupError, match="Only intermediate"):
                archive.delete_view_artifact("runs/run/manifest.json", etag)
        assert archive.read_pointer(name) is None
