from __future__ import annotations

import os
import re
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from armbackup.contracts import (
    BackupError,
    JsonObject,
    digest,
    require_managed_delete,
    require_mutable_metadata,
    require_purge_prefix,
    require_view_artifact,
    validate_explore_prefix,
)


def resolved_path(path: Path) -> Path:
    result = path.resolve()
    if sys.platform == "win32":
        name = str(result)
        # Concurrent directory creation can leave the Windows extended namespace prefix.
        if name.startswith("\\\\?\\UNC\\"):
            return Path("\\\\" + name[8:])
        if name.startswith("\\\\?\\") and len(name) > 6 and name[4].isalpha() and name[5:7] == ":\\":
            return Path(name[4:])
    return result


class LocalArchive:
    """Explicit local lab storage, not a fallback or a substitute for private Blob validation."""

    def __init__(self, root: Path) -> None:
        if root.is_symlink():
            raise BackupError("Local archive root must not be a symlink")
        self.root = resolved_path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._mutex = threading.Lock()
        self._locked = False

    def _path(self, name: str) -> Path:
        if (not name or name.startswith("/") or "\\" in name
                or any(part in {"", ".", ".."} for part in name.split("/"))):
            raise BackupError("Unsafe local archive path")
        path = self.root.joinpath(*name.split("/"))
        if any(parent.is_symlink() for parent in (path, *path.parents) if parent != self.root.parent):
            raise BackupError("Symlinks are not allowed in the local archive")
        if not resolved_path(path).is_relative_to(self.root):
            raise BackupError("Local archive path escapes its root")
        return path

    def put(self, name: str, content: bytes) -> None:
        path = self._path(name)
        temporary: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".writing-", delete=False) as file:
                temporary = Path(file.name)
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            os.link(temporary, path)
        except OSError as exc:
            raise BackupError(f"Local archive write failed: {type(exc).__name__}") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def get(self, name: str) -> bytes:
        try:
            return self._path(name).read_bytes()
        except OSError as exc:
            raise BackupError(f"Local archive read failed: {type(exc).__name__}") from exc

    def get_range(self, name: str, offset: int, length: int) -> bytes:
        if type(offset) is not int or offset < 0 or type(length) is not int or length <= 0:
            raise BackupError("Local archive byte range requires offset >= 0 and length > 0")
        try:
            with self._path(name).open("rb") as file:
                file.seek(offset)
                data = file.read(length)
            if not data:
                raise BackupError("Local archive range read out of bounds")
            return data
        except OSError as exc:
            raise BackupError(f"Local archive range read failed: {type(exc).__name__}") from exc

    def read_pointer(self, name: str) -> tuple[bytes, str] | None:
        try:
            content = self._path(name).read_bytes()
            return content, digest(content)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise BackupError(f"Local pointer read failed: {type(exc).__name__}") from exc

    def replace_pointer(self, name: str, content: bytes, etag: str | None) -> bool:
        self.assert_lock()
        if not re.fullmatch(r"console/views/(?:heads|status)/[a-f0-9]{64}\.json", name):
            raise BackupError("Only state view pointers may be replaced")
        current = self.read_pointer(name)
        if (current[1] if current else None) != etag:
            return False
        path, temporary = self._path(name), None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".writing-", delete=False) as file:
                temporary = Path(file.name)
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
            return True
        except OSError as exc:
            raise BackupError(f"Local pointer publication failed: {type(exc).__name__}") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def replace_mutable(self, name: str, content: bytes, etag: str | None) -> bool:
        self.assert_lock()
        require_mutable_metadata(name)
        current = self.read_pointer(name)
        if etag != "*" and (current[1] if current else None) != etag:
            return False
        path, temporary = self._path(name), None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".writing-", delete=False) as file:
                temporary = Path(file.name)
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
            return True
        except OSError as exc:
            raise BackupError(f"Local mutable metadata publication failed: {type(exc).__name__}") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def delete_view_artifact(self, name: str, etag: str) -> bool:
        self.assert_lock()
        require_view_artifact(name)
        current = self.read_pointer(name)
        if current is None:
            return True
        if current[1] != etag:
            return False
        try:
            self._path(name).unlink()
            return True
        except OSError as exc:
            raise BackupError(f"Local cache artifact deletion failed: {type(exc).__name__}") from exc

    def delete_managed(self, name: str, *, etag: str | None = None) -> bool:
        self.assert_lock()
        require_managed_delete(name)
        path = self._path(name)
        if etag is not None:
            current = self.read_pointer(name)
            if current is None:
                return True
            if current[1] != etag:
                return False
        try:
            path.unlink(missing_ok=True)
            parent = path.parent
            while parent != self.root and parent.is_relative_to(self.root):
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
            return True
        except OSError as exc:
            raise BackupError(f"Local managed storage deletion failed: {type(exc).__name__}") from exc

    def set_tier(self, name: str, tier: str) -> bool:
        self.assert_lock()
        if not re.fullmatch(r"runs/v2/\d{4}/\d{2}/[A-Za-z0-9_-]{1,80}\.pack", name) or tier not in {"Hot", "Cool"}:
            raise BackupError("Only v2 backup packs may transition between Hot and Cool tiers")
        self._path(name)
        return False

    def purge(self, prefix: str) -> int:
        self.assert_lock()
        require_purge_prefix(prefix)
        root = self._path(prefix)
        deleted = 0
        try:
            if root.is_dir():
                for path in sorted(root.rglob("*"), reverse=True):
                    if path.is_file():
                        path.unlink()
                        deleted += 1
                    else:
                        path.rmdir()
                root.rmdir()
        except OSError as exc:
            raise BackupError(f"Local backup purge failed: {type(exc).__name__}") from exc
        return deleted

    def _iter_matching_files(self, prefix: str) -> Iterator[tuple[Path, str]]:
        if prefix == "":
            for path in self.root.rglob("*"):
                if path.name.startswith(".writing-") or not path.is_file():
                    continue
                rel_name = path.relative_to(self.root).as_posix()
                self._path(rel_name)
                yield path, rel_name
            return

        target = self._path(prefix)
        scan_parent = target.parent
        if not scan_parent.is_dir():
            return
        leaf_prefix = target.name
        for entry in scan_parent.iterdir():
            if not entry.name.startswith(leaf_prefix) or entry.name.startswith(".writing-"):
                continue
            if entry.is_file():
                rel_name = entry.relative_to(self.root).as_posix()
                if rel_name.startswith(prefix):
                    self._path(rel_name)
                    yield entry, rel_name
            elif entry.is_dir() and not entry.is_symlink():
                for sub in entry.rglob("*"):
                    if sub.name.startswith(".writing-") or not sub.is_file():
                        continue
                    rel_name = sub.relative_to(self.root).as_posix()
                    if rel_name.startswith(prefix):
                        self._path(rel_name)
                        yield sub, rel_name
            elif entry.is_symlink():
                self._path(entry.relative_to(self.root).as_posix())

    def names(self, prefix: str, *, limit: int = 1000) -> list[str]:
        if not 1 <= limit <= 10000:
            raise BackupError("Local archive listing limit must be in 1..10000")
        self._path(prefix)
        try:
            result: list[str] = []
            for _, name in self._iter_matching_files(prefix):
                result.append(name)
                if len(result) > limit:
                    raise BackupError("Local archive listing exceeds limit; narrow its prefix")
            return sorted(result)
        except OSError as exc:
            raise BackupError(f"Local archive listing failed: {type(exc).__name__}") from exc

    def list_entries(self, prefix: str, *, limit: int = 10000) -> list[JsonObject]:
        if type(limit) is not int or not 1 <= limit <= 50000:
            raise BackupError("Local archive entry listing limit must be in 1..50000")
        if prefix != "":
            self._path(prefix)
        try:
            items: list[JsonObject] = []
            for path, rel_name in self._iter_matching_files(prefix):
                try:
                    stat = path.stat()
                except FileNotFoundError:
                    continue
                items.append({
                    "name": rel_name,
                    "size": int(stat.st_size),
                    "etag": f"{stat.st_size}:{stat.st_mtime_ns}",
                    "lastModified": (
                        datetime.fromtimestamp(stat.st_mtime, UTC)
                        .isoformat(timespec="seconds")
                        .replace("+00:00", "Z")
                    ),
                    "tier": "",
                })
                if len(items) > limit:
                    raise BackupError("Local archive entry listing exceeds limit; narrow its prefix")
            items.sort(key=lambda item: str(item["name"]))
            return items
        except OSError as exc:
            raise BackupError(f"Local archive listing failed: {type(exc).__name__}") from exc

    def explore(self, prefix: str = "", *, limit: int = 10000) -> JsonObject:
        if type(limit) is not int or not 1 <= limit <= 20000:
            raise BackupError("Local archive explore limit must be in 1..20000")
        cleaned = validate_explore_prefix(prefix)
        target_root = self._path(cleaned) if cleaned else self.root
        try:
            blobs: list[JsonObject] = []
            truncated = False
            if target_root.exists():
                for dirpath, dirnames, filenames in os.walk(target_root, followlinks=True):
                    dirnames.sort()
                    filenames.sort()
                    base = Path(dirpath)
                    if base.is_symlink():
                        raise BackupError("Symlinks are not allowed in the local archive")
                    for filename in filenames:
                        if filename.startswith(".writing-"):
                            continue
                        candidate = base / filename
                        rel_name = candidate.relative_to(self.root).as_posix()
                        self._path(rel_name)
                        if cleaned and not rel_name.startswith(f"{cleaned}/"):
                            continue
                        if len(blobs) >= limit:
                            truncated = True
                            break
                        try:
                            stat = candidate.stat()
                        except FileNotFoundError:
                            continue
                        content_type = (
                            "application/json" if rel_name.endswith(".json")
                            else "application/gzip" if rel_name.endswith(".gz")
                            else "application/octet-stream" if rel_name.endswith(".pack")
                            else ""
                        )
                        blobs.append({
                            "name": rel_name,
                            "size": int(stat.st_size),
                            "lastModified": (
                                datetime.fromtimestamp(stat.st_mtime, UTC)
                                .isoformat(timespec="seconds")
                                .replace("+00:00", "Z")
                            ),
                            **({"contentType": content_type} if content_type else {}),
                        })
                    if truncated:
                        break
            blobs.sort(key=lambda item: str(item["name"]))
            return {
                "blobs": blobs,
                "truncated": truncated,
                "scanLimit": limit,
                "prefix": cleaned,
                "configuredPrefix": "",
            }
        except OSError as exc:
            raise BackupError(f"Local archive listing failed: {type(exc).__name__}") from exc

    def assert_lock(self) -> None:
        if not self._locked:
            raise BackupError("Local capture lock is not held")

    @staticmethod
    def _file_lock(file: BinaryIO, *, release: bool = False) -> None:
        file.seek(0)
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK if release else msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(file.fileno(), fcntl.LOCK_UN if release else fcntl.LOCK_EX | fcntl.LOCK_NB)

    def held(self, key: str) -> bool:
        try:
            with self.guard(key):
                return False
        except BackupError:
            return True

    @contextmanager
    def guard(self, key: str) -> Iterator[None]:
        if not self._mutex.acquire(blocking=False):
            raise BackupError("A local capture operation is already running")
        try:
            lock_path = self._path(f"locks/{key}.lock")
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            with lock_path.open("a+b") as file:
                if file.tell() == 0:
                    file.write(b"\0")
                    file.flush()
                try:
                    self._file_lock(file)
                except OSError as exc:
                    raise BackupError("Another process holds the local capture lock") from exc
                self._locked = True
                try:
                    yield
                    self.assert_lock()
                finally:
                    self._locked = False
                    self._file_lock(file, release=True)
        finally:
            self._mutex.release()
