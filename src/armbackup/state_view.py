from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from azure.core.exceptions import AzureError

from armbackup.contracts import (
    BackupError,
    BrowseArchive,
    JsonObject,
    digest,
    encode_json,
    object_value,
    safe_error_diagnostics,
    utc_now,
)

LOGGER = logging.getLogger(__name__)
FRESH_SECONDS = 300
SNAPSHOT_MAX_AGE_SECONDS = 900
_MISSING = object()
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def display_content_hash(state: JsonObject) -> str:
    content = {key: value for key, value in state.items()
               if key not in {"startedAt", "observedAt", "materializedView", "viewRefresh", "cacheRecovery", "collection"}}
    content["current"] = {
        identifier: {key: value for key, value in observed.items() if key != "observedAt"}
        for identifier, observed in state["current"].items()
    }
    if isinstance(content.get("changeHistory"), dict):
        content["changeHistory"] = {
            key: value for key, value in content["changeHistory"].items() if key != "generatedAt"
        }
    return digest(encode_json(content))


class InvalidStateView(BackupError):
    def __init__(self, message: str, artifacts: dict[str, str]) -> None:
        super().__init__(message)
        self.artifacts = dict(artifacts)


class StateView:
    def __init__(self, archive: BrowseArchive, scope: str, identity: str) -> None:
        self.archive, self.scope, self.identity = archive, scope, identity

    @property
    def key(self) -> str:
        return digest(encode_json({"scope": self.scope, "identity": self.identity}))

    @property
    def pointer(self) -> str:
        return f"console/views/heads/{self.key}.json"

    def generation(self) -> str:
        names = {prefix: self.archive.names(prefix, limit=10000)
                 for prefix in ("runs", "console/jobs", "console/policies", "console/labels")}
        return digest(encode_json(names))

    def read(
        self,
        *,
        direct_only: bool = False,
        prefetched_pointer: object = _MISSING,
        object_lookup: Callable[[str], JsonObject | None] | None = None,
    ) -> JsonObject | None:
        pointer = (
            self.archive.read_pointer(self.pointer)
            if prefetched_pointer is _MISSING
            else prefetched_pointer
        )
        if pointer is not None:
            if not isinstance(pointer, tuple) or len(pointer) != 2:
                raise BackupError("Prefetched state view pointer tuple is invalid")
            artifacts = {self.pointer: pointer[1]}
            head = self._document(pointer[0], "state view pointer", artifacts)
            if (head.get("schemaVersion") != 1
                    or head.get("scope") != self.scope or head.get("identity") != self.identity):
                raise InvalidStateView("State view pointer scope/config mismatch", artifacts)
            name = head.get("marker")
            if not isinstance(name, str) or not re.fullmatch(r"console/views/complete/[A-Za-z0-9_-]+\.json", name):
                raise InvalidStateView("State view pointer marker path is invalid", artifacts)
            marker = self.archive.read_pointer(name)
            if marker is None:
                raise InvalidStateView("State view completion marker is missing", artifacts)
            artifacts[name] = marker[1]
            if digest(marker[0]) != head.get("markerSha256"):
                raise InvalidStateView("State view marker integrity verification failed", artifacts)
            document = self._document(marker[0], "state view marker", artifacts)
            if document.get("scope") != self.scope or document.get("identity") != self.identity:
                raise InvalidStateView("State view marker scope/config mismatch", {self.pointer: pointer[1]})
            return self._read_marker(document, artifacts, object_lookup=object_lookup)
        if direct_only:
            return None
        # One-time compatibility path; new publications use a scope-specific direct pointer.
        markers = self.archive.names("console/views/complete", limit=10000)
        for name in reversed(markers):
            entry = self.archive.read_pointer(name)
            if entry is None:
                raise InvalidStateView("State view completion marker is missing", {})
            legacy_marker = self._document(entry[0], "state view marker", {name: entry[1]})
            if legacy_marker.get("scope") == self.scope and legacy_marker.get("identity") == self.identity:
                return self._read_marker(legacy_marker, {name: entry[1]}, object_lookup=object_lookup)
        return None

    @property
    def status_pointer(self) -> str:
        return f"console/views/status/{self.key}.json"

    def collection_status(self) -> JsonObject:
        entry = self.archive.read_pointer(self.status_pointer)
        if entry is None:
            return {"status": "NotStarted"}
        record = self._document(entry[0], "collection status", {})
        if (record.get("schemaVersion") != 1 or record.get("scope") != self.scope
                or record.get("identity") != self.identity
                or record.get("status") not in {"Running", "Succeeded", "Failed"}
                or not isinstance(record.get("id"), str)):
            raise BackupError("Collection status scope/config or format mismatch")
        return record

    def record_collection(self, record: JsonObject) -> None:
        with self.archive.guard("state-view"):
            previous = self.archive.read_pointer(self.status_pointer)
            if previous is not None and record["status"] != "Running":
                current = self._document(previous[0], "collection status", {})
                if current.get("id") != record["id"]:
                    raise BackupError("Another collector replaced this collection attempt")
            payload = encode_json({
                **record, "schemaVersion": 1, "scope": self.scope, "identity": self.identity,
            })
            if not self.archive.replace_pointer(
                self.status_pointer, payload, previous[1] if previous else None,
            ):
                raise BackupError("Collection status changed during publication")

    @staticmethod
    def _document(raw: bytes, label: str, artifacts: dict[str, str]) -> JsonObject:
        try:
            return object_value(json.loads(raw), label)
        except (ValueError, UnicodeError, BackupError) as exc:
            raise InvalidStateView(f"{label}: invalid or incomplete JSON", artifacts) from exc

    def _read_marker(
        self,
        marker: JsonObject,
        artifacts: dict[str, str],
        *,
        object_lookup: Callable[[str], JsonObject | None] | None = None,
    ) -> JsonObject:
        if (marker.get("schemaVersion") != 1
                or marker.get("scope") != self.scope or marker.get("identity") != self.identity):
            raise InvalidStateView("State view marker scope/config mismatch", artifacts)
        created_at = marker.get("createdAt")
        if not isinstance(created_at, str):
            raise InvalidStateView("State view timestamp is invalid", artifacts)
        try:
            moment = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise InvalidStateView("State view timestamp is invalid", artifacts) from exc
        if moment.tzinfo is None:
            raise InvalidStateView("State view timestamp requires a timezone", artifacts)
        age = datetime.now(UTC) - moment
        if age < timedelta():
            raise InvalidStateView("State view timestamp is in the future", artifacts)
        sha = marker.get("sha256")
        if not isinstance(sha, str) or not _HEX64_RE.fullmatch(sha):
            raise InvalidStateView("State view marker hash is invalid", artifacts)
        if not isinstance(marker.get("generation"), str):
            raise InvalidStateView("State view input generation is invalid", artifacts)
        marker_csha = marker.get("contentSha256")
        cached_csha = marker_csha if isinstance(marker_csha, str) and _HEX64_RE.fullmatch(marker_csha) else ""
        in_mem_state = object_lookup(sha) if object_lookup is not None else None
        if in_mem_state is not None:
            state = in_mem_state
            if (not isinstance(state.get("workspace"), dict)
                    or state["workspace"].get("scope") != self.scope or state.get("mode") != "live-lab"):
                raise InvalidStateView("State view scope/mode mismatch", artifacts)
            content_sha = cached_csha or display_content_hash(state)
        else:
            object_name = f"console/views/objects/{sha}.json"
            payload = self.archive.read_pointer(object_name)
            if payload is None:
                raise InvalidStateView("State view object is missing", artifacts)
            if digest(payload[0]) != sha:
                raise InvalidStateView(
                    "State view integrity verification failed", {**artifacts, object_name: payload[1]},
                )
            state = self._document(payload[0], "state view", {**artifacts, object_name: payload[1]})
            if (not isinstance(state.get("workspace"), dict)
                    or state["workspace"].get("scope") != self.scope or state.get("mode") != "live-lab"):
                raise InvalidStateView("State view scope/mode mismatch", artifacts)
            try:
                self._validate_state(state)
                content_sha = cached_csha or display_content_hash(state)
            except BackupError as exc:
                raise InvalidStateView(str(exc), {**artifacts, object_name: payload[1]}) from exc
        return {**state, "materializedView": {"cached": True, "createdAt": marker["createdAt"],
                                             "sha256": sha, "generation": marker["generation"],
                                             "contentSha256": content_sha,
                                             "expired": age.total_seconds() > FRESH_SECONDS,
                                             "requiresLiveRefresh": True}}

    def _validate_state(self, state: JsonObject) -> None:
        if (state.get("schemaVersion") != 1 or state.get("mode") != "live-lab"
                or not isinstance(state.get("workspace"), dict)
                or state["workspace"].get("scope") != self.scope
                or any(not isinstance(state.get(name), list) for name in ("resources", "runs", "scopes"))
                or any(not isinstance(state.get(name), dict) for name in ("current", "policy"))
                or any(not isinstance(observed, dict) for observed in state.get("current", {}).values())
                or not isinstance(state.get("observedAt"), str)):
            raise BackupError("State view DTO is incomplete or outside its configured scope")
        try:
            observed = datetime.fromisoformat(state["observedAt"].replace("Z", "+00:00"))
        except ValueError as exc:
            raise BackupError("State view observation timestamp is invalid") from exc
        if observed.tzinfo is None:
            raise BackupError("State view observation timestamp requires a timezone")
        if "startedAt" in state:
            try:
                started = datetime.fromisoformat(state["startedAt"].replace("Z", "+00:00"))
            except (AttributeError, ValueError) as exc:
                raise BackupError("State view collection start timestamp is invalid") from exc
            if started.tzinfo is None or started > observed:
                raise BackupError("State view collection start timestamp is outside its observation")

    def repair(self, error: InvalidStateView) -> list[str]:
        removed: list[str] = []
        with self.archive.guard("state-view"):
            if self.pointer in error.artifacts:
                expected = error.artifacts[self.pointer]
                current = self.archive.read_pointer(self.pointer)
                if current is not None and current[1] != expected:
                    LOGGER.warning("State cache changed before repair; preserving the replacement")
                    return removed
            ordered = sorted(error.artifacts, key=lambda name: name != self.pointer)
            for name in ordered:
                if self.archive.delete_view_artifact(name, error.artifacts[name]):
                    removed.append(name)
                else:
                    LOGGER.warning("State cache artifact changed during repair: %s", name)
                    if name == self.pointer:
                        return removed
            LOGGER.warning("Removed %d intermediate cache artifacts after %s", len(removed), error)
        return removed

    def build(self, loader: Callable[[], JsonObject]) -> JsonObject:
        previous = self.archive.read_pointer(self.pointer)
        before = self.generation()
        state = loader()
        self._validate_state(state)
        after = self.generation()
        if before != after:
            return {**state, "materializedView": {"cached": False, "persisted": False,
                                                 "reason": "Inputs changed during observation"}}
        payload = encode_json(state)
        sha = digest(payload)
        content_sha = display_content_hash(state)
        with self.archive.guard("state-view"):
            if self.generation() != after:
                return {**state, "materializedView": {"cached": False, "persisted": False,
                                                     "reason": "Inputs changed before publication"}}
            object_name = f"console/views/objects/{sha}.json"
            existing = self.archive.read_pointer(object_name)
            if existing is not None and digest(existing[0]) != sha:
                if not self.archive.delete_view_artifact(object_name, existing[1]):
                    raise BackupError("Corrupt cache object changed during repair")
                LOGGER.warning("Removed corrupt intermediate object before rebuilding: %s", object_name)
                existing = None
            if existing is None:
                self.archive.put(object_name, payload)
            written = self.archive.read_pointer(object_name)
            if written is None:
                raise InvalidStateView("State view readback object is missing", {})
            if digest(written[0]) != sha:
                raise InvalidStateView("State view readback verification failed", {object_name: written[1]})
            now = datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
            name = now.replace(":", "").replace(".", "") + "-" + uuid.uuid4().hex
            marker_name = f"console/views/complete/{name}.json"
            marker = encode_json({
                "schemaVersion": 1, "scope": self.scope, "identity": self.identity, "createdAt": now,
                "generation": after, "sha256": sha, "contentSha256": content_sha,
            })
            self.archive.put(marker_name, marker)
            written_marker = self.archive.read_pointer(marker_name)
            if written_marker is None:
                raise InvalidStateView("State view readback marker is missing", {})
            if digest(written_marker[0]) != digest(marker):
                raise InvalidStateView("State view marker readback verification failed", {marker_name: written_marker[1]})
            published = self.archive.replace_pointer(self.pointer, encode_json({
                "schemaVersion": 1, "scope": self.scope, "identity": self.identity,
                "marker": marker_name, "markerSha256": digest(marker),
            }), previous[1] if previous else None)
            if not published:
                return {**state, "materializedView": {"cached": False, "persisted": False,
                                                     "reason": "Another collector published a newer view"}}
            if previous is not None:
                self._prune_superseded_artifacts(previous[0], keep_marker=marker_name, keep_sha=sha)
        return {**state, "materializedView": {"cached": False, "persisted": True, "sha256": sha,
                                              "contentSha256": content_sha,
                                              "createdAt": now, "requiresLiveRefresh": False}}

    def _prune_superseded_artifacts(self, previous_head_raw: bytes, *, keep_marker: str, keep_sha: str) -> None:
        """Removes the superseded completion marker and state object once a new head is live."""
        try:
            prev_head = object_value(json.loads(previous_head_raw), "previous pointer")
        except (ValueError, UnicodeError, BackupError):
            return
        prev_marker_name = prev_head.get("marker")
        if not isinstance(prev_marker_name, str) or prev_marker_name == keep_marker:
            return
        if not re.fullmatch(r"console/views/complete/[A-Za-z0-9_-]+\.json", prev_marker_name):
            return
        try:
            prev_marker = self.archive.read_pointer(prev_marker_name)
            if prev_marker is None:
                return
            prev_marker_doc = object_value(json.loads(prev_marker[0]), "previous marker")
            if prev_marker_doc.get("scope") != self.scope or prev_marker_doc.get("identity") != self.identity:
                return
            self.archive.delete_view_artifact(prev_marker_name, prev_marker[1])
            prev_sha = prev_marker_doc.get("sha256")
            if (
                isinstance(prev_sha, str)
                and len(prev_sha) == 64
                and prev_sha != keep_sha
            ):
                prev_obj_name = f"console/views/objects/{prev_sha}.json"
                prev_obj = self.archive.read_pointer(prev_obj_name)
                if prev_obj is not None:
                    self.archive.delete_view_artifact(prev_obj_name, prev_obj[1])
        except (ValueError, UnicodeError, BackupError):
            LOGGER.debug("Deferred cleanup of superseded state view artifact")


class StateRefresher:
    def __init__(
        self,
        view: Callable[[], StateView],
        loader: Callable[[], JsonObject],
        *,
        bootstrap: Callable[[], object] | None = None,
        verify: Callable[[], None] | None = None,
        track_collection: Callable[[], bool] | None = None,
    ) -> None:
        self.view, self.loader = view, loader
        self.bootstrap, self.verify, self.track_collection = bootstrap, verify, track_collection
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="armbackup-state")
        self.lock = threading.Lock()
        self.future: Future[JsonObject] | None = None
        self.record: JsonObject = {}
        self.result: JsonObject | None = None
        self.revision = 0
        self.completed_revision = -1
        self.completed_at = 0.0
        self.failed_at = 0.0
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None

    def is_fresh(self, max_age: float = float(FRESH_SECONDS)) -> bool:
        with self.lock:
            return (
                self.result is not None
                and self.completed_revision == self.revision
                and (time.monotonic() - self.completed_at) < max_age
            )

    def cached_by_sha(self, sha: str) -> JsonObject | None:
        with self.lock:
            result = self.result
        if not isinstance(result, dict):
            return None
        mv = result.get("materializedView")
        if isinstance(mv, dict) and mv.get("sha256") == sha:
            return {key: value for key, value in result.items() if key not in {"materializedView", "collection"}}
        return None

    def request(self, *, force: bool = False) -> str:
        view = self.view()
        with self.lock:
            if self.stop.is_set():
                raise BackupError("State refresh service is closing")
            if self.future is not None and not self.future.done():
                if self.record["key"] != view.key:
                    raise BackupError("Configuration changed during state refresh; retry after it finishes")
                return str(self.record["id"])
            if (not force and self.record.get("status") == "Failed" and self.record.get("key") == view.key
                    and time.monotonic() - self.failed_at < 30):
                return str(self.record["id"])
            if (not force and self.result is not None and self.record.get("key") == view.key
                    and self.completed_revision == self.revision
                    and time.monotonic() - self.completed_at < FRESH_SECONDS):
                return str(self.record["id"])
            identifier = str(uuid.uuid4())
            self.record = {"id": identifier, "key": view.key, "status": "Running", "startedAt": utc_now()}
            self.result = None
            self.future = self.executor.submit(self._collect, view)
            return identifier

    def _collect(self, view: StateView) -> JsonObject:
        tracked = bool(self.track_collection and self.track_collection())
        col_record: JsonObject | None = None
        try:
            if tracked:
                if self.bootstrap is not None:
                    self.bootstrap()
                col_record = {
                    "id": str(self.record.get("id") or uuid.uuid4()),
                    "status": "Running",
                    "startedAt": utc_now(),
                }
                view.record_collection(col_record)
                if self.verify is not None:
                    self.verify()
            last_reason = "State inputs changed during collection"
            for _ in range(3):
                with self.lock:
                    revision = self.revision
                try:
                    state = view.build(self.loader)
                except InvalidStateView as exc:
                    last_reason = str(exc)
                    view.repair(exc)
                    continue
                if self.view().key != view.key:
                    raise BackupError("Configuration changed during state collection")
                with self.lock:
                    stale_attempt = revision != self.revision or not state["materializedView"]["persisted"]
                    if stale_attempt:
                        last_reason = state["materializedView"].get("reason", "State inputs changed during collection")
                        continue
                if tracked and col_record is not None:
                    finished_col: JsonObject = {
                        **col_record,
                        "status": "Succeeded",
                        "finishedAt": utc_now(),
                        "observedAt": state["observedAt"],
                        "sha256": state["materializedView"]["sha256"],
                    }
                    view.record_collection(finished_col)
                    state = {
                        **state,
                        "collection": {
                            **finished_col,
                            "schemaVersion": 1,
                            "scope": view.scope,
                            "identity": view.identity,
                        },
                        "materializedView": {
                            **state["materializedView"],
                            "expired": False,
                            "requiresLiveRefresh": False,
                            "maxAgeSeconds": SNAPSHOT_MAX_AGE_SECONDS,
                        },
                    }
                with self.lock:
                    if revision != self.revision:
                        last_reason = "State inputs changed during collection"
                        continue
                    self.result = state
                    self.completed_at = time.monotonic()
                    self.completed_revision = revision
                    self.record.update({"status": "Succeeded", "finishedAt": utc_now()})
                    return state
            raise BackupError(f"State view rebuild exhausted retries: {last_reason}")
        except Exception as exc:
            LOGGER.exception("State view background refresh failed")
            if isinstance(exc, BackupError):
                safe_msg = str(exc)
            elif isinstance(exc, (AzureError, OSError, ValueError)):
                safe_msg = type(exc).__name__
            else:
                safe_msg = "Unexpected collector error; inspect the App Service log"
            if tracked and col_record is not None:
                try:
                    view.record_collection({
                        **col_record,
                        "status": "Failed",
                        "finishedAt": utc_now(),
                        "error": safe_msg,
                        "errorCode": type(exc).__name__,
                        "diagnostics": safe_error_diagnostics(exc, operation="scheduled-collection"),
                    })
                except Exception:
                    LOGGER.exception("Could not record failed collection status")
            with self.lock:
                self.failed_at = time.monotonic()
                self.record.update({
                    "status": "Failed",
                    "finishedAt": utc_now(),
                    "error": safe_msg,
                    "errorCode": type(exc).__name__,
                    "diagnostics": safe_error_diagnostics(exc, operation="state-refresh"),
                })
            raise

    def status(self, identifier: str, *, include_state: bool = True) -> JsonObject:
        with self.lock:
            if identifier != self.record.get("id") or self.record.get("key") != self.view().key:
                raise BackupError("State refresh is no longer current; request it again")
            record = {key: value for key, value in self.record.items() if key != "key"}
            if include_state and record["status"] == "Succeeded":
                record["state"] = self.result
            return record

    def wait(self, identifier: str) -> JsonObject:
        with self.lock:
            if identifier != self.record.get("id") or self.future is None:
                raise BackupError("State refresh was not found")
            future = self.future
        return future.result()

    def mark_dirty(self) -> None:
        with self.lock:
            self.revision += 1

    def invalidate(self) -> None:
        with self.lock:
            self.revision += 1
            stopped = self.stop.is_set()
        if self.thread is not None and not stopped:
            self.request(force=True)

    def start(self) -> None:
        if self.thread is not None:
            return
        self.request()

        def periodically() -> None:
            while not self.stop.wait(FRESH_SECONDS):
                try:
                    self.request(force=True)
                except BackupError:
                    LOGGER.exception("Cannot schedule state view refresh")

        self.thread = threading.Thread(target=periodically, name="armbackup-state-scheduler", daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.stop.set()
        if self.thread is not None:
            self.thread.join()
        self.executor.shutdown(wait=True, cancel_futures=False)
