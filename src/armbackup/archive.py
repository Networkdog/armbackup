from __future__ import annotations

import ipaddress
import re
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from azure.core import MatchConditions
from azure.core.credentials import TokenCredential
from azure.core.exceptions import (
    AzureError,
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)
from azure.storage.blob import BlobLeaseClient, ContainerClient

from armbackup.config import Config
from armbackup.contracts import (
    BackupError,
    JsonObject,
    require_managed_delete,
    require_mutable_metadata,
    require_purge_prefix,
    require_view_artifact,
    validate_explore_prefix,
)


def private_storage_check(url: str) -> None:
    host = urlsplit(url).hostname
    if host is None:
        raise BackupError("Storage URL has no host")
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    except socket.gaierror as exc:
        raise BackupError("Storage DNS resolution failed") from exc
    networks = [ipaddress.ip_network(n) for n in
                ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")]
    if not addresses or any(
        not any(ipaddress.ip_address(a) in n for n in networks) for a in addresses
    ):
        raise BackupError("Storage DNS must resolve only to private addresses; public path refused")


class BlobArchive:
    def __init__(
        self, config: Config, credential: TokenCredential, *,
        auto_create_container: bool = False, defer_preflight: bool = False,
    ) -> None:
        self._storage_url = config.storage_url
        self._require_private = config.require_private_storage
        self._auto_create = auto_create_container
        self._ready = False
        self._ready_lock = threading.Lock()
        self.container = ContainerClient(
            config.storage_url, config.container, credential=credential,
            connection_timeout=10, read_timeout=config.timeout, retry_total=config.retries,
        )
        self.prefix = config.prefix
        self._lost = threading.Event()
        if not defer_preflight:
            self._ensure_ready()

    @staticmethod
    def _storage_error(prefix: str, exc: AzureError) -> BackupError:
        status = getattr(exc, "status_code", None)
        raw_code = getattr(exc, "error_code", None)
        raw_code = getattr(raw_code, "value", raw_code)
        code = raw_code if isinstance(raw_code, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", raw_code) else ""
        detail = (
            f" (HTTP {status}{f' {code}' if code else ''})"
            if isinstance(status, int)
            else (f" ({code})" if code else "")
        )
        return BackupError(f"{prefix}: {type(exc).__name__}{detail}")

    @classmethod
    def _preflight_error(cls, exc: AzureError) -> BackupError:
        return cls._storage_error("Blob container preflight failed", exc)

    def _ensure_ready(self) -> None:
        if self._ready:
            return
        with self._ready_lock:
            if self._ready:
                return
            if self._require_private:
                private_storage_check(self._storage_url)
            try:
                self.container.get_container_properties()
            except ResourceNotFoundError as exc:
                if not self._auto_create:
                    raise self._preflight_error(exc) from exc
                try:
                    self.container.create_container()
                except ResourceExistsError:
                    pass
                except AzureError as create_exc:
                    if getattr(create_exc, "status_code", None) != 409:
                        raise self._preflight_error(create_exc) from create_exc
            except AzureError as exc:
                raise self._preflight_error(exc) from exc
            self._ready = True

    def put_if_absent(self, name: str, content: bytes) -> bool:
        self._ensure_ready()
        try:
            self.container.upload_blob(self._name(name), content, overwrite=False)
            return True
        except ResourceExistsError:
            return False
        except AzureError as exc:
            if getattr(exc, "status_code", None) == 409:
                return False
            raise self._storage_error("Blob write failed", exc) from exc

    def bootstrap(self, *, metadata: bytes | None = None, seed_dir: Path | None = None) -> int:
        """Initializes the isolated container and seeds write-once blobs from App Service startup."""
        self._ensure_ready()
        seeded = 0
        if metadata is not None and self.put_if_absent("console/bootstrap.json", metadata):
            seeded += 1
        if seed_dir is not None and seed_dir.is_dir():
            for item in sorted(seed_dir.rglob("*")):
                if item.is_file():
                    rel = item.relative_to(seed_dir).as_posix()
                    if self.put_if_absent(rel, item.read_bytes()):
                        seeded += 1
        return seeded

    def _name(self, name: str) -> str:
        if name.startswith("/") or "\\" in name or any(x in {"", ".", ".."} for x in name.split("/")):
            raise BackupError("Unsafe archive path")
        return f"{self.prefix}/{name}"

    def put(self, name: str, content: bytes) -> None:
        self.assert_lock()
        self._ensure_ready()
        try:
            self.container.upload_blob(self._name(name), content, overwrite=False)
        except AzureError as exc:
            raise self._storage_error("Blob write failed", exc) from exc

    def get(self, name: str) -> bytes:
        self._ensure_ready()
        try:
            return self.container.download_blob(self._name(name)).readall()
        except AzureError as exc:
            raise self._storage_error("Blob read failed", exc) from exc

    def get_range(self, name: str, offset: int, length: int) -> bytes:
        if type(offset) is not int or offset < 0 or type(length) is not int or length <= 0:
            raise BackupError("Archive byte range requires offset >= 0 and length > 0")
        self._ensure_ready()
        try:
            return self.container.download_blob(self._name(name), offset=offset, length=length).readall()
        except AzureError as exc:
            raise self._storage_error("Blob range read failed", exc) from exc

    def names(self, prefix: str, *, limit: int = 1000) -> list[str]:
        if not 1 <= limit <= 10000:
            raise BackupError("Archive listing limit must be in 1..10000")
        self._ensure_ready()
        root = self._name(prefix)
        try:
            result: list[str] = []
            for entry in self.container.list_blobs(name_starts_with=root):
                result.append(entry.name[len(self.prefix) + 1:])
                if len(result) > limit:
                    raise BackupError("Archive listing exceeds configured limit; narrow the prefix")
            return sorted(result)
        except AzureError as exc:
            raise self._storage_error("Blob listing failed", exc) from exc

    def list_entries(self, prefix: str, *, limit: int = 10000) -> list[JsonObject]:
        if type(limit) is not int or not 1 <= limit <= 50000:
            raise BackupError("Archive entry listing limit must be in 1..50000")
        self._ensure_ready()
        root = f"{self.prefix}/" if prefix == "" else self._name(prefix)
        try:
            items: list[JsonObject] = []
            for entry in self.container.list_blobs(name_starts_with=root):
                full_name = str(entry.name)
                size = int(getattr(entry, "size", 0) or 0)
                if full_name.endswith("/") and size == 0:
                    continue
                if not full_name.startswith(f"{self.prefix}/"):
                    continue
                rel_name = full_name[len(self.prefix) + 1:]
                modified = getattr(entry, "last_modified", None)
                last_modified = (
                    modified.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
                    if isinstance(modified, datetime) else ""
                )
                items.append({
                    "name": rel_name,
                    "size": size,
                    "etag": str(getattr(entry, "etag", "") or ""),
                    "lastModified": last_modified,
                    "tier": str(getattr(entry, "blob_tier", "") or ""),
                })
                if len(items) > limit:
                    raise BackupError("Archive entry listing exceeds configured limit; narrow the prefix")
            items.sort(key=lambda item: str(item["name"]))
            return items
        except AzureError as exc:
            raise self._storage_error("Blob listing failed", exc) from exc

    def explore(self, prefix: str = "", *, limit: int = 10000) -> JsonObject:
        if type(limit) is not int or not 1 <= limit <= 20000:
            raise BackupError("Archive explore limit must be in 1..20000")
        self._ensure_ready()
        cleaned = validate_explore_prefix(prefix)
        try:
            iterator = (
                self.container.list_blobs(name_starts_with=f"{cleaned}/")
                if cleaned else self.container.list_blobs()
            )
            blobs: list[JsonObject] = []
            truncated = False
            for entry in iterator:
                name = str(entry.name)
                size = int(getattr(entry, "size", 0) or 0)
                if name.endswith("/") and size == 0:
                    continue
                if len(blobs) >= limit:
                    truncated = True
                    break
                modified = getattr(entry, "last_modified", None)
                last_modified = (
                    modified.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
                    if isinstance(modified, datetime) else ""
                )
                settings = getattr(entry, "content_settings", None)
                content_type = str(getattr(settings, "content_type", "") or "")
                tier = str(getattr(entry, "blob_tier", "") or "")
                blobs.append({
                    "name": name,
                    "size": size,
                    "lastModified": last_modified,
                    **({"contentType": content_type} if content_type else {}),
                    **({"tier": tier} if tier else {}),
                })
            blobs.sort(key=lambda item: str(item["name"]))
            return {
                "blobs": blobs,
                "truncated": truncated,
                "scanLimit": limit,
                "prefix": cleaned,
                "configuredPrefix": self.prefix,
            }
        except AzureError as exc:
            raise self._storage_error("Blob listing failed", exc) from exc

    def read_pointer(self, name: str) -> tuple[bytes, str] | None:
        self._ensure_ready()
        try:
            download = self.container.download_blob(self._name(name))
            return download.readall(), download.properties.etag
        except ResourceNotFoundError:
            return None
        except AzureError as exc:
            raise self._storage_error("Blob pointer read failed", exc) from exc

    def replace_pointer(self, name: str, content: bytes, etag: str | None) -> bool:
        self.assert_lock()
        self._ensure_ready()
        if not re.fullmatch(r"console/views/(?:heads|status)/[a-f0-9]{64}\.json", name):
            raise BackupError("Only state view pointers may be replaced")
        try:
            if etag is None:
                self.container.upload_blob(self._name(name), content, overwrite=False)
            else:
                self.container.upload_blob(self._name(name), content, overwrite=True,
                                           etag=etag, match_condition=MatchConditions.IfNotModified)
            return True
        except (ResourceExistsError, ResourceModifiedError):
            return False
        except AzureError as exc:
            raise self._storage_error("Blob pointer publication failed", exc) from exc

    def replace_mutable(self, name: str, content: bytes, etag: str | None) -> bool:
        self.assert_lock()
        self._ensure_ready()
        require_mutable_metadata(name)
        try:
            if etag is None:
                self.container.upload_blob(self._name(name), content, overwrite=False)
            elif etag == "*":
                self.container.upload_blob(self._name(name), content, overwrite=True)
            else:
                self.container.upload_blob(
                    self._name(name), content, overwrite=True,
                    etag=etag, match_condition=MatchConditions.IfNotModified,
                )
            return True
        except (ResourceExistsError, ResourceModifiedError):
            return False
        except AzureError as exc:
            raise self._storage_error("Mutable metadata publication failed", exc) from exc

    def delete_view_artifact(self, name: str, etag: str) -> bool:
        self.assert_lock()
        self._ensure_ready()
        require_view_artifact(name)
        try:
            self.container.delete_blob(self._name(name), etag=etag, match_condition=MatchConditions.IfNotModified)
            return True
        except ResourceNotFoundError:
            return True
        except ResourceModifiedError:
            return False
        except AzureError as exc:
            raise self._storage_error("Cache artifact deletion failed", exc) from exc

    def delete_managed(self, name: str, *, etag: str | None = None) -> bool:
        self.assert_lock()
        self._ensure_ready()
        require_managed_delete(name)
        try:
            if etag is None:
                self.container.delete_blob(self._name(name))
            else:
                self.container.delete_blob(
                    self._name(name), etag=etag, match_condition=MatchConditions.IfNotModified,
                )
            return True
        except ResourceNotFoundError:
            return True
        except ResourceModifiedError:
            return False
        except AzureError as exc:
            raise self._storage_error("Managed storage deletion failed", exc) from exc

    def set_tier(self, name: str, tier: str) -> bool:
        self.assert_lock()
        self._ensure_ready()
        if not re.fullmatch(r"runs/v2/\d{4}/\d{2}/[A-Za-z0-9_-]{1,80}\.pack", name) or tier not in {"Hot", "Cool"}:
            raise BackupError("Only v2 backup packs may transition between Hot and Cool tiers")
        try:
            self.container.get_blob_client(self._name(name)).set_standard_blob_tier(tier)
            return True
        except AzureError:
            return False

    def purge(self, prefix: str) -> int:
        self.assert_lock()
        self._ensure_ready()
        require_purge_prefix(prefix)
        deleted = 0
        try:
            for entry in self.container.list_blobs(name_starts_with=self._name(prefix) + "/"):
                self.container.delete_blob(entry.name)
                deleted += 1
        except ResourceNotFoundError:
            pass
        except AzureError as exc:
            raise self._storage_error(f"Backup purge failed after {deleted} blobs", exc) from exc
        return deleted

    def assert_lock(self) -> None:
        if self._lost.is_set():
            raise BackupError("Backup scope lease was lost")

    def held(self, key: str) -> bool:
        self._ensure_ready()
        try:
            lock = self.container.get_blob_client(self._name(f"locks/{key}.lock")).get_blob_properties()
        except ResourceNotFoundError:
            return False
        except AzureError as exc:
            raise self._storage_error("Cannot read scope lock", exc) from exc
        return bool(lock.lease.state == "leased")

    @contextmanager
    def guard(self, key: str) -> Iterator[None]:
        self._ensure_ready()
        blob = self.container.get_blob_client(self._name(f"locks/{key}.lock"))
        try:
            blob.upload_blob(b"lock", overwrite=False)
        except ResourceExistsError:
            pass
        except AzureError as exc:
            # A leased lock blob answers 412 LeaseIdMissing, not "already exists"; acquiring it reports the conflict.
            if getattr(exc, "status_code", None) != 412:
                raise self._storage_error("Cannot initialize scope lock", exc) from exc
        lease = BlobLeaseClient(blob)
        try:
            lease.acquire(lease_duration=60)
        except AzureError as exc:
            raise self._storage_error("Cannot acquire scope lock", exc) from exc
        stop = threading.Event()

        def renew() -> None:
            while not stop.wait(20):
                try:
                    lease.renew()
                except AzureError:
                    self._lost.set()
                    return

        thread = threading.Thread(target=renew, name="scope-lease", daemon=True)
        thread.start()
        try:
            yield
            self.assert_lock()
        finally:
            stop.set()
            thread.join(timeout=30)
            try:
                lease.release()
            except AzureError as exc:
                raise BackupError(f"Scope lock release failed: {type(exc).__name__}") from exc
