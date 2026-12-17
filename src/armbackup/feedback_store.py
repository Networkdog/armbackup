"""High-Resolution Restore/Clone Execution Feedback & ARM API Flight Recorder.

Persists detailed, secret-redacted job execution manifests, ARM API call traces, and
incident patch histories strictly in ``BrowseArchive`` under ``console/feedback/``
(zero database dependency) so both human operators and the AI Procedure Evolver can
inspect exact request/response telemetry and avoid repeating failed fix attempts.

Blob layout (all write-once immutable blobs compatible with ``LocalArchive`` & ``BlobArchive``):
- ``console/feedback/executions/YYYY/MM/<stamp>-<jobId>/manifest.json``
- ``console/feedback/executions/YYYY/MM/<stamp>-<jobId>/api-calls.jsonl``
- ``console/feedback/incidents/<incidentKey>/<stamp>-<uid8>.json``
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

from armbackup.contracts import (
    Arm,
    ArmHttpError,
    BrowseArchive,
    JsonObject,
    digest,
    encode_json,
    utc_now,
)
from armbackup.http import ACTIVE_ARM_WIRE_HOOK

FEEDBACK_PREFIX = "console/feedback"
FEEDBACK_EXECUTIONS_PREFIX = f"{FEEDBACK_PREFIX}/executions"
FEEDBACK_INCIDENTS_PREFIX = f"{FEEDBACK_PREFIX}/incidents"

_SENSITIVE_KEY_RE = re.compile(
    r"(?:password|secret|token|privatekey|pfx|connectionstring|sas|apikey|clientsecret|customdata|userdata|protectedsettings)",
    re.IGNORECASE,
)


def summarize_arm_body(body: JsonObject | None) -> JsonObject | None:
    """Create a compact, secret-redacted structural summary of an ARM request/response payload."""
    if not isinstance(body, dict):
        return None
    summary: JsonObject = {}
    if isinstance(body.get("location"), str):
        summary["location"] = body["location"]
    if isinstance(body.get("kind"), str):
        summary["kind"] = body["kind"]
    if isinstance(body.get("sku"), dict):
        summary["sku"] = {
            k: v for k, v in body["sku"].items()
            if isinstance(k, str) and isinstance(v, str | int | bool)
        }
    props = body.get("properties")
    if isinstance(props, dict):
        prop_keys: list[str] = []
        sub_counts: dict[str, int] = {}
        scalar_preview: dict[str, Any] = {}
        for pk, pv in list(props.items())[:40]:
            prop_keys.append(pk)
            if _SENSITIVE_KEY_RE.search(pk):
                scalar_preview[pk] = "[REDACTED]"
            elif isinstance(pv, list):
                sub_counts[pk] = len(pv)
            elif isinstance(pv, str | int | float | bool):
                val_s = str(pv)
                scalar_preview[pk] = val_s[:80] if isinstance(pv, str) else pv
        summary["propertyKeys"] = prop_keys
        if sub_counts:
            summary["collectionCounts"] = sub_counts
        if scalar_preview:
            summary["scalarPreview"] = scalar_preview
    summary["bodySha256Prefix"] = digest(encode_json(body))[:16]
    return summary


def compute_incident_key(
    *,
    resource_type: str,
    mode: str,
    error_code: str,
    error_target: str = "",
) -> str:
    seed = json.dumps(
        {
            "resourceType": resource_type.strip().lower(),
            "mode": mode.strip().lower(),
            "errorCode": error_code.strip().lower(),
            "errorTarget": re.sub(r"\[[^\]]+\]", "[*]", error_target.strip().lower()),
        },
        sort_keys=True,
    )
    short_type = re.sub(r"[^a-z0-9._-]+", "-", resource_type.strip().lower().split("/")[-1])[:24] or "res"
    short_code = re.sub(r"[^a-z0-9._-]+", "-", error_code.strip().lower())[:28] or "err"
    digest_hex = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    return f"{short_type}__{short_code}__{digest_hex}"


class ArmFlightRecorder:
    """Thread-safe recorder for every ARM API request/response within one restore/clone job."""

    def __init__(self, *, job_id: str, plan_id: str = "", mode: str = "") -> None:
        self.job_id = job_id
        self.plan_id = plan_id
        self.mode = mode
        self._lock = threading.Lock()
        self._phase = "init"
        self._step = 0
        self._seq = 0
        self._calls: list[JsonObject] = []
        self._step_events: list[JsonObject] = []
        self._last_wire_meta: JsonObject | None = None

    def set_context(self, *, phase: str | None = None, step: int | None = None) -> None:
        with self._lock:
            if phase is not None:
                self._phase = phase
            if step is not None:
                self._step = step

    def on_wire_event(self, meta: JsonObject) -> None:
        with self._lock:
            self._last_wire_meta = dict(meta)

    def record_arm_call(
        self,
        *,
        method: str,
        path: str,
        api_version: str | None,
        request_body: JsonObject | None,
        response_body: JsonObject | None,
        duration_ms: int,
        exc: BaseException | None = None,
    ) -> None:
        now = utc_now()
        with self._lock:
            wire = self._last_wire_meta
            self._last_wire_meta = None
            phase = self._phase
            step = self._step

            prov_state = ""
            if isinstance(response_body, dict) and isinstance(response_body.get("properties"), dict):
                prov_state = str(response_body["properties"].get("provisioningState") or "")

            http_status = int(wire.get("httpStatus", 200)) if isinstance(wire, dict) else 200
            if isinstance(exc, ArmHttpError):
                http_status = exc.status
            elif exc is not None and http_status == 200:
                http_status = 0

            # Coalesce consecutive identical intermediate LRO polling GETs so 100 polls don't bloat logs
            if (
                method == "GET"
                and phase == "lro-poll"
                and exc is None
                and prov_state not in {"", "Succeeded", "Failed", "Canceled"}
                and self._calls
            ):
                prev = self._calls[-1]
                if (
                    prev.get("phase") == "lro-poll"
                    and prev.get("method") == "GET"
                    and prev.get("path") == path
                    and prev.get("provisioningState") == prov_state
                ):
                    prev["pollCount"] = int(prev.get("pollCount") or 1) + 1
                    prev["lastPolledAt"] = now
                    prev["durationMs"] = int(prev.get("durationMs") or 0) + duration_ms
                    return

            self._seq += 1
            entry: JsonObject = {
                "seq": self._seq,
                "at": now,
                "phase": phase,
                "step": step,
                "method": method,
                "path": path[:400],
                "apiVersion": str(api_version or ""),
                "httpStatus": http_status,
                "durationMs": int(wire.get("durationMs", duration_ms)) if isinstance(wire, dict) else duration_ms,
                "retries": int(wire.get("retries", 0)) if isinstance(wire, dict) else 0,
            }
            if isinstance(wire, dict) and wire.get("correlationId"):
                entry["correlationId"] = str(wire["correlationId"])
            if prov_state:
                entry["provisioningState"] = prov_state
            if method in {"PUT", "POST"} and request_body is not None:
                entry["requestSummary"] = summarize_arm_body(request_body)
            if exc is not None:
                if isinstance(exc, ArmHttpError):
                    entry["armError"] = {
                        "code": exc.code,
                        "target": exc.target,
                        "message": exc.error_message or str(exc),
                        "subCodes": list(exc.sub_codes),
                        "details": list(exc.details),
                        "supportedApiVersions": list(exc.supported_api_versions),
                    }
                else:
                    entry["error"] = {"type": type(exc).__name__, "message": str(exc)[:300]}

            self._calls.append(entry)
            if len(self._calls) > 400:
                self._calls = self._calls[:50] + self._calls[-350:]

    def record_step_event(self, event_kind: str, **fields: Any) -> None:
        with self._lock:
            self._step_events.append({
                "at": utc_now(),
                "phase": self._phase,
                "step": self._step,
                "event": event_kind,
                **fields,
            })

    def recent_calls_for_step(self, step: int | None = None, *, limit: int = 12) -> list[JsonObject]:
        with self._lock:
            filtered = [
                deepcopy(c)
                for c in self._calls
                if step is None or c.get("step") in {0, step}
            ]
        return filtered[-limit:]

    def snapshot_calls(self) -> list[JsonObject]:
        with self._lock:
            return deepcopy(self._calls)

    def snapshot_step_events(self) -> list[JsonObject]:
        with self._lock:
            return deepcopy(self._step_events)


class RecordingArmProxy:
    """Transparent ``Arm`` proxy that records every ``request`` / ``pages`` call into ``ArmFlightRecorder``."""

    def __init__(self, inner: Arm, recorder: ArmFlightRecorder) -> None:
        self._inner = inner
        self._recorder = recorder

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def request(
        self,
        method: str,
        path: str,
        api_version: str | None = None,
        body: JsonObject | None = None,
    ) -> JsonObject:
        started = time.monotonic()
        tok = ACTIVE_ARM_WIRE_HOOK.set(self._recorder.on_wire_event)
        try:
            resp = self._inner.request(method, path, api_version, body)
        except BaseException as exc:
            dur = int((time.monotonic() - started) * 1000)
            self._recorder.record_arm_call(
                method=method,
                path=path,
                api_version=api_version,
                request_body=body,
                response_body=None,
                duration_ms=dur,
                exc=exc,
            )
            raise
        else:
            dur = int((time.monotonic() - started) * 1000)
            self._recorder.record_arm_call(
                method=method,
                path=path,
                api_version=api_version,
                request_body=body,
                response_body=resp if isinstance(resp, dict) else None,
                duration_ms=dur,
            )
            return resp
        finally:
            ACTIVE_ARM_WIRE_HOOK.reset(tok)

    def pages(self, path: str, api_version: str) -> Iterator[JsonObject]:
        return self._inner.pages(path, api_version)


@contextmanager
def instrument_console_arm(console: Any, recorder: ArmFlightRecorder) -> Iterator[None]:
    """Temporarily wrap ``console.arm`` with ``RecordingArmProxy`` during a restore/clone job."""
    orig_arm = console.arm
    console.arm = RecordingArmProxy(orig_arm, recorder)
    try:
        yield
    finally:
        console.arm = orig_arm


class FeedbackStore:
    """Stores and retrieves execution manifests, ARM API traces, and incident patch histories."""

    def __init__(self, archive: BrowseArchive) -> None:
        self.archive = archive

    def persist_execution(
        self,
        *,
        recorder: ArmFlightRecorder,
        status: str,
        started_at: str,
        safety_run_id: str,
        procedures_used: list[JsonObject],
        steps_summary: list[JsonObject],
        llm_invoked: bool,
        llm_trigger_reasons: list[str],
        promoted_procedures: list[JsonObject],
        final_error: str = "",
    ) -> JsonObject:
        now_dt = datetime.now(UTC)
        ym = f"{now_dt.year:04d}/{now_dt.month:02d}"
        stamp = now_dt.strftime("%Y%m%dT%H%M%S%f")[:-3] + "Z"
        safe_job = re.sub(r"[^a-zA-Z0-9_-]+", "", recorder.job_id)[:40] or uuid.uuid4().hex[:12]
        folder = f"{FEEDBACK_EXECUTIONS_PREFIX}/{ym}/{stamp}-{safe_job}"

        calls = recorder.snapshot_calls()
        manifest_blob = f"{folder}/manifest.json"
        calls_blob = f"{folder}/api-calls.jsonl"

        error_calls = [c for c in calls if "armError" in c or "error" in c]
        manifest: JsonObject = {
            "schemaVersion": "1.0",
            "jobId": recorder.job_id,
            "planId": recorder.plan_id,
            "mode": recorder.mode,
            "status": status,
            "startedAt": started_at,
            "finishedAt": utc_now(),
            "safetyRunId": safety_run_id,
            "apiCallCount": len(calls),
            "putCallCount": sum(1 for c in calls if c.get("method") == "PUT"),
            "errorCallCount": len(error_calls),
            "llmInvoked": llm_invoked,
            "llmTriggerReasons": list(dict.fromkeys(llm_trigger_reasons)),
            "proceduresUsed": procedures_used,
            "promotedProcedures": promoted_procedures,
            "steps": steps_summary,
            "stepEvents": recorder.snapshot_step_events(),
            "apiCallsBlob": calls_blob,
            **({"finalError": final_error[:400]} if final_error else {}),
        }

        jsonl_lines = "\n".join(json.dumps(c, ensure_ascii=False) for c in calls) + ("\n" if calls else "")
        self.archive.put(manifest_blob, encode_json(manifest))
        self.archive.put(calls_blob, jsonl_lines.encode("utf-8"))
        return {
            "manifestBlob": manifest_blob,
            "apiCallsBlob": calls_blob,
            "apiCallCount": len(calls),
            "errorCallCount": len(error_calls),
        }

    def record_incident_event(
        self,
        *,
        resource_type: str,
        mode: str,
        api_version: str,
        error_code: str,
        error_target: str = "",
        error_message: str = "",
        job_id: str = "",
        patch_attempted: JsonObject | None = None,
        patch_source: str = "",
        outcome: str = "observed",
        recent_api_calls: list[JsonObject] | None = None,
        promoted_revision: int | None = None,
    ) -> str:
        inc_key = compute_incident_key(
            resource_type=resource_type,
            mode=mode,
            error_code=error_code,
            error_target=error_target,
        )
        stamp = utc_now().replace("-", "").replace(":", "").replace(".", "")
        uid = uuid.uuid4().hex[:8]
        blob_name = f"{FEEDBACK_INCIDENTS_PREFIX}/{inc_key}/{stamp}-{uid}.json"
        record: JsonObject = {
            "incidentKey": inc_key,
            "recordedAt": utc_now(),
            "jobId": job_id,
            "resourceType": resource_type.lower(),
            "mode": mode,
            "apiVersion": api_version,
            "errorCode": error_code,
            "errorTarget": error_target,
            "errorMessage": error_message[:400],
            "outcome": outcome,
            "patchSource": patch_source,
            **({"patchAttempted": deepcopy(patch_attempted)} if patch_attempted else {}),
            **({"promotedRevision": promoted_revision} if promoted_revision is not None else {}),
            **({"sampleApiCalls": recent_api_calls[-4:]} if recent_api_calls else {}),
        }
        try:
            self.archive.put(blob_name, encode_json(record))
        except Exception:
            pass
        return inc_key

    def recall_incident_history(
        self,
        *,
        resource_type: str,
        mode: str,
        error_code: str,
        error_target: str = "",
        limit: int = 10,
    ) -> JsonObject:
        inc_key = compute_incident_key(
            resource_type=resource_type,
            mode=mode,
            error_code=error_code,
            error_target=error_target,
        )
        prefix = f"{FEEDBACK_INCIDENTS_PREFIX}/{inc_key}"
        events: list[JsonObject] = []
        try:
            names = sorted(self.archive.names(prefix, limit=50))
            for bname in names[-limit:]:
                if not bname.endswith(".json"):
                    continue
                doc = json.loads(self.archive.get(bname).decode("utf-8"))
                if isinstance(doc, dict):
                    events.append(doc)
        except Exception:
            pass

        failed_patches = [
            {
                "patch": ev.get("patchAttempted"),
                "apiVersion": ev.get("apiVersion"),
                "errorMessage": ev.get("errorMessage"),
            }
            for ev in events
            if ev.get("outcome") == "failed-retry" and ev.get("patchAttempted")
        ]
        verified_patches = [
            {
                "patch": ev.get("patchAttempted"),
                "promotedRevision": ev.get("promotedRevision"),
            }
            for ev in events
            if ev.get("outcome") == "verified-promoted" and ev.get("patchAttempted")
        ]
        return {
            "incidentKey": inc_key,
            "occurrenceCount": len(events),
            "failedPatchesDoNotRepeat": failed_patches[-5:],
            "verifiedPatches": verified_patches[-3:],
            "recentEvents": events[-5:],
        }

    def build_agent_feedback_context(
        self,
        *,
        resource_type: str,
        mode: str,
        error_code: str,
        error_target: str = "",
        recorder: ArmFlightRecorder | None = None,
        step_index: int | None = None,
    ) -> JsonObject:
        """Assemble detailed API flight-recorder telemetry & historical incident context for the AI Evolver."""
        incident_hist = self.recall_incident_history(
            resource_type=resource_type,
            mode=mode,
            error_code=error_code,
            error_target=error_target,
        )
        recent_calls = recorder.recent_calls_for_step(step_index, limit=10) if recorder is not None else []
        return {
            "currentJobRecentArmApiCalls": recent_calls,
            "historicalIncident": incident_hist,
        }

    def list_recent_executions(self, *, limit: int = 20) -> list[JsonObject]:
        try:
            all_names = sorted(self.archive.names(FEEDBACK_EXECUTIONS_PREFIX, limit=400), reverse=True)
        except Exception:
            return []
        manifest_names = [n for n in all_names if n.endswith("/manifest.json")][:limit]
        results: list[JsonObject] = []
        for m_name in manifest_names:
            try:
                doc = json.loads(self.archive.get(m_name).decode("utf-8"))
            except Exception:
                continue
            if not isinstance(doc, dict):
                continue
            results.append({
                "manifestBlob": m_name,
                "jobId": doc.get("jobId", ""),
                "planId": doc.get("planId", ""),
                "mode": doc.get("mode", ""),
                "status": doc.get("status", ""),
                "startedAt": doc.get("startedAt", ""),
                "finishedAt": doc.get("finishedAt", ""),
                "apiCallCount": doc.get("apiCallCount", 0),
                "putCallCount": doc.get("putCallCount", 0),
                "errorCallCount": doc.get("errorCallCount", 0),
                "llmInvoked": bool(doc.get("llmInvoked", False)),
                "llmTriggerReasons": doc.get("llmTriggerReasons", []),
                "proceduresUsed": doc.get("proceduresUsed", []),
                "promotedProcedures": doc.get("promotedProcedures", []),
                "finalError": doc.get("finalError", ""),
            })
        return results

    def get_execution_detail(self, job_id_or_blob: str) -> JsonObject:
        target = job_id_or_blob.strip()
        manifest_blob = ""
        if target.startswith(FEEDBACK_EXECUTIONS_PREFIX + "/") and target.endswith("/manifest.json"):
            manifest_blob = target
        else:
            try:
                all_names = sorted(self.archive.names(FEEDBACK_EXECUTIONS_PREFIX, limit=500), reverse=True)
                for n in all_names:
                    if n.endswith("/manifest.json") and target in n:
                        manifest_blob = n
                        break
            except Exception:
                manifest_blob = ""
        if not manifest_blob:
            raise ValueError(f"실행 피드백 로그를 찾을 수 없습니다: {target}")
        manifest = json.loads(self.archive.get(manifest_blob).decode("utf-8"))
        calls_blob = str(manifest.get("apiCallsBlob") or manifest_blob.replace("/manifest.json", "/api-calls.jsonl"))
        calls: list[JsonObject] = []
        try:
            raw_lines = self.archive.get(calls_blob).decode("utf-8").splitlines()
            for line in raw_lines[:250]:
                if line.strip():
                    calls.append(json.loads(line))
        except Exception:
            calls = []
        return {
            "manifestBlob": manifest_blob,
            "manifest": manifest,
            "apiCalls": calls,
        }
