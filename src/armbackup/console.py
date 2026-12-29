from __future__ import annotations

import json
import os
import re
import threading
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from azure.core.credentials import TokenCredential
from azure.core.exceptions import AzureError

from armbackup.archive import BlobArchive
from armbackup.backup import Backup, new_run_id
from armbackup.catalog import CatalogManager, summarize_envelope_for_catalog
from armbackup.change_history import captured_time, history_detail
from armbackup.comparison import NETWORK_TYPES, TYPE_LABELS, compare, configuration
from armbackup.config import (
    LOG_ENV_KEYS,
    TABLES,
    UUID,
    Config,
    _clean_env,
    _parse_logging,
    _parse_managed_identity,
    keys,
)
from armbackup.contracts import (
    PURGE_PREFIXES,
    Arm,
    ArmHttpError,
    BackupError,
    BrowseArchive,
    Events,
    JsonObject,
    credential,
    digest,
    encode_json,
    is_in_progress_provisioning,
    object_value,
    safe_error_diagnostics,
    utc_now,
)
from armbackup.discovery import Resource, discover, management_groups
from armbackup.events import make_events, verify_log_destination
from armbackup.feedback_store import FeedbackStore
from armbackup.foundry_agent import (
    AgentMemoryStore,
    AgentReasoner,
    FoundryAgentConfig,
    FoundryProjectClient,
    ProviderApiResolver,
    RestoreAgentOrchestrator,
)
from armbackup.http import ArmClient
from armbackup.learn_mcp import MicrosoftLearnMcpClient
from armbackup.local_archive import LocalArchive
from armbackup.monitoring import LogsReader, activity_changes, resource_actor
from armbackup.pack_format import (
    build_pack,
    pack_blob_name,
    read_pack_chunk,
    read_pack_full,
    read_pack_header,
)
from armbackup.procedure_store import ProcedureStore
from armbackup.recovery import DECISION, RecoveryDesk, undecided
from armbackup.resource_profiles import (
    AFD,
    AFD_ENDPOINT,
    AFD_ORIGIN_GROUP,
    AFD_RULESET,
    AGW,
    CONTAINED_PARENT_PREFIXES,
    FW_POLICY,
    LB,
    PRIVATE_DNS,
    PROFILE_APIS,
    STORAGE_ACCOUNT,
    STORAGE_BLOB_SERVICE,
    STORAGE_FILE_SERVICE,
    STORAGE_MANAGEMENT_POLICY,
    STORAGE_QUEUE_SERVICE,
    STORAGE_TABLE_SERVICE,
    SUPPORTED_TYPES,
    VM,
    VMSS,
    WEB_SITE,
    WEB_SITE_CONFIG,
    active_learned_api_versions,
    arm_identity,
    learned_evolution_scope,
    ownership_parent,
    references,
    restore_body,
    snapshot_tags,
)
from armbackup.restore import apply_plan, build_plan, load_snapshot, target_type
from armbackup.schedule import schedule_status, validate_schedule, write_schedule
from armbackup.state_view import (
    FRESH_SECONDS,
    SNAPSHOT_MAX_AGE_SECONDS,
    InvalidStateView,
    StateRefresher,
    StateView,
)
from armbackup.storage_manager import StorageManager, validate_retention_policy
from armbackup.support import (
    CATALOG,
    OFFICIAL_TYPES,
    related_kind,
    restore_omissions,
    restore_profile_reason,
    verify_backup_source,
    verify_official_capture,
)

RUN_ID = re.compile(r"\d{8}T\d{6}Z-[a-f0-9]{12}")
IDENTIFIER = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
PURGE_PHRASE = "모든 백업 삭제"


def json_document(raw: bytes, label: str) -> JsonObject:
    try:
        return object_value(json.loads(raw), label)
    except (ValueError, UnicodeError) as exc:
        raise BackupError(f"{label}: invalid JSON") from exc


@dataclass(frozen=True)
class ConsoleConfig:
    capture: Config
    workspace_name: str
    subscription_name: str
    lab_id: str
    workspace_guid: str
    restore_enabled: bool
    activity_days: int
    archive_mode: Literal["blob", "local"] = "blob"
    local_archive: Path | None = None
    inventory_scope: Literal["lab", "subscription"] = "subscription"
    logging_warning: str = ""
    storage_subscription: str = ""
    foundry: FoundryAgentConfig = FoundryAgentConfig()

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> ConsoleConfig:
        env = os.environ if environ is None else environ
        sub_id = _clean_env(env.get("ARMBACKUP_SUBSCRIPTION_ID", ""))
        if not UUID.fullmatch(sub_id):
            raise BackupError("ARMBACKUP_SUBSCRIPTION_ID must be a subscription UUID")
        storage_sub = _clean_env(env.get("ARMBACKUP_STORAGE_SUBSCRIPTION_ID", "")) or sub_id
        if not UUID.fullmatch(storage_sub):
            raise BackupError("ARMBACKUP_STORAGE_SUBSCRIPTION_ID must be a subscription UUID")
        storage_rg = (
            _clean_env(env.get("ARMBACKUP_STORAGE_RESOURCE_GROUP", ""))
            or _clean_env(env.get("ARMBACKUP_RESOURCE_GROUP", ""))
        )
        if not storage_rg or any(ch in storage_rg for ch in "/?#\\"):
            raise BackupError("ARMBACKUP_STORAGE_RESOURCE_GROUP is required")
        storage_url = _clean_env(env.get("ARMBACKUP_STORAGE_URL", "")).rstrip("/")
        if not storage_url:
            account_name = _clean_env(env.get("ARMBACKUP_STORAGE_ACCOUNT", "")).lower()
            if not re.fullmatch(r"[a-z0-9]{3,24}", account_name):
                raise BackupError("ARMBACKUP_STORAGE_ACCOUNT must be a valid Storage Account name (3-24 lowercase alphanumeric)")
            storage_url = f"https://{account_name}.blob.core.windows.net"
        elif not re.fullmatch(r"https://[a-z0-9]{3,24}\.blob\.core\.windows\.net", storage_url):
            raise BackupError("ARMBACKUP_STORAGE_URL must be a public-Azure Blob service URL without slash")
        container = _clean_env(env.get("ARMBACKUP_STORAGE_CONTAINER", "")).lower() or "armbackup"
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])", container) or "--" in container:
            raise BackupError("Invalid ARMBACKUP_STORAGE_CONTAINER name")
        prefix = _clean_env(env.get("ARMBACKUP_STORAGE_PREFIX", "")) or "armbackup"
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", prefix):
            raise BackupError("ARMBACKUP_STORAGE_PREFIX must be a single safe path segment")
        priv_raw = _clean_env(env.get("ARMBACKUP_REQUIRE_PRIVATE_STORAGE", "true")).lower()
        if priv_raw not in {"true", "false"}:
            raise BackupError("ARMBACKUP_REQUIRE_PRIVATE_STORAGE must be true or false")
        require_private = priv_raw == "true"
        cred_mode = _clean_env(env.get("ARMBACKUP_CREDENTIAL_MODE", "managed_identity")).lower() or "managed_identity"
        if env.get("WEBSITE_SITE_NAME") and cred_mode != "managed_identity":
            raise BackupError("App Service execution must use managed_identity")
        if cred_mode not in {"managed_identity", "cli"}:
            raise BackupError("ARMBACKUP_CREDENTIAL_MODE must be managed_identity or cli")
        client_id, identity_res_id, identity_obj_id, require_uami = _parse_managed_identity(env)
        tables_raw = [t.strip() for t in _clean_env(env.get("ARMBACKUP_DISCOVERY_TABLES", "Resources")).split(",") if t.strip()]
        if not tables_raw or any(t not in TABLES for t in tables_raw):
            raise BackupError("Unsupported or empty ARMBACKUP_DISCOVERY_TABLES")
        workspace_name = (
            _clean_env(env.get("ARMBACKUP_WORKSPACE_NAME", ""))
            or _clean_env(env.get("WEBSITE_SITE_NAME", ""))
            or "Configuration Vault"
        )
        subscription_name = _clean_env(env.get("ARMBACKUP_SUBSCRIPTION_NAME", "")) or sub_id
        for label_name, label_val in (("ARMBACKUP_WORKSPACE_NAME", workspace_name), ("ARMBACKUP_SUBSCRIPTION_NAME", subscription_name)):
            if not 1 <= len(label_val) <= 100 or any(ord(ch) < 32 or ord(ch) == 127 for ch in label_val):
                raise BackupError(f"{label_name} must be 1..100 printable characters")
        inv_raw = _clean_env(env.get("ARMBACKUP_INVENTORY_SCOPE", "subscription")).lower() or "subscription"
        if inv_raw not in {"lab", "subscription"}:
            raise BackupError("ARMBACKUP_INVENTORY_SCOPE must be lab or subscription")
        inventory_scope: Literal["lab", "subscription"] = "lab" if inv_raw == "lab" else "subscription"
        lab_id = _clean_env(env.get("ARMBACKUP_LAB_ID", "")) or ("subscription" if inventory_scope == "subscription" else "")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", lab_id):
            raise BackupError("ARMBACKUP_LAB_ID must be a safe ownership tag identifier")
        restore_raw = _clean_env(env.get("ARMBACKUP_RESTORE_ENABLED", "false")).lower()
        if restore_raw not in {"true", "false"}:
            raise BackupError("ARMBACKUP_RESTORE_ENABLED must be true or false")
        days_raw = _clean_env(env.get("ARMBACKUP_ACTIVITY_DAYS", "2"))
        if not days_raw.isdecimal() or not 1 <= int(days_raw) <= 7:
            raise BackupError("ARMBACKUP_ACTIVITY_DAYS must be an integer in 1..7")
        workers_raw = _clean_env(env.get("ARMBACKUP_WORKERS", "8")) or "8"
        if not workers_raw.isdecimal() or not 1 <= int(workers_raw) <= 32:
            raise BackupError("ARMBACKUP_WORKERS must be an integer in 1..32")
        env_log = {name: _clean_env(env.get(name, "")) for name in LOG_ENV_KEYS}
        raw_log: object = None
        if any(env_log.values()):
            raw_log = {
                "workspace_resource_id": env_log["ARMBACKUP_LOG_WORKSPACE_ID"],
                "dcr_resource_id": env_log["ARMBACKUP_LOG_DCR_ID"],
                "endpoint": env_log["ARMBACKUP_LOG_ENDPOINT"],
                "rule_id": env_log["ARMBACKUP_LOG_RULE_ID"],
                "stream": env_log["ARMBACKUP_LOG_STREAM"] or "Custom-ArmBackup",
            }
        log_warning = ""
        try:
            endpoint, rule, stream, workspace_id, dcr_id = _parse_logging(raw_log)
        except BackupError as exc:
            endpoint, rule, stream, workspace_id, dcr_id = "", "", "", "", ""
            log_warning = str(exc)
        capture = Config(
            subscriptions=(sub_id,),
            tables=tuple(tables_raw),
            resource_groups=(storage_rg.lower(),),
            exclude_types=(),
            api_versions={
                "microsoft.network/networksecuritygroups": "2024-05-01",
                "microsoft.network/routetables": "2024-05-01",
                "microsoft.network/virtualnetworks": "2024-05-01",
            },
            collections={},
            workers=int(workers_raw),
            retries=4,
            timeout=60,
            allow_preview=False,
            credential=cred_mode,
            client_id=client_id,
            storage_url=storage_url,
            container=container,
            prefix=prefix,
            require_private_storage=require_private,
            logs_endpoint=endpoint,
            logs_rule_id=rule,
            logs_stream=stream,
            workspace_id=workspace_id,
            dcr_id=dcr_id,
            logging_warning=log_warning,
            identity_resource_id=identity_res_id,
            identity_object_id=identity_obj_id,
            require_user_assigned_identity=require_uami,
        )
        env_guid = _clean_env(env.get("ARMBACKUP_LOG_WORKSPACE_GUID", ""))
        guid = ""
        if capture.logging_enabled:
            if UUID.fullmatch(env_guid):
                guid = env_guid
            else:
                log_warning = "console workspace_guid must be the Log Analytics workspace GUID"
                capture = replace(
                    capture, logs_endpoint="", logs_rule_id="", logs_stream="",
                    workspace_id="", dcr_id="", logging_warning=log_warning,
                )
        elif env_guid and not log_warning:
            log_warning = "ARMBACKUP_LOG_WORKSPACE_GUID requires ARMBACKUP_LOG_* DCR settings"
        result = cls(
            capture, workspace_name, subscription_name, lab_id, guid,
            restore_raw == "true", int(days_raw), "blob", None,
            inventory_scope, log_warning, storage_sub,
            FoundryAgentConfig.from_environment(env),
        )
        if result.logging_warning:
            print(json.dumps({"Event": "logging_config_degraded", "Message": result.logging_warning},
                             ensure_ascii=False), flush=True)
        return result

    @classmethod
    def load(cls, path: Path) -> ConsoleConfig:
        data = json_document(path.read_bytes(), "console config")
        keys(data, {"capture_config", "workspace_name", "subscription_name", "lab_id",
                    "workspace_guid", "restore_enabled", "activity_days", "archive_mode",
                    "local_archive", "inventory_scope"}, "console config")
        capture_path = data.get("capture_config")
        if not isinstance(capture_path, str) or not capture_path:
            raise BackupError("console capture_config path is required")
        capture = Config.load(path.parent / capture_path, allow_degraded_logging=True)
        if len(capture.subscriptions) != 1 or len(capture.resource_groups) != 1:
            raise BackupError("Console requires one subscription and one storage/logging resource group")
        if not NETWORK_TYPES <= capture.api_versions.keys():
            raise BackupError("LAB console requires explicit API versions for NSG, route table and VNet")
        for label in ("workspace_name", "subscription_name"):
            value = data.get(label)
            if (not isinstance(value, str) or not 1 <= len(value.strip()) <= 100
                    or any(ord(char) < 32 or ord(char) == 127 for char in value)):
                raise BackupError(f"console {label} must be a non-empty label without control characters")
        lab_id = data.get("lab_id", "")
        inventory_scope = data.get("inventory_scope", "subscription")
        if inventory_scope not in {"lab", "subscription"}:
            raise BackupError("console inventory_scope must be lab or subscription")
        if not lab_id and inventory_scope == "subscription":
            lab_id = "subscription"
        if not isinstance(lab_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", lab_id):
            raise BackupError("console lab_id must be a safe ownership tag identifier")
        log_warning = capture.logging_warning
        env_guid = _clean_env(os.environ.get("ARMBACKUP_LOG_WORKSPACE_GUID", ""))
        raw_guid = env_guid if env_guid else data.get("workspace_guid")
        guid = ""
        if capture.logging_enabled:
            if isinstance(raw_guid, str) and UUID.fullmatch(raw_guid):
                guid = raw_guid
            else:
                log_warning = "console workspace_guid must be the Log Analytics workspace GUID"
                capture = replace(
                    capture, logs_endpoint="", logs_rule_id="", logs_stream="",
                    workspace_id="", dcr_id="", logging_warning=log_warning,
                )
        else:
            if env_guid and not log_warning:
                log_warning = "ARMBACKUP_LOG_WORKSPACE_GUID requires ARMBACKUP_LOG_* DCR settings"
            elif (
                raw_guid not in (None, "")
                and (not isinstance(raw_guid, str) or not UUID.fullmatch(raw_guid))
                and not log_warning
            ):
                log_warning = "console workspace_guid must be the Log Analytics workspace GUID"
        enabled, days = data.get("restore_enabled", False), data.get("activity_days", 2)
        if not isinstance(enabled, bool) or type(days) is not int or not 1 <= days <= 7:
            raise BackupError("Invalid console restore_enabled or activity_days")
        archive_mode = data.get("archive_mode", "blob")
        if archive_mode not in {"blob", "local"}:
            raise BackupError("console archive_mode must explicitly be blob or local")
        local_path = data.get("local_archive")
        if archive_mode == "local" and (not isinstance(local_path, str) or not local_path):
            raise BackupError("Explicit local archive mode requires local_archive path")
        result = cls(capture, data["workspace_name"], data["subscription_name"],
                     lab_id, guid, enabled, days, archive_mode,
                     (path.parent / local_path).resolve() if isinstance(local_path, str) else None,
                     inventory_scope, log_warning, "", FoundryAgentConfig.from_environment())
        if capture.logging_enabled:
            allowed_log_prefix = (
                f"/subscriptions/{result.subscription.lower()}/resourcegroups/"
                if inventory_scope == "subscription"
                else result.storage_scope.lower() + "/providers/"
            )
            if any(not rid.lower().startswith(allowed_log_prefix) for rid in
                   (capture.workspace_id, capture.dcr_id)):
                reason = "Logging resources must be inside the configured storage/logging group"
                degraded_capture = replace(
                    capture, logs_endpoint="", logs_rule_id="", logs_stream="",
                    workspace_id="", dcr_id="", logging_warning=reason,
                )
                result = replace(result, capture=degraded_capture, workspace_guid="", logging_warning=reason)
        if result.logging_warning:
            print(json.dumps({"Event": "logging_config_degraded", "Message": result.logging_warning},
                             ensure_ascii=False), flush=True)
        return result

    @property
    def subscription(self) -> str:
        return self.capture.subscriptions[0]

    @property
    def group(self) -> str:
        return self.capture.resource_groups[0]

    @property
    def scope(self) -> str:
        return (f"/subscriptions/{self.subscription}" if self.inventory_scope == "subscription"
                else self.storage_scope)

    @property
    def storage_scope(self) -> str:
        storage_sub = self.storage_subscription or self.subscription
        return f"/subscriptions/{storage_sub}/resourceGroups/{self.group}"

    @property
    def confirmation(self) -> str:
        return self.subscription if self.inventory_scope == "subscription" else self.group

    @property
    def read_scope(self) -> str:
        return self.scope

    def read_resource(self, resource_id: str) -> Resource:
        return self.resource(resource_id)

    def resource(self, resource_id: str, target_scope: str | None = None) -> Resource:
        if not isinstance(resource_id, str):
            raise BackupError("A full resource ID is required")
        kind, _, _ = arm_identity(resource_id)
        prefix = self.scope + ("/resourceGroups/" if self.inventory_scope == "subscription" else "/providers/")
        if not resource_id.lower().startswith(prefix.lower()):
            if (target_scope is None or self.inventory_scope != "subscription"
                    or not resource_id.lower().startswith(target_scope.lower() + "/providers/")):
                raise BackupError("Resource is outside the configured subscription or allowed resource group")
        if kind not in SUPPORTED_TYPES:
            raise BackupError("Resource is outside the reviewed resource profiles")
        parts = resource_id.split("/")
        return Resource(resource_id, kind, parts[2] if target_scope else self.subscription, parts[4].lower())

    def api_version(self, resource_type: str) -> str:
        kind = resource_type.lower()
        learned = active_learned_api_versions()
        if kind in learned:
            return learned[kind]
        if kind not in PROFILE_APIS:
            raise BackupError("No reviewed API version for this resource profile")
        return self.capture.api_versions.get(kind, PROFILE_APIS[kind])


class ScopedEvents:
    def __init__(self, events: Events, scope: str, correlation_id: str, ticket: str = "") -> None:
        self.events, self.scope = events, scope
        self.correlation_id, self.ticket = correlation_id, ticket

    def emit(
        self, event: str, *, level: str = "Information", resource_id: str = "",
        status: str = "", code: str = "", **metrics: int | float | str,
    ) -> None:
        self.events.emit(event, level=level, resource_id=resource_id, status=status, code=code,
                         **{**metrics, "scope": self.scope,
                            "correlationId": self.correlation_id, "ticket": self.ticket})

    @property
    def degraded(self) -> bool:
        return bool(getattr(self.events, "degraded", False))

    def flush(self) -> None:
        self.events.flush()


def resource_created_at(raw: JsonObject | None) -> str:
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


def _snapshot_ui_raw(body: JsonObject | None, fallback_tags: JsonObject | None = None) -> JsonObject:
    """Builds a compact UI snapshot stub preserving tags and ARM ID references without duplicating full properties."""
    tags = (
        dict(body["tags"])
        if isinstance(body, dict) and isinstance(body.get("tags"), dict)
        else dict(fallback_tags or {})
    )
    refs: list[JsonObject] = []
    if isinstance(body, dict):
        seen_refs: set[str] = set()
        for item in references(body):
            rid = str(item["id"])
            rkey = rid.lower()
            if rkey not in seen_refs:
                seen_refs.add(rkey)
                refs.append({"id": rid})
    compact: JsonObject = {}
    if tags:
        compact["tags"] = tags
    if refs:
        compact["references"] = refs
    return compact


class LiveConsole:
    def __init__(
        self, config: ConsoleConfig, arm: Arm, archive: BrowseArchive,
        events_factory: Callable[[str], Events], logs_reader: LogsReader,
        *, agent_reasoner: AgentReasoner | None = None,
        learn_mcp: MicrosoftLearnMcpClient | None = None,
    ) -> None:
        self.config, self.arm, self.archive = config, arm, archive
        self.events_factory, self.logs_reader = events_factory, logs_reader
        self.logging_warning = config.logging_warning
        self.logging_healthy = config.capture.logging_enabled and not config.logging_warning
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="armbackup-operation")
        self.jobs: dict[str, JsonObject] = {}
        self.futures: dict[str, Future[None]] = {}
        self.jobs_lock = threading.Lock()
        self.snapshot_only = False
        self.scheduler_active = False
        self.storage_bootstrapped = False
        self.tenant_id = ""
        self.seed_dir: Path | None = None
        self.on_state_change: Callable[[], None] = lambda: None
        self._view_cache_lock = threading.Lock()
        self._view_cache: tuple[str, str, JsonObject] | None = None
        self._collect_ctx = threading.local()
        self.catalog = CatalogManager(
            archive,
            inventory_scope=config.inventory_scope,
            lab_id=config.lab_id,
        )
        self.storage_manager = StorageManager(
            archive,
            self.catalog,
            inventory_scope=config.inventory_scope,
            lab_id=config.lab_id,
        )
        self.procedure_store = ProcedureStore(archive)
        self.feedback_store = FeedbackStore(archive)
        self.agent_memory = AgentMemoryStore(archive, procedure_store=self.procedure_store)
        self.api_resolver = ProviderApiResolver(arm)
        self._runtime_api_overrides: dict[str, str] = {}
        self.learn_mcp: MicrosoftLearnMcpClient | None = (
            learn_mcp
            if learn_mcp is not None
            else (
                MicrosoftLearnMcpClient(config.foundry.learn_mcp_url)
                if config.foundry.learn_mcp_enabled and config.archive_mode == "blob"
                else None
            )
        )
        self.agent_orchestrator = RestoreAgentOrchestrator(
            config=config.foundry,
            memory_store=self.agent_memory,
            api_resolver=self.api_resolver,
            reasoner=agent_reasoner,
            learn_mcp=self.learn_mcp,
            procedure_store=self.procedure_store,
            feedback_store=self.feedback_store,
        )
        self.views = StateRefresher(
            self.state_view,
            self.collect_state,
            bootstrap=lambda: self.bootstrap_storage(),
            verify=lambda: self.verify_connection(),
            track_collection=lambda: self.snapshot_only,
        )

    def _effective_api(self, resource_type: str) -> str:
        kind = resource_type.lower()
        if kind in self._runtime_api_overrides:
            return self._runtime_api_overrides[kind]
        return self.config.api_version(kind)

    def _fallback_ga_api(self, resource: Resource, current_api: str, exc: ArmHttpError) -> str:
        if self.config.inventory_scope != "subscription" or exc.status != 400:
            return ""
        if exc.code not in {
            "InvalidApiVersionParameter",
            "NoRegisteredProviderFound",
            "NoRegisteredResourceType",
            "UnsupportedApiVersion",
        }:
            return ""
        resolved = self.api_resolver.resolve_latest_api_version(
            resource.subscription,
            resource.type,
            error_message=str(exc),
            supported_from_error=getattr(exc, "supported_api_versions", ()),
            current_api=current_api,
        )
        if not resolved or resolved.endswith("-preview") or resolved == current_api:
            return ""
        kind = resource.type.lower()
        self._runtime_api_overrides[kind] = resolved
        try:
            self.agent_memory.record_memories([{
                "kind": "api_version_override",
                "resourceType": kind,
                "apiVersion": resolved,
                "previousApiVersion": current_api,
                "reason": (
                    f"ARM API 폐기·미지원 감지({exc.code}: {current_api})로 "
                    f"구독 프로바이더 최신 정식(GA) 버전({resolved})으로 자동 승격"
                ),
            }])
        except Exception:
            pass
        return resolved

    def bootstrap_storage(self, seed_dir: Path | None = None) -> bool:
        """Creates the isolated Storage container and writes any startup seed blobs over Private Endpoint."""
        if self.storage_bootstrapped:
            return True
        effective_seed = seed_dir if seed_dir is not None else self.seed_dir
        bootstrap_fn = getattr(self.archive, "bootstrap", None)
        if not callable(bootstrap_fn):
            self.storage_bootstrapped = True
            return True
        marker = encode_json({
            "schemaVersion": 1,
            "scope": self.config.scope,
            "storage": self.config.capture.storage_url,
            "container": self.config.capture.container,
            "prefix": self.config.capture.prefix,
            "initializedBy": os.environ.get("WEBSITE_SITE_NAME", "armbackup-startup"),
            "initializedAt": utc_now(),
        })
        try:
            seeded = bootstrap_fn(metadata=marker, seed_dir=effective_seed)
            self.storage_bootstrapped = True
            print(json.dumps({
                "Event": "storage_bootstrapped",
                "Container": self.config.capture.container,
                "Prefix": self.config.capture.prefix,
                "SeededBlobs": seeded,
            }, ensure_ascii=False), flush=True)
            return True
        except (BackupError, AzureError, OSError, ValueError) as exc:
            reason = str(exc) if isinstance(exc, BackupError) else type(exc).__name__
            print(json.dumps({
                "Event": "storage_bootstrap_deferred",
                "Container": self.config.capture.container,
                "Message": reason,
            }, ensure_ascii=False), flush=True)
            return False

    def _record_logging_warning(self, message: str) -> None:
        self.logging_warning = message
        self.logging_healthy = False

    @classmethod
    def connect(cls, config: ConsoleConfig, *, snapshot_only: bool = False) -> LiveConsole:
        auth: TokenCredential = credential(
            config.capture.credential,
            config.capture.client_id,
            resource_id=config.capture.identity_resource_id,
            object_id=config.capture.identity_object_id,
            require_user_assigned=config.capture.require_user_assigned_identity,
            subscriptions=config.capture.subscriptions,
            resource_groups=config.capture.resource_groups,
        )
        arm = ArmClient(auth, retries=config.capture.retries, timeout=config.capture.timeout)
        archive: BrowseArchive
        if config.archive_mode == "local":
            if config.local_archive is None:
                raise BackupError("Local archive path is missing")
            archive = LocalArchive(config.local_archive)
        else:
            archive = BlobArchive(
                config.capture, auth,
                auto_create_container=snapshot_only,
                defer_preflight=snapshot_only,
            )
        holder: list[LiveConsole] = []
        reasoner = FoundryProjectClient(config.foundry, auth) if config.foundry.enabled else None
        result = cls(
            config, arm, archive,
            lambda run_id: make_events(
                config.capture, auth, run_id,
                on_warning=(lambda msg: holder[0]._record_logging_warning(msg)) if holder else None,
            ),
            LogsReader(auth, config.workspace_guid, config.scope),
            agent_reasoner=reasoner,
        )
        holder.append(result)
        result.snapshot_only = snapshot_only
        if not snapshot_only:
            try:
                result.verify_connection()
            except (BackupError, AzureError, OSError, ValueError):
                result.close()
                raise
        return result

    def verify_connection(self) -> None:
        config, arm = self.config, self.arm
        self.guard_scope()
        if config.archive_mode == "blob":
            account = config.capture.storage_url.split("//", 1)[1].split(".", 1)[0]
            try:
                storage = arm.request("GET", config.storage_scope +
                                      f"/providers/Microsoft.Storage/storageAccounts/{account}", "2023-05-01")
                if config.inventory_scope == "lab" and storage.get("tags", {}).get("armbackupLab") != config.lab_id:
                    raise BackupError("Backup storage does not belong to the approved lab")
            except ArmHttpError as exc:
                if config.inventory_scope == "lab" or exc.status != 403:
                    raise
        if config.capture.logging_enabled:
            try:
                verify_log_destination(config.capture, arm)
                workspace = arm.request("GET", config.capture.workspace_id, "2023-09-01")
                customer_id = str(workspace.get("properties", {}).get("customerId", ""))
                if customer_id.lower() != config.workspace_guid.lower():
                    raise BackupError("Workspace query GUID differs from the designated ingestion workspace")
                self.logging_warning = config.logging_warning
                self.logging_healthy = not bool(self.logging_warning)
            except (BackupError, AzureError, OSError, ValueError) as exc:
                reason = (
                    str(exc) if isinstance(exc, BackupError)
                    else f"Log Analytics check failed ({type(exc).__name__})"
                )
                self._record_logging_warning(reason)
                print(json.dumps({"Event": "logging_verification_degraded",
                                  "ErrorCode": type(exc).__name__, "Message": reason},
                                 ensure_ascii=False), flush=True)

    def close(self) -> None:
        self.executor.shutdown(wait=True, cancel_futures=False)
        self.views.close()

    def guard_scope(self) -> JsonObject:
        if self.config.inventory_scope == "subscription":
            subscription = self.arm.request("GET", self.config.scope, "2022-12-01")
            if (str(subscription.get("subscriptionId", "")).lower() != self.config.subscription.lower()
                    or subscription.get("state") != "Enabled"):
                raise BackupError("Configured subscription is unavailable or not enabled")
            tid = str(subscription.get("tenantId", "")).strip()
            if UUID.fullmatch(tid):
                self.tenant_id = tid.lower()
            return subscription
        group = self.arm.request("GET", self.config.scope, "2021-04-01")
        if group.get("tags", {}).get("armbackupLab") != self.config.lab_id:
            raise BackupError("Lab ownership tag is missing or changed; no operation is allowed")
        if group.get("properties", {}).get("provisioningState") not in {None, "Succeeded"}:
            raise BackupError("Resource group is not in a stable state; no operation is allowed")
        return group

    def troubleshoot(self, resource_id: str) -> JsonObject:
        resource = self.config.resource(resource_id)
        if resource.type != AGW or not isinstance(self.arm, ArmClient):
            raise BackupError("Backend health diagnostics are available only for connected LAB Application Gateways")
        self.guard_scope()
        observed = self.observe(resource, self.config.api_version(AGW))
        self.assert_restorable(observed, may_be_missing=False)
        health = self.arm.request_operation(
            "POST", resource.id + "/backendhealth", self.config.api_version(AGW), {}, max_polls=12,
        )
        if not isinstance(health.get("backendAddressPools"), list):
            raise BackupError("Gateway backend health did not return its expected result")
        logs: JsonObject
        try:
            logs = self.logs_reader.gateway(resource.id)
        except BackupError as exc:
            logs = {"source": "log-analytics", "error": str(exc), "status": "Unconfirmed"}
        return {"resourceId": resource.id, "source": "ARM backendhealth", "observedAt": utc_now(),
                "health": health, "logs": logs, "dataPlaneRecoveryGuaranteed": False}

    def inventory(self) -> list[JsonObject]:
        self.guard_scope()
        result = []
        limit = 5000 if self.config.inventory_scope == "subscription" else 500
        for index, raw in enumerate(
            self.arm.pages(self.config.read_scope + "/resources?$expand=createdTime", "2021-04-01")
        ):
            if index >= limit:
                raise BackupError(f"Inventory exceeds {limit} resources; narrow the configured scope")
            tags = object_value(raw.get("tags", {}), "inventory tags")
            if self.config.inventory_scope == "lab" and tags.get("armbackupWorkload") != "true":
                continue
            if str(raw.get("type", "")).lower() not in SUPPORTED_TYPES:
                continue
            resource = self.config.read_resource(raw.get("id", ""))
            if self.config.inventory_scope == "lab" and tags.get("armbackupLab") != self.config.lab_id:
                raise BackupError("A selected workload has an unexpected lab ownership tag")
            if resource.type != str(raw.get("type", "")).lower():
                raise BackupError("Resource ID and reported type differ")
            result.append(raw)
        return self.expand_contained_children(result, limit=limit)

    def expand_contained_children(self, items: list[JsonObject], *, limit: int | None = None) -> list[JsonObject]:
        if limit is None:
            limit = 5000 if self.config.inventory_scope == "subscription" else 500
        result = list(items)
        seen = {str(raw["id"]).lower() for raw in result}
        expandable_types = {LB, FW_POLICY, PRIVATE_DNS, VM, VMSS, WEB_SITE, STORAGE_ACCOUNT, AFD}
        collection_by_type = {
            LB: ("backendAddressPools", True),
            FW_POLICY: ("ruleCollectionGroups", False),
            PRIVATE_DNS: ("virtualNetworkLinks", False),
            VM: ("extensions", False),
            VMSS: ("extensions", False),
        }

        def expand_parent(parent: JsonObject) -> tuple[set[str], list[JsonObject]]:
            ptype = str(parent["type"]).lower()
            removed_prefixes: set[str] = set()
            discovered: list[JsonObject] = []

            def children(target: JsonObject, collection: str, api: str, *, strict_404: bool = True) -> list[JsonObject]:
                try:
                    return list(self.arm.pages(target["id"] + "/" + collection, api))
                except ArmHttpError as exc:
                    target_res = self.config.read_resource(target["id"])
                    alt_api = self._fallback_ga_api(target_res, api, exc)
                    if alt_api:
                        return list(self.arm.pages(target["id"] + "/" + collection, alt_api))
                    if exc.status == 403 and self.config.inventory_scope == "subscription":
                        return []
                    if exc.status != 404:
                        raise
                    observed = self.observe(
                        target_res, api, require_ownership=self.config.inventory_scope == "lab",
                    )
                    if observed["status"] == "missing":
                        removed_prefixes.add(str(target["id"]).lower())
                        return []
                    if not strict_404 and self.config.inventory_scope == "subscription":
                        return []
                    raise

            parent_created = resource_created_at(parent)
            if ptype in collection_by_type:
                collection_name, strict_404 = collection_by_type[ptype]
                for child in children(parent, collection_name, self._effective_api(ptype), strict_404=strict_404):
                    self.config.read_resource(child.get("id", ""))
                    child_created = resource_created_at(child) or parent_created
                    discovered.append({
                        **child,
                        "tags": parent.get("tags", {}),
                        "ownershipParent": parent["id"],
                        **({"createdTime": child_created} if child_created else {}),
                    })
                return removed_prefixes, discovered

            if ptype == WEB_SITE:
                cfg_id = parent["id"] + "/config/web"
                cfg_api = self._effective_api(WEB_SITE_CONFIG)
                try:
                    cfg_raw: JsonObject | None = self.arm.request("GET", cfg_id, cfg_api)
                except ArmHttpError as exc:
                    alt_api = self._fallback_ga_api(self.config.read_resource(cfg_id), cfg_api, exc)
                    if alt_api:
                        try:
                            cfg_raw = self.arm.request("GET", cfg_id, alt_api)
                        except ArmHttpError as retry_exc:
                            if retry_exc.status in {400, 403, 404, 405} and self.config.inventory_scope == "subscription":
                                cfg_raw = None
                            else:
                                raise
                    elif exc.status in {400, 403, 404, 405} and self.config.inventory_scope == "subscription":
                        cfg_raw = None
                    else:
                        raise
                if isinstance(cfg_raw, dict) and isinstance(cfg_raw.get("id"), str):
                    self.config.read_resource(cfg_raw["id"])
                    child_created = resource_created_at(cfg_raw) or parent_created
                    discovered.append({
                        **cfg_raw,
                        "tags": parent.get("tags", {}),
                        "ownershipParent": parent["id"],
                        **({"createdTime": child_created} if child_created else {}),
                    })
                return removed_prefixes, discovered

            if ptype == STORAGE_ACCOUNT:
                acct_kind = str(parent.get("kind") or "").lower()
                storage_subservices: list[tuple[str, str]] = []
                if acct_kind != "filestorage":
                    storage_subservices.append(("blobServices", self._effective_api(STORAGE_BLOB_SERVICE)))
                if acct_kind not in {"blobstorage", "blockblobstorage"}:
                    storage_subservices.append(("fileServices", self._effective_api(STORAGE_FILE_SERVICE)))
                if acct_kind not in {"blobstorage", "blockblobstorage", "filestorage"}:
                    storage_subservices.append(("queueServices", self._effective_api(STORAGE_QUEUE_SERVICE)))
                    storage_subservices.append(("tableServices", self._effective_api(STORAGE_TABLE_SERVICE)))
                for collection_name, svc_api in storage_subservices:
                    try:
                        svc_children = children(parent, collection_name, svc_api, strict_404=False)
                    except ArmHttpError as exc:
                        if exc.status in {400, 404, 405} and self.config.inventory_scope == "subscription":
                            svc_children = []
                        else:
                            raise
                    for child in svc_children:
                        self.config.read_resource(child.get("id", ""))
                        child_created = resource_created_at(child) or parent_created
                        discovered.append({
                            **child,
                            "tags": parent.get("tags", {}),
                            "ownershipParent": parent["id"],
                            **({"createdTime": child_created} if child_created else {}),
                        })
                if acct_kind != "filestorage":
                    mgmt_id = parent["id"] + "/managementPolicies/default"
                    mgmt_api = self._effective_api(STORAGE_MANAGEMENT_POLICY)
                    try:
                        mgmt_raw: JsonObject | None = self.arm.request("GET", mgmt_id, mgmt_api)
                    except ArmHttpError as exc:
                        if exc.status in {400, 403, 404, 405}:
                            mgmt_raw = None
                        else:
                            raise
                    if isinstance(mgmt_raw, dict) and isinstance(mgmt_raw.get("id"), str):
                        self.config.read_resource(mgmt_raw["id"])
                        child_created = resource_created_at(mgmt_raw) or parent_created
                        discovered.append({
                            **mgmt_raw,
                            "tags": parent.get("tags", {}),
                            "ownershipParent": parent["id"],
                            **({"createdTime": child_created} if child_created else {}),
                        })
                return removed_prefixes, discovered

            if ptype == AFD:
                profile_key = str(parent["id"]).lower()
                for collection in ("afdEndpoints", "originGroups", "ruleSets", "securityPolicies"):
                    if profile_key in removed_prefixes:
                        break
                    for child in children(parent, collection, self._effective_api(AFD)):
                        self.config.read_resource(child.get("id", ""))
                        child_created = resource_created_at(child) or parent_created
                        enriched_child = {
                            **child,
                            "tags": parent.get("tags", {}),
                            "ownershipParent": parent["id"],
                            **({"createdTime": child_created} if child_created else {}),
                        }
                        discovered.append(enriched_child)
                        kind = str(child["type"]).lower()
                        subcollection = {
                            AFD_ENDPOINT: "routes",
                            AFD_ORIGIN_GROUP: "origins",
                            AFD_RULESET: "rules",
                        }.get(kind)
                        if subcollection:
                            for nested in children(child, subcollection, self._effective_api(AFD)):
                                self.config.read_resource(nested.get("id", ""))
                                nested_created = resource_created_at(nested) or child_created
                                discovered.append({
                                    **nested,
                                    "tags": parent.get("tags", {}),
                                    "ownershipParent": parent["id"],
                                    **({"createdTime": nested_created} if nested_created else {}),
                                })
            return removed_prefixes, discovered

        parents = [
            raw for raw in result
            if str(raw["type"]).lower() in expandable_types
            and not (
                str(raw["type"]).lower() == VMSS
                and str((raw.get("properties") or {}).get("orchestrationMode", "")).lower() == "flexible"
            )
        ]
        if len(parents) > 1 and self.config.capture.workers > 1:
            with ThreadPoolExecutor(max_workers=min(len(parents), self.config.capture.workers)) as pool:
                batches = list(pool.map(expand_parent, parents))
        else:
            batches = [expand_parent(parent) for parent in parents]

        all_removed: set[str] = set()
        for removed_prefixes, _ in batches:
            all_removed.update(removed_prefixes)
        if all_removed:
            result[:] = [
                raw for raw in result
                if not any(
                    str(raw["id"]).lower() == prefix or str(raw["id"]).lower().startswith(prefix + "/")
                    for prefix in all_removed
                )
            ]
            seen = {str(raw["id"]).lower() for raw in result}

        for _, discovered in batches:
            for child in discovered:
                cid = str(child["id"]).lower()
                if cid in seen or any(cid == prefix or cid.startswith(prefix + "/") for prefix in all_removed):
                    continue
                result.append(child)
                seen.add(cid)
        if len(result) > limit:
            raise BackupError(f"Expanded inventory exceeds {limit} resources")
        return sorted(result, key=lambda raw: str(raw["id"]).lower())

    def observe(
        self,
        resource: Resource,
        api: str,
        *,
        require_ownership: bool | None = None,
        target_scope: str | None = None,
        parent_lookup: Callable[[str], JsonObject | None] | None = None,
    ) -> JsonObject:
        self.config.resource(resource.id, target_scope)
        if require_ownership is None:
            require_ownership = self.config.inventory_scope == "lab"
        try:
            raw = self.arm.request("GET", resource.id, api)
        except ArmHttpError as exc:
            alt_api = self._fallback_ga_api(resource, api, exc)
            if alt_api:
                try:
                    raw = self.arm.request("GET", resource.id, alt_api)
                    api = alt_api
                except ArmHttpError as retry_exc:
                    exc = retry_exc
                else:
                    exc = None  # type: ignore[assignment]
            if exc is not None:
                if exc.status == 404 and exc.code in {"ResourceNotFound", "NotFound", "ParentResourceNotFound"}:
                    self.guard_scope()
                    return {"status": "missing", "confirmed": True, "observedAt": utc_now(),
                            "apiVersion": api}
                return {"status": "error", "code": str(exc), "observedAt": utc_now(),
                        "apiVersion": api}
        except BackupError as exc:
            return {"status": "error", "code": str(exc), "observedAt": utc_now(),
                    "apiVersion": api}
        ownership_tags = raw.get("tags", {})
        if resource.type.startswith((AFD + "/", LB + "/")) or (
            require_ownership and resource.type.startswith(CONTAINED_PARENT_PREFIXES)
        ):
            owner_id = ownership_parent(resource.id)
            if not owner_id:
                raise BackupError("Owned resource parent could not be identified")
            cached_parent = parent_lookup(owner_id.lower()) if parent_lookup is not None else None
            if cached_parent is not None:
                parent = cached_parent
            else:
                parent_kind = arm_identity(owner_id)[0]
                try:
                    parent = self.arm.request("GET", owner_id, self._effective_api(parent_kind))
                except (ArmHttpError, BackupError) as exc:
                    return {"status": "error", "code": "OwnershipParentUnconfirmed: " + str(exc),
                            "observedAt": utc_now(), "apiVersion": api}
            ownership_tags = parent.get("tags", {})
        if require_ownership and ownership_tags.get("armbackupLab") != self.config.lab_id:
            return {"status": "error", "code": "LabOwnershipChanged", "observedAt": utc_now(),
                    "apiVersion": api}
        props = raw.get("properties", {}) if isinstance(raw.get("properties"), dict) else {}
        extra: JsonObject = {}
        if isinstance(props.get("operationalState"), str):
            extra["operationalState"] = props["operationalState"]
        ip_conf = props.get("ipConfiguration")
        if isinstance(ip_conf, dict) and isinstance(ip_conf.get("id"), str):
            extra["attachedTo"] = ip_conf["id"]
        return {"status": "present", "raw": raw, "observedAt": utc_now(), "apiVersion": api,
                "metadataTags": ownership_tags,
                "provisioningState": props.get("provisioningState"),
                **extra,
                "fingerprint": digest(encode_json(raw))}

    def read_policy(self) -> JsonObject:
        record = self.policy_record()
        if record is None:
            return self.validate_policy({
                "scopeIds": [self.config.read_scope], "types": sorted(OFFICIAL_TYPES), "tags": [],
            })
        return self.validate_policy(record["policy"])

    def policy_record(self) -> JsonObject | None:
        names = self.archive.names("console/policies")
        records = [json_document(self.archive.get(name), "stored policy") for name in names]
        if any(type(record.get("revision", 0)) is not int for record in records):
            raise BackupError("Stored policy revision is invalid")
        return max(records, key=lambda record: (record.get("revision", 0), record.get("savedAt", ""))) if records else None

    def validate_policy(self, raw: object) -> JsonObject:
        policy = object_value(raw, "target policy")
        keys(policy, {"scopeIds", "types", "tags"}, "target policy")
        scopes, types, tags = policy.get("scopeIds"), policy.get("types"), policy.get("tags")
        if (not isinstance(scopes, list) or not scopes or len(scopes) > 500
                or not all(isinstance(scope, str) for scope in scopes)
                or not isinstance(types, list) or not types or len(types) > len(SUPPORTED_TYPES)
                or not all(isinstance(kind, str) and kind.lower() in SUPPORTED_TYPES for kind in types)
                or not isinstance(tags, list) or len(tags) > 10):
            raise BackupError("Select valid resource scopes and at least one supported type")
        resolved = []
        groups: set[str] | None = None
        subscription = f"/subscriptions/{self.config.subscription}"
        for scope in scopes:
            if scope.lower().startswith("/providers/microsoft.management/managementgroups/"):
                if groups is None:
                    groups = {item["id"].lower() for item in management_groups(self.arm, self.config.subscription)}
                if scope.lower() not in groups:
                    raise BackupError("Management group is outside the configured subscription ancestry")
                scope = self.config.read_scope
            if scope in {"subscription", "resource-group"} or scope.lower() == subscription.lower():
                scope = (self.config.read_scope if scope != "resource-group" else self.config.storage_scope)
            if self.config.inventory_scope == "lab" and scope.lower() == self.config.scope.lower():
                scope = "resource-group"
            elif scope.lower() == self.config.read_scope.lower():
                pass
            elif (self.config.inventory_scope == "subscription"
                  and re.fullmatch(re.escape(subscription) + r"/resourceGroups/[^/?%#\\]+",
                                   scope, re.IGNORECASE)):
                pass
            else:
                self.config.read_resource(scope)
            resolved.append(scope)
        for tag in tags:
            tag = object_value(tag, "tag condition")
            keys(tag, {"key", "operator", "value"}, "tag condition")
            if (not isinstance(tag.get("key"), str) or not 1 <= len(tag["key"].strip()) <= 128
                    or tag.get("operator") not in {"equals", "exists"}
                    or not isinstance(tag.get("value", ""), str)
                    or len(tag.get("value", "")) > 256
                    or (tag["operator"] == "equals" and not tag.get("value"))):
                raise BackupError("Invalid tag condition")
        return {"scopeIds": list(dict.fromkeys(resolved)),
                "types": sorted({kind.lower() for kind in types}), "tags": tags}

    @staticmethod
    def selected(raw: JsonObject, policy: JsonObject) -> bool:
        rid, kind = str(raw["id"]).lower(), str(raw["type"]).lower()
        contained = kind.startswith((AFD + "/", LB + "/"))
        scopes = {scope.lower() for scope in policy["scopeIds"]}
        containers = {scope for scope in scopes if re.fullmatch(
            r"/subscriptions/[^/]+(?:/resourcegroups/[^/]+)?", scope)}
        if ("resource-group" not in scopes and rid not in scopes
                and not any(rid.startswith(scope + "/") for scope in containers)
                and not (contained and any(rid.startswith(scope + "/") for scope in scopes))):
            return False
        if kind not in policy["types"] and not (contained and any(
                kind.startswith(parent + "/") for parent in policy["types"] if parent in {AFD, LB})):
            return False
        tags = {name.lower(): value for name, value in raw.get("tags", {}).items()}
        return all(tag["key"].lower() in tags and (
            tag["operator"] == "exists" or tags[tag["key"].lower()] == tag["value"]
        ) for tag in policy["tags"])

    def _has_archive_blob(self, name: str, names: set[str] | None = None) -> bool:
        if names is not None:
            return name in names
        return self.archive.read_pointer(name) is not None

    def read_run(self, run_id: str, names: set[str] | None = None) -> JsonObject:
        if not RUN_ID.fullmatch(run_id):
            raise BackupError("Invalid backup run ID")
        pack_name = pack_blob_name(run_id)
        if self._has_archive_blob(pack_name, names):
            pack_data = read_pack_full(self.archive, pack_name, expected_run_id=run_id)
            for envelope in pack_data["envelopes"]:
                resource = self.config.read_resource(envelope.get("resourceId", ""))
                if envelope.get("resourceType") != resource.type:
                    raise BackupError("Snapshot resource identity mismatch")
            return {
                "manifest": pack_data["manifest"],
                "envelopes": pack_data["envelopes"],
                "verified": pack_data["verified"],
                **({"complete": pack_data["complete"]} if pack_data.get("complete") else {}),
            }

        # Dual-Read fallback for unmigrated v1 backup runs.
        root = f"runs/{run_id}"
        manifest_raw = self.archive.get(root + "/manifest.json")
        manifest = json_document(manifest_raw, "manifest")
        complete_name = root + "/COMPLETE.json"
        if names is None:
            names = set(self.archive.names(root))
        complete = (json_document(self.archive.get(complete_name), "completion marker")
                    if complete_name in names else {})
        verified = (manifest.get("status") == "Captured" and complete.get("runId") == run_id
                    and complete.get("manifestSha256") == digest(manifest_raw))
        if manifest.get("runId") != run_id or manifest.get("schemaVersion") != 1:
            raise BackupError("Manifest schema or run ID mismatch")
        envelopes = []
        for entry in manifest.get("resources", []):
            entry = object_value(entry, "manifest resource")
            if entry.get("status") != "Captured":
                continue
            resource = self.config.read_resource(entry.get("id", ""))
            expected = root + f"/resources/{digest(resource.id.lower().encode())}.json"
            if entry.get("blob") != expected:
                raise BackupError("Snapshot archive path mismatch")
            payload = self.archive.get(expected)
            if digest(payload) != entry.get("sha256"):
                raise BackupError("Snapshot hash mismatch")
            envelope = json_document(payload, "snapshot")
            if (str(envelope.get("resourceId", "")).lower() != resource.id.lower()
                    or envelope.get("resourceType") != resource.type):
                raise BackupError("Snapshot resource identity mismatch")
            envelopes.append(envelope)
        return {"manifest": manifest, "envelopes": envelopes, "verified": verified}

    def read_run_resource(self, run_id: str, resource_id: str) -> JsonObject:
        """Reads only one resource snapshot from a v2 .pack run via Range GET (with v1 fallback)."""
        if not RUN_ID.fullmatch(run_id):
            raise BackupError("Invalid backup run ID")
        pack_name = pack_blob_name(run_id)
        if self._has_archive_blob(pack_name):
            header = read_pack_header(self.archive, pack_name, expected_run_id=run_id)
            target_key = resource_id.lower()
            matching_chunks = [
                item for item in header["chunks"]
                if str(item.get("resourceIdKey", "")).lower() == target_key
                or str(item.get("resourceIdKey", "")).lower().startswith(target_key + "/")
            ]
            envelopes: list[JsonObject] = []
            for chunk in matching_chunks:
                resource = self.config.read_resource(str(chunk["resourceId"]))
                env = read_pack_chunk(
                    self.archive,
                    pack_name,
                    offset=int(chunk["offset"]),
                    length=int(chunk["length"]),
                    compressed_sha256=str(chunk["compressedSha256"]),
                    envelope_sha256=str(chunk["envelopeSha256"]),
                    expected_resource_id=resource.id,
                    expected_resource_type=resource.type,
                )
                envelopes.append(env)
            return {
                "manifest": header["manifest"],
                "envelopes": envelopes,
                "verified": header["verified"],
            }
        return self.read_run(run_id)

    def collect_state(self) -> JsonObject:
        self._collect_ctx.active = True
        self._collect_ctx.snapshot_inputs = None
        self._collect_ctx.archive_inputs = None
        try:
            state = self.state()
            if self.snapshot_only:
                state["changeHistory"] = self.archive_history()
                try:
                    state["relations"] = self.live_bundle_inventory()
                except BackupError as exc:
                    state["relations"] = {"status": "Unavailable", "error": str(exc)}
                    state["warnings"].append(f"Relations: {exc}")
            return state
        finally:
            self._collect_ctx.active = False
            self._collect_ctx.snapshot_inputs = None
            self._collect_ctx.archive_inputs = None

    def policy_targets(self, resources: dict[str, JsonObject], observations: dict[str, JsonObject],
                       policy: JsonObject) -> set[str]:
        """IDs a backup under the saved policy would capture: selected, contained and related resources."""
        official = self.config.inventory_scope != "lab"
        chosen = {rid for rid, raw in resources.items() if self.selected(raw, policy)
                  and (not official or str(raw["type"]).lower() in OFFICIAL_TYPES)}
        if not official:
            return chosen
        targets = set(chosen)
        for rid in chosen:
            profile = next((entry for entry in CATALOG["resources"]
                            if entry["type"] == str(resources[rid]["type"]).lower()), None)
            if profile is None:
                continue
            targets.update(other for other, item in resources.items()
                           if str(item["type"]).lower() in profile["containedTypes"]
                           and other.startswith(rid + "/"))
            raw = observations[rid].get("raw")
            for reference in references(raw) if raw is not None else []:
                if related_kind(reference["id"]) in profile["relatedTypes"]:
                    targets.add(reference["id"].lower())
        return targets

    def state(self) -> JsonObject:
        with self.agent_memory.evolution_scope():
            return self._state_impl()

    def _state_impl(self) -> JsonObject:
        started = utc_now()
        inventory = self.inventory()
        warnings: list[str] = []
        resources = {str(raw["id"]).lower(): raw for raw in inventory}

        # Reconcile v2 catalog in O(1) listing + load any unmigrated legacy v1 runs (Dual-Read).
        v2_catalog_runs = self.catalog.reconcile(locked=False)
        v2_run_ids = {str(item["runId"]) for item in v2_catalog_runs}

        all_run_names = set(self.archive.names("runs", limit=10000))
        legacy_v1_ids = sorted(
            {
                name.split("/")[1]
                for name in all_run_names
                if re.fullmatch(r"runs/\d{8}T\d{6}Z-[a-f0-9]{12}/manifest\.json", name)
            }
            - v2_run_ids,
        )

        combined_candidates: list[tuple[str, str, JsonObject | None]] = [
            (str(item["runId"]), "v2", item) for item in v2_catalog_runs
        ] + [(rid, "v1", None) for rid in legacy_v1_ids]
        combined_candidates.sort(key=lambda item: item[0], reverse=True)
        total_run_count = len(combined_candidates)

        loaded_v1_runs: dict[str, JsonObject] = {}
        effective_candidates: list[tuple[str, str, JsonObject | None]] = []
        overflow_latest_v2: dict[str, tuple[JsonObject, JsonObject]] = {}
        overflow_valid_v2_runs: list[JsonObject] = []
        has_overflow_v1 = False
        for run_id, source_kind, cat_item in combined_candidates[:30]:
            if source_kind == "v2" and cat_item is not None:
                if cat_item.get("status") == "IntegrityError":
                    warnings.append(f"Backup {run_id}: {cat_item.get('error', 'IntegrityError')}")
                    effective_candidates.append((run_id, source_kind, cat_item))
                    continue
                validated_item = cat_item
                for res_item in cat_item.get("resources", []):
                    try:
                        self.config.read_resource(str(res_item["resourceId"]))
                    except BackupError as exc:
                        warnings.append(f"Backup {run_id}: {exc}")
                        validated_item = {
                            **cat_item,
                            "status": "IntegrityError",
                            "verified": False,
                            "error": str(exc),
                            "resources": [],
                        }
                        break
                if validated_item.get("status") != "IntegrityError":
                    for res_item in validated_item.get("resources", []):
                        rid_key = str(res_item["resourceId"]).lower()
                        synthetic_raw: JsonObject = {
                            "id": res_item["resourceId"],
                            "name": res_item["name"],
                            "type": res_item["resourceType"],
                            "location": res_item.get("location", ""),
                            "tags": dict(res_item.get("tags") or {}),
                            **({"createdTime": res_item["createdAt"]} if res_item.get("createdAt") else {}),
                        }
                        existing = resources.setdefault(rid_key, synthetic_raw)
                        if not resource_created_at(existing) and res_item.get("createdAt"):
                            existing["createdTime"] = res_item["createdAt"]
                effective_candidates.append((run_id, source_kind, validated_item))
            else:
                effective_candidates.append((run_id, source_kind, None))
                try:
                    v1_run = self.read_run(run_id, all_run_names)
                except BackupError as exc:
                    warnings.append(f"Backup {run_id}: {exc}")
                    loaded_v1_runs[run_id] = {
                        "manifest": {"runId": run_id, "status": "IntegrityError"},
                        "envelopes": [],
                        "verified": False,
                        "error": str(exc),
                    }
                    continue
                loaded_v1_runs[run_id] = v1_run
                for envelope in v1_run["envelopes"]:
                    rid_key = str(envelope["resourceId"]).lower()
                    raw = {**envelope["raw"], "tags": snapshot_tags(envelope)}
                    existing = resources.setdefault(rid_key, raw)
                    if not resource_created_at(existing):
                        envelope_created = resource_created_at(raw)
                        if envelope_created:
                            existing["createdTime"] = envelope_created

        # Preserve per-resource latestView snapshots and backup health even when >30 single-item
        # backups push earlier full/partial v2 runs outside the 30-run DTO window.
        for _run_id, source_kind, cat_item in combined_candidates[30:]:
            if source_kind != "v2" or cat_item is None:
                has_overflow_v1 = True
                continue
            if cat_item.get("status") == "IntegrityError":
                continue
            invalid_overflow = False
            for res_item in cat_item.get("resources", []):
                try:
                    self.config.read_resource(str(res_item["resourceId"]))
                except BackupError:
                    invalid_overflow = True
                    break
            if invalid_overflow:
                continue
            if cat_item.get("kind") != "safety":
                overflow_valid_v2_runs.append(cat_item)
            if not cat_item.get("verified") or cat_item.get("kind") == "safety":
                continue
            for res_item in cat_item.get("resources", []):
                rid_key = str(res_item["resourceId"]).lower()
                overflow_latest_v2.setdefault(rid_key, (cat_item, res_item))
                synthetic_raw_overflow: JsonObject = {
                    "id": res_item["resourceId"],
                    "name": res_item["name"],
                    "type": res_item["resourceType"],
                    "location": res_item.get("location", ""),
                    "tags": dict(res_item.get("tags") or {}),
                    **({"createdTime": res_item["createdAt"]} if res_item.get("createdAt") else {}),
                }
                existing_overflow = resources.setdefault(rid_key, synthetic_raw_overflow)
                if not resource_created_at(existing_overflow) and res_item.get("createdAt"):
                    existing_overflow["createdTime"] = res_item["createdAt"]

        observations: dict[str, JsonObject] = {}
        require_own = self.config.inventory_scope == "lab"
        root_items: list[tuple[str, JsonObject]] = []
        child_items: list[tuple[str, JsonObject]] = []
        for rid, raw in resources.items():
            rtype = str(raw["type"]).lower()
            if rtype.startswith((AFD + "/", LB + "/")) or (
                require_own and rtype.startswith(CONTAINED_PARENT_PREFIXES)
            ):
                child_items.append((rid, raw))
            else:
                root_items.append((rid, raw))

        def observe_root(item: tuple[str, JsonObject]) -> tuple[str, JsonObject]:
            rid, raw = item
            resource = self.config.read_resource(raw["id"])
            api = self._effective_api(resource.type)
            return rid, self.observe(resource, api, require_ownership=require_own)

        with ThreadPoolExecutor(max_workers=self.config.capture.workers) as pool:
            if root_items:
                observations.update(pool.map(observe_root, root_items))
            if child_items:
                present_parents = {
                    rid: obs["raw"]
                    for rid, obs in observations.items()
                    if obs.get("status") == "present" and isinstance(obs.get("raw"), dict)
                }

                def observe_child(item: tuple[str, JsonObject]) -> tuple[str, JsonObject]:
                    rid, raw = item
                    resource = self.config.read_resource(raw["id"])
                    api = self._effective_api(resource.type)
                    return rid, self.observe(
                        resource,
                        api,
                        require_ownership=require_own,
                        parent_lookup=present_parents.get,
                    )

                observations.update(pool.map(observe_child, child_items))

        if getattr(self._collect_ctx, "active", False):
            self._collect_ctx.archive_inputs = (all_run_names, v2_catalog_runs)
            self._collect_ctx.snapshot_inputs = (inventory, observations)
        activity_status = "Available"
        group_resources: dict[str, list[str]] = (
            {} if self.config.inventory_scope == "subscription" else {self.config.group: []}
        )
        for raw in resources.values():
            group = self.config.read_resource(raw["id"]).group
            if self.config.inventory_scope == "subscription" or group == self.config.group:
                group_resources.setdefault(group, []).append(str(raw["id"]))

        def group_activity(group: str) -> tuple[dict[str, JsonObject], str]:
            try:
                return activity_changes(
                    self.arm, self.config.subscription, group,
                    days=self.config.activity_days, resource_ids=group_resources[group],
                    workers=self.config.capture.workers,
                ), ""
            except BackupError as exc:
                return {}, f"Activity Log ({group}): {exc}"

        with ThreadPoolExecutor(max_workers=self.config.capture.workers) as pool:
            activity = list(pool.map(group_activity, sorted(group_resources)))
        actors = {}
        for records, error in activity:
            actors.update(records)
            if error:
                warnings.append(error)
        failed_groups = sum(bool(error) for _, error in activity)
        if failed_groups:
            activity_status = "Unavailable" if failed_groups == len(activity) else "Partial"

        # Precompute canonical live configuration bodies & SHA-256 once so unchanged historical
        # snapshots in the 30-run window require zero Blob Range GETs.
        live_configs: dict[str, tuple[JsonObject | None, str, list[str], bool, JsonObject]] = {}
        for rid, observed in observations.items():
            kind = self.config.read_resource(resources[rid]["id"]).type
            observed_raw = observed.get("raw")
            cfg_body: JsonObject | None = None
            cfg_sha = ""
            res_warnings: list[str] = []
            settled = False
            if observed.get("status") == "present" and isinstance(observed_raw, dict):
                settled = not is_in_progress_provisioning(
                    (observed_raw.get("properties") or {}).get("provisioningState")
                    if isinstance(observed_raw.get("properties"), dict) else None,
                )
                try:
                    cfg_body = configuration(observed_raw, kind)
                    cfg_sha = digest(encode_json(cfg_body))
                except BackupError as exc:
                    res_warnings.append(str(exc))
            live_configs[rid] = (cfg_body, cfg_sha, res_warnings, settled, _snapshot_ui_raw(cfg_body))

        dto_runs: list[JsonObject] = []
        label_names = set(self.archive.names("console/labels"))
        chunk_env_cache: dict[str, JsonObject] = {}

        v1_prev_diffs: dict[tuple[str, str], JsonObject] = {}
        if loaded_v1_runs:
            prior_valid: dict[str, tuple[str, JsonObject | None, str]] = {}
            for cand_run_id, cand_kind, cand_cat in reversed(effective_candidates):
                if cand_kind == "v2" and cand_cat is not None:
                    if cand_cat.get("kind") == "safety" or not cand_cat.get("verified"):
                        continue
                    for c_res in cand_cat.get("resources", []):
                        c_rid = str(c_res["resourceId"]).lower()
                        if bool(c_res.get("validConfig")) and not is_in_progress_provisioning(
                            c_res.get("provisioningState"),
                        ):
                            prior_valid[c_rid] = (cand_run_id, None, str(c_res.get("configSha256") or ""))
                    continue
                cand_v1 = loaded_v1_runs.get(cand_run_id)
                if not cand_v1 or not cand_v1.get("verified") or cand_v1["manifest"].get("kind") == "safety":
                    continue
                for env in cand_v1["envelopes"]:
                    e_rid = str(env["resourceId"]).lower()
                    e_type = str(env["resourceType"]).lower()
                    e_valid = True
                    e_sha = ""
                    try:
                        e_cfg = configuration(env["raw"], e_type)
                        e_sha = digest(encode_json(e_cfg))
                        if is_in_progress_provisioning(
                            (env["raw"].get("properties") or {}).get("provisioningState")
                            if isinstance(env["raw"].get("properties"), dict) else None,
                        ):
                            e_valid = False
                    except BackupError:
                        e_valid = False
                    prev_info = prior_valid.get(e_rid)
                    if not e_valid:
                        v1_prev_diffs[(cand_run_id, e_rid)] = {
                            "beforeRunId": prev_info[0] if prev_info else "",
                            "kind": "unknown",
                            "propertyCount": 0,
                            "truncated": False,
                        }
                        continue
                    if prev_info is None:
                        v1_prev_diffs[(cand_run_id, e_rid)] = {
                            "beforeRunId": "",
                            "kind": "baseline",
                            "propertyCount": 0,
                            "truncated": False,
                        }
                    else:
                        prev_run_id, prev_env, prev_sha = prev_info
                        if e_sha and e_sha == prev_sha:
                            v1_prev_diffs[(cand_run_id, e_rid)] = {
                                "beforeRunId": prev_run_id,
                                "kind": "unchanged",
                                "propertyCount": 0,
                                "truncated": False,
                            }
                        elif prev_env is not None:
                            step_cmp = compare(
                                prev_env,
                                {"status": "present", "raw": env["raw"], "apiVersion": env["captureApiVersion"]},
                                e_type,
                                complete=True,
                            )
                            step_kind = (
                                "unchanged" if step_cmp["status"] == "same"
                                else "unknown" if step_cmp["status"] == "unknown"
                                else "changed"
                            )
                            v1_prev_diffs[(cand_run_id, e_rid)] = {
                                "beforeRunId": prev_run_id,
                                "kind": step_kind,
                                "propertyCount": len(step_cmp["diffs"]),
                                "truncated": bool(step_cmp["truncated"]),
                            }
                    prior_valid[e_rid] = (cand_run_id, env, e_sha)

        for run_id, source_kind, cat_item in effective_candidates:
            if source_kind == "v2" and cat_item is not None:
                label = str(cat_item.get("label") or "")
                label_name = f"console/labels/{run_id}.json"
                if not label and label_name in label_names:
                    label = json_document(self.archive.get(label_name), "backup label").get("label", "")
                    if not isinstance(label, str) or len(label) > 120:
                        raise BackupError("Stored backup label is invalid")
                if cat_item.get("status") == "IntegrityError":
                    dto_runs.append({
                        "id": run_id,
                        "kind": cat_item.get("kind", "manual"),
                        "capturedAt": cat_item.get("capturedAt", ""),
                        "status": "IntegrityError",
                        "partial": False,
                        "captureFailures": [],
                        "snapshots": [],
                        "absences": [],
                        "label": label,
                        "error": str(cat_item.get("error") or "IntegrityError"),
                        "inventorySource": cat_item.get("inventorySource", ""),
                        "selection": cat_item.get("selection"),
                        "resourceAttempts": [],
                    })
                    continue
                verified = bool(cat_item.get("verified"))
                snapshots: list[JsonObject] = []
                pack_corrupt_error = ""
                for res_item in cat_item.get("resources", []):
                    rid = str(res_item["resourceId"]).lower()
                    kind = str(res_item["resourceType"]).lower()
                    live_cfg_body, live_cfg_sha, _, live_settled, live_ui_raw = live_configs.get(
                        rid, (None, "", [], False, {}),
                    )
                    obs = observations[rid]
                    blocked_reason = str(res_item.get("blockedReason") or "")
                    if not blocked_reason:
                        try:
                            self.config.resource(str(res_item["resourceId"]))
                        except BackupError as exc:
                            blocked_reason = str(exc)

                    cap_api = str(res_item.get("captureApiVersion") or "")
                    obs_api = str(obs.get("apiVersion") or "")
                    if (
                        verified
                        and bool(res_item.get("validConfig"))
                        and not is_in_progress_provisioning(res_item.get("provisioningState"))
                        and live_cfg_body is not None
                        and live_settled
                        and res_item.get("configSha256")
                        and res_item.get("configSha256") == live_cfg_sha
                    ):
                        ui_raw = _snapshot_ui_raw(live_cfg_body, res_item.get("tags")) if res_item.get("tags") != (live_cfg_body.get("tags") or {}) else live_ui_raw
                        api_changed = bool(cap_api and obs_api and cap_api != obs_api)
                        result: JsonObject = {
                            "diffs": [],
                            "truncated": False,
                            "profile": "network-v1",
                            "status": "same",
                            "reason": (
                                f"비교 범위 내 동일 · API {cap_api} → {obs_api} 정규화 비교"
                                if api_changed else "비교 범위 내 동일"
                            ),
                            **({"apiVersionChanged": True} if api_changed else {}),
                        }
                    else:
                        try:
                            env_sha = str(res_item.get("envelopeSha256") or "")
                            envelope = chunk_env_cache.get(env_sha) if env_sha else None
                            if envelope is None:
                                envelope = read_pack_chunk(
                                    self.archive,
                                    str(cat_item["packBlob"]),
                                    offset=int(res_item["offset"]),
                                    length=int(res_item["length"]),
                                    compressed_sha256=str(res_item["compressedSha256"]),
                                    envelope_sha256=env_sha,
                                    expected_resource_id=str(res_item["resourceId"]),
                                    expected_resource_type=kind,
                                )
                                if env_sha:
                                    chunk_env_cache[env_sha] = envelope
                        except BackupError as exc:
                            pack_corrupt_error = str(exc)
                            warnings.append(f"Backup {run_id}: {exc}")
                            break
                        result = compare(envelope, obs, kind, complete=verified)
                        try:
                            body = configuration(envelope["raw"], kind)
                        except BackupError:
                            body = {}
                        ui_raw = _snapshot_ui_raw(body, res_item.get("tags"))

                    raw_prev = res_item.get("prevDiff")
                    prev_meta: JsonObject | None = (
                        {
                            "beforeRunId": str(raw_prev.get("beforeRunId") or ""),
                            "kind": str(raw_prev.get("kind") or "unknown"),
                            "propertyCount": int(raw_prev.get("propertyCount") or 0),
                            "truncated": bool(raw_prev.get("truncated")),
                        }
                        if isinstance(raw_prev, dict) else None
                    )
                    snapshots.append({
                        "resourceId": res_item["resourceId"],
                        "apiVersion": res_item["captureApiVersion"],
                        "complete": verified,
                        "capturedAt": res_item["capturedAt"],
                        "raw": ui_raw,
                        "configSha256": str(res_item.get("configSha256") or ""),
                        **({"prevDiff": prev_meta} if prev_meta is not None else {}),
                        "comparison": result,
                        "restoreSupported": not blocked_reason,
                        "blockedReason": blocked_reason,
                        "omittedCount": int(res_item.get("omittedCount") or 0),
                    })

                if pack_corrupt_error:
                    dto_runs.append({
                        "id": run_id,
                        "kind": cat_item.get("kind", "manual"),
                        "capturedAt": cat_item.get("capturedAt", ""),
                        "status": "IntegrityError",
                        "partial": False,
                        "captureFailures": [],
                        "snapshots": [],
                        "absences": [],
                        "label": label,
                        "error": pack_corrupt_error,
                        "inventorySource": cat_item.get("inventorySource", ""),
                        "selection": cat_item.get("selection"),
                        "resourceAttempts": [],
                    })
                else:
                    raw_status = str(cat_item.get("status") or "Incomplete")
                    dto_runs.append({
                        "id": run_id,
                        "kind": cat_item.get("kind", "manual"),
                        "capturedAt": cat_item.get("capturedAt", ""),
                        "status": (
                            "Captured" if verified
                            else (raw_status if raw_status != "Captured" else "Unverified")
                        ),
                        "partial": bool(cat_item.get("partial")),
                        "captureFailures": cat_item.get("captureFailures", []),
                        "snapshots": snapshots,
                        "absences": cat_item.get("absences", []),
                        "label": label,
                        "error": cat_item.get("error", ""),
                        "inventorySource": cat_item.get("inventorySource", ""),
                        "selection": cat_item.get("selection"),
                        "resourceAttempts": cat_item.get("resourceAttempts", []),
                    })
                continue

            # Legacy v1 run path
            run = loaded_v1_runs[run_id]
            manifest = run["manifest"]
            label = manifest.get("label", "")
            label_name = f"console/labels/{manifest['runId']}.json"
            if label_name in label_names:
                label = json_document(self.archive.get(label_name), "backup label").get("label", "")
                if not isinstance(label, str) or len(label) > 120:
                    raise BackupError("Stored backup label is invalid")
            snapshots = []
            for envelope in run["envelopes"]:
                rid, kind = str(envelope["resourceId"]).lower(), str(envelope["resourceType"])
                result = compare(envelope, observations[rid], kind, complete=run["verified"])
                v1_cfg_sha = ""
                try:
                    body = configuration(envelope["raw"], kind)
                    v1_cfg_sha = digest(encode_json(body))
                except BackupError:
                    body = {}
                blocked_reason = ""
                omitted: list[JsonObject] = []
                try:
                    restore_body(envelope["raw"], kind)
                    omitted = restore_omissions(envelope["raw"], kind)
                    unsupported = restore_profile_reason(envelope["raw"]) if self.config.inventory_scope != "lab" else ""
                    if unsupported:
                        raise BackupError(unsupported)
                    self.config.resource(envelope["resourceId"])
                    if self.config.inventory_scope == "lab" and (
                            snapshot_tags(envelope).get("armbackupLab") != self.config.lab_id
                            or snapshot_tags(envelope).get("armbackupWorkload") != "true"):
                        raise BackupError("Restore requires an explicitly marked LAB workload")
                except BackupError as exc:
                    blocked_reason = str(exc)
                v1_prev = v1_prev_diffs.get((str(manifest["runId"]), rid))
                snapshots.append({
                    "resourceId": envelope["resourceId"], "apiVersion": envelope["captureApiVersion"],
                    "complete": run["verified"], "capturedAt": envelope["capturedAt"],
                    "raw": _snapshot_ui_raw(body, snapshot_tags(envelope)),
                    "configSha256": v1_cfg_sha,
                    **({"prevDiff": v1_prev} if v1_prev is not None else {}),
                    "comparison": result, "restoreSupported": not blocked_reason,
                    "blockedReason": blocked_reason, "omittedCount": len(omitted),
                })
            dto_runs.append({
                "id": manifest["runId"], "kind": manifest.get("kind", "manual"),
                "capturedAt": manifest.get("finishedAt", manifest.get("startedAt", "")),
                "status": "Captured" if run["verified"] else manifest.get("status", "Incomplete")
                if manifest.get("status") != "Captured" else "Unverified",
                "partial": bool(manifest.get("partial")),
                "captureFailures": manifest.get("captureFailures", []),
                "snapshots": snapshots, "absences": manifest.get("absences", []),
                "label": label, "error": run.get("error", ""),
                "inventorySource": manifest.get("inventorySource", ""),
                "selection": manifest.get("selection"),
                "resourceAttempts": [
                    {"resourceId": entry["id"], "status": entry["status"]}
                    for entry in manifest.get("resources", []) if isinstance(entry.get("id"), str)
                ] + [
                    {"resourceId": entry["id"], "status": "Failed"}
                    for entry in manifest.get("captureFailures", []) if isinstance(entry.get("id"), str)
                ],
            })

        dto_current: JsonObject = {}
        for rid, observed in observations.items():
            observed_raw = observed.get("raw")
            live_cfg_body, _, resource_warnings, _, _ = live_configs[rid]
            current_body: JsonObject | None = None
            if observed_raw is not None and live_cfg_body is not None:
                current_body = {
                    **deepcopy(live_cfg_body),
                    "id": observed_raw["id"],
                    "name": observed_raw["name"],
                    "type": observed_raw["type"],
                }
            kind = self.config.read_resource(resources[rid]["id"]).type
            dto_current[rid] = {key: value for key, value in observed.items()
                                if key not in {"raw", "fingerprint"}}
            dto_current[rid].update({"raw": current_body, "actor": resource_actor(actors, rid, kind),
                                     "warnings": resource_warnings})
        journal_names = self.archive.names("console/jobs", limit=10000)
        finished = [json_document(self.archive.get(name), "operation journal")
                    for name in journal_names if name.endswith("/finished.json")]
        finished_ids = {entry["id"] for entry in finished}
        with self.jobs_lock:
            active_ids = [identifier for identifier, future in self.futures.items() if not future.done()]
        unresolved = [
            {**entry, "status": "Unconfirmed",
             "warning": "No durable terminal record in this archive. The operation may run in another session or have stopped; inspect current Azure state.",
             "writeAttempted": None}
            for name in journal_names if name.endswith("/requested.json")
            for entry in [json_document(self.archive.get(name), "operation request")]
            if entry["id"] not in finished_ids and entry["id"] not in active_ids
        ]
        journal = sorted(finished + unresolved,
                         key=lambda entry: str(entry.get("finishedAt", entry.get("startedAt", ""))),
                         reverse=True)[:30]
        for entry in journal:
            folder = f"console/jobs/{entry['id']}/"
            files = {name.removeprefix(folder) for name in journal_names if name.startswith(folder)}
            if DECISION in files:
                entry["decision"] = json_document(self.archive.get(folder + DECISION), "recovery decision")
            elif undecided(files):
                entry["decision"] = {"choice": "pending"}
        latest_sources: dict[str, JsonObject] = {}
        for run in dto_runs:
            if run["kind"] == "safety" or run["status"] != "Captured":
                continue
            for snapshot in run["snapshots"]:
                key = str(snapshot["resourceId"]).lower()
                if key not in latest_sources:
                    latest_sources[key] = {**snapshot, "sourceRunId": run["id"],
                                           "sourceLabel": run["label"], "sourceKind": run["kind"]}
        for rid_key, (cat_item, res_item) in overflow_latest_v2.items():
            if rid_key in latest_sources or rid_key not in observations:
                continue
            run_id = str(cat_item["runId"])
            label = str(cat_item.get("label") or "")
            label_name = f"console/labels/{run_id}.json"
            if not label and label_name in label_names:
                label = json_document(self.archive.get(label_name), "backup label").get("label", "")
                if not isinstance(label, str) or len(label) > 120:
                    raise BackupError("Stored backup label is invalid")
            kind = str(res_item["resourceType"]).lower()
            live_cfg_body, live_cfg_sha, _, live_settled, live_ui_raw = live_configs.get(
                rid_key, (None, "", [], False, {}),
            )
            obs = observations[rid_key]
            blocked_reason = str(res_item.get("blockedReason") or "")
            if not blocked_reason:
                try:
                    self.config.resource(str(res_item["resourceId"]))
                except BackupError as exc:
                    blocked_reason = str(exc)
            cap_api = str(res_item.get("captureApiVersion") or "")
            obs_api = str(obs.get("apiVersion") or "")
            if (
                bool(res_item.get("validConfig"))
                and not is_in_progress_provisioning(res_item.get("provisioningState"))
                and live_cfg_body is not None
                and live_settled
                and res_item.get("configSha256")
                and res_item.get("configSha256") == live_cfg_sha
            ):
                ov_ui_raw = _snapshot_ui_raw(live_cfg_body, res_item.get("tags")) if res_item.get("tags") != (live_cfg_body.get("tags") or {}) else live_ui_raw
                api_changed = bool(cap_api and obs_api and cap_api != obs_api)
                overflow_cmp: JsonObject = {
                    "diffs": [],
                    "truncated": False,
                    "profile": "network-v1",
                    "status": "same",
                    "reason": (
                        f"비교 범위 내 동일 · API {cap_api} → {obs_api} 정규화 비교"
                        if api_changed else "비교 범위 내 동일"
                    ),
                    **({"apiVersionChanged": True} if api_changed else {}),
                }
            else:
                try:
                    env_sha = str(res_item.get("envelopeSha256") or "")
                    envelope = chunk_env_cache.get(env_sha) if env_sha else None
                    if envelope is None:
                        envelope = read_pack_chunk(
                            self.archive,
                            str(cat_item["packBlob"]),
                            offset=int(res_item["offset"]),
                            length=int(res_item["length"]),
                            compressed_sha256=str(res_item["compressedSha256"]),
                            envelope_sha256=env_sha,
                            expected_resource_id=str(res_item["resourceId"]),
                            expected_resource_type=kind,
                        )
                        if env_sha:
                            chunk_env_cache[env_sha] = envelope
                except BackupError as exc:
                    warnings.append(f"Backup {run_id}: {exc}")
                    continue
                overflow_cmp = compare(envelope, obs, kind, complete=True)
                try:
                    body = configuration(envelope["raw"], kind)
                except BackupError:
                    body = {}
                ov_ui_raw = _snapshot_ui_raw(body, res_item.get("tags"))
            latest_sources[rid_key] = {
                "resourceId": res_item["resourceId"],
                "apiVersion": res_item["captureApiVersion"],
                "complete": True,
                "capturedAt": res_item["capturedAt"],
                "raw": ov_ui_raw,
                "configSha256": str(res_item.get("configSha256") or ""),
                "comparison": overflow_cmp,
                "restoreSupported": not blocked_reason,
                "blockedReason": blocked_reason,
                "omittedCount": int(res_item.get("omittedCount") or 0),
                "sourceRunId": run_id,
                "sourceLabel": label,
                "sourceKind": cat_item.get("kind", "manual"),
            }

        resource_backup_summary: dict[str, JsonObject] = {}
        for overflow_cat in overflow_valid_v2_runs:
            ov_run_id = str(overflow_cat["runId"])
            ov_run_at = str(overflow_cat.get("capturedAt") or "")
            ov_verified = bool(overflow_cat.get("verified"))
            ov_status = "Captured" if ov_verified else (
                str(overflow_cat.get("status") or "Incomplete")
                if str(overflow_cat.get("status") or "") != "Captured" else "Unverified"
            )
            ov_snaps = {
                str(item["resourceId"]).lower(): item
                for item in overflow_cat.get("resources", [])
                if isinstance(item, dict) and isinstance(item.get("resourceId"), str)
            }
            ov_attempts = {
                str(item["resourceId"]).lower(): str(item.get("status") or "")
                for item in overflow_cat.get("resourceAttempts", [])
                if isinstance(item, dict) and isinstance(item.get("resourceId"), str)
            }
            for rid_key in set(ov_snaps) | set(ov_attempts):
                entry = resource_backup_summary.setdefault(rid_key, {
                    "lastSuccessAt": "",
                    "lastAttemptAt": "",
                    "lastAttemptStatus": "",
                    "lastRunStatus": "",
                    "runId": "",
                })
                if not entry["lastAttemptAt"]:
                    entry["lastAttemptAt"] = ov_run_at
                    entry["lastAttemptStatus"] = ov_attempts.get(rid_key, "Captured" if rid_key in ov_snaps else "")
                    entry["lastRunStatus"] = ov_status
                    entry["runId"] = ov_run_id
                if not entry["lastSuccessAt"] and ov_status == "Captured" and rid_key in ov_snaps:
                    entry["lastSuccessAt"] = str(ov_snaps[rid_key].get("capturedAt") or ov_run_at)

        latest_view: JsonObject = {
            "id": "latest", "kind": "latest", "label": "리소스별 최신 검증된 일반 백업",
            "capturedAt": "", "status": "VerifiedSources", "absences": [],
            "snapshots": list(latest_sources.values()), "viewOnly": True,
            "sourceTimesVary": True,
        }
        scopes = self.scope_tree(warnings)
        if self.logging_warning:
            warnings.append(f"Log Analytics: {self.logging_warning}")
        policy = self.read_policy()
        targets = self.policy_targets(resources, observations, policy)
        known_scopes = {scope["id"] for scope in scopes}
        for raw in resources.values():
            group_id = "/".join(str(raw["id"]).split("/")[:5])
            if group_id.lower() not in known_scopes:
                scopes.append({"id": group_id.lower(), "kind": "resourceGroup",
                               "name": group_id.rsplit("/", 1)[1], "detail": "Historical backup scope",
                               "parentId": f"/subscriptions/{self.config.subscription}".lower()})
                known_scopes.add(group_id.lower())
        return {
            "schemaVersion": 1, "mode": "live-lab", "observedAt": utc_now(), "startedAt": started,
            "workspace": self.public_context(), "policy": policy,
            "scopes": scopes,
            "resources": [
                {"id": raw["id"], "name": raw["name"], "type": str(raw["type"]).lower(),
                 "typeLabel": TYPE_LABELS[str(raw["type"]).lower()],
                 "inPolicy": rid in targets,
                 "groupId": "/".join(str(raw["id"]).split("/")[:5]).lower(),
                 "location": raw.get("location", ""), "tags": raw.get("tags", {}),
                 "createdAt": resource_created_at(raw) or resource_created_at((observations.get(rid) or {}).get("raw")),
                 "apiVersion": self._effective_api(str(raw["type"]).lower())}
                for rid, raw in resources.items()
            ],
            "runs": dto_runs, "current": dto_current, "warnings": warnings, "journal": journal,
            "latestView": latest_view,
            "resourceBackupSummary": resource_backup_summary,
            "catalogComplete": not has_overflow_v1,
            "activeOperations": [self.job(identifier) for identifier in active_ids],
            "activityStatus": activity_status, "totalRuns": total_run_count,
            "historyLimited": total_run_count > 30, "logSource": "Log Analytics",
        }

    def scope_tree(self, warnings: list[str]) -> list[JsonObject]:
        try:
            scopes = management_groups(self.arm, self.config.subscription)
        except BackupError as exc:
            scopes = []
            warnings.append(f"Management Group: {exc}")
        subscription = f"/subscriptions/{self.config.subscription}".lower()
        parent = scopes[-1]["id"] if scopes else None
        scopes.append({"id": subscription, "kind": "subscription",
                       "name": self.config.subscription_name, "detail": self.config.subscription,
                       "subscriptionId": self.config.subscription, "parentId": parent})
        groups = (self.arm.pages(subscription + "/resourcegroups", "2021-04-01")
                  if self.config.inventory_scope == "subscription" else [self.guard_scope()])
        for group in groups:
            identifier = str(group.get("id", "")).lower()
            if not re.fullmatch(re.escape(subscription) + r"/resourcegroups/[^/?%#\\]+", identifier):
                raise BackupError("Resource group inventory is outside the configured subscription")
            scopes.append({"id": identifier, "kind": "resourceGroup", "parentId": subscription,
                           "name": group.get("name") or group["id"].rsplit("/", 1)[1],
                           "detail": group["id"]})
        return scopes

    def state_view(self) -> StateView:
        identity = digest(encode_json({
            "schema": 7, "labId": self.config.lab_id, "scope": self.config.scope,
            "inventoryScope": self.config.read_scope,
            "workspace": self.config.workspace_guid, "restore": self.config.restore_enabled,
            "apiVersions": self.config.capture.api_versions, "archiveMode": self.config.archive_mode,
            "activityDays": self.config.activity_days,
            "credential": self.config.capture.credential, "clientId": self.config.capture.client_id,
            "excludeTypes": self.config.capture.exclude_types,
            "collections": {kind: [vars(item) for item in entries]
                            for kind, entries in self.config.capture.collections.items()},
        }))
        return StateView(self.archive, self.config.scope, identity)

    def _read_cached_view(self, view: StateView, *, direct_only: bool = False) -> JsonObject | None:
        pointer = self.archive.read_pointer(view.pointer)
        if pointer is not None:
            with self._view_cache_lock:
                cached_entry = self._view_cache
            if (
                cached_entry is not None
                and cached_entry[0] == view.key
                and cached_entry[1] == pointer[1]
            ):
                base_state = cached_entry[2]
                base_mv = base_state["materializedView"]
                created_at = str(base_mv["createdAt"])
                moment = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                age = (datetime.now(UTC) - moment).total_seconds()
                if age < 0:
                    raise InvalidStateView("State view timestamp is in the future", {view.pointer: pointer[1]})
                return {
                    **base_state,
                    "materializedView": {
                        **base_mv,
                        "expired": age > FRESH_SECONDS,
                        "requiresLiveRefresh": True,
                    },
                }
        loaded = view.read(
            direct_only=direct_only,
            prefetched_pointer=pointer,
            object_lookup=self.views.cached_by_sha,
        )
        if loaded is not None and pointer is not None:
            with self._view_cache_lock:
                self._view_cache = (view.key, pointer[1], loaded)
        return loaded

    def initial_state(self, *, fresh: bool = False) -> JsonObject:
        if self.snapshot_only:
            return self.stored_state()
        if fresh:
            return self.views.wait(self.views.request(force=True))
        view = self.state_view()
        recovery: JsonObject | None = None
        try:
            cached = self._read_cached_view(view)
        except InvalidStateView as exc:
            with self._view_cache_lock:
                self._view_cache = None
            removed = view.repair(exc)
            recovery = {"status": "Rebuilding", "deletedArtifacts": len(removed), "reason": str(exc)}
            self.views.invalidate()
            cached = None
        identifier = self.views.request()
        refresh = self.views.status(identifier, include_state=False)
        active_ops = self.active_operations()
        if cached is None:
            return {"mode": "live-lab", "statePending": True,
                    "workspace": self.public_context(), "viewRefresh": refresh,
                    "activeOperations": active_ops,
                    **({"cacheRecovery": recovery} if recovery else {})}
        return {**cached, "activeOperations": active_ops, "viewRefresh": refresh}

    def stored_state(self) -> JsonObject:
        view = self.state_view()
        collection = view.collection_status()
        active_ops = self.active_operations()
        try:
            cached = self._read_cached_view(view, direct_only=True)
        except InvalidStateView as exc:
            with self._view_cache_lock:
                self._view_cache = None
            return {"mode": "live-lab", "statePending": True,
                    "workspace": self.public_context(), "collection": collection,
                    "activeOperations": active_ops,
                    "cacheRecovery": {"status": "Invalid", "reason": str(exc)}}
        if cached is None:
            return {"mode": "live-lab", "statePending": True,
                    "workspace": self.public_context(), "collection": collection,
                    "activeOperations": active_ops}
        observed_at = str(cached.get("startedAt") or cached["observedAt"])
        observed = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
        age = (datetime.now(UTC) - observed).total_seconds()
        expired = age < 0 or age > SNAPSHOT_MAX_AGE_SECONDS
        cached["materializedView"].update({
            "expired": expired, "requiresLiveRefresh": expired or collection["status"] == "Failed",
            "maxAgeSeconds": SNAPSHOT_MAX_AGE_SECONDS,
        })
        return {**cached, "activeOperations": active_ops, "workspace": self.public_context(), "collection": collection}

    def refresh_state(self, *, force: bool = False) -> JsonObject:
        return self.views.status(self.views.request(force=force))

    def public_context(self) -> JsonObject:
        return {
            "name": self.config.workspace_name, "subscription": self.config.subscription,
            "subscriptionName": self.config.subscription_name, "resourceGroup": self.config.group,
            "tenantId": self.tenant_id,
            "scope": self.config.scope, "restoreEnabled": self.config.restore_enabled,
            "restoreScope": self.config.scope, "scopeConfirmation": self.config.confirmation,
            "inventoryScope": self.config.inventory_scope, "readScope": self.config.read_scope,
            "activityDays": self.config.activity_days,
            "collectionMode": "scheduled-collector" if self.snapshot_only else "in-process",
            "collectionIntervalSeconds": 300,
            "restoreTypes": sorted(SUPPORTED_TYPES),
            "officialSupport": CATALOG["resources"],
            "storage": self.config.capture.storage_url, "container": self.config.capture.container,
            "archiveMode": self.config.archive_mode,
            "archiveLabel": "Azure Blob" if self.config.archive_mode == "blob" else "로컬 검증 디스크",
            "privateStorageRequired": self.config.capture.require_private_storage,
            "workspaceResourceId": self.config.capture.workspace_id,
            "loggingEnabled": self.config.capture.logging_enabled and self.logging_healthy,
            "loggingConfigured": bool(self.config.workspace_guid),
            "loggingWarning": self.logging_warning,
            "foundryAgent": {
                "configured": self.config.foundry.enabled,
                "engineMode": "foundry-agent" if self.config.foundry.enabled else "adaptive-local",
                "agentName": self.config.foundry.agent_name,
                "modelDeployment": self.config.foundry.model_deployment if self.config.foundry.enabled else "",
            },
            "limitations": [
                "Only the configured subscription and reviewed resource profiles are authorized",
                "NSG/route-table configuration only; attachments and data plane are not restored",
                "Client rechecks and Blob lease do not lock Portal/other writers",
                "Local lab archive mode is explicit; it does not prove private Blob access",
            ],
        }

    def change_history(self) -> JsonObject:
        if self.snapshot_only:
            return self.snapshot_section("changeHistory")
        return self.archive_history()

    def snapshot_section(self, name: str) -> JsonObject:
        state = self.stored_state()
        section = state.get(name)
        if state.get("statePending") or not isinstance(section, dict):
            raise BackupError(f"Snapshot section {name} is not available; inspect the background collector status")
        if section.get("error"):
            raise BackupError(f"Snapshot section {name}: {section['error']}")
        return section

    def archive_history(self) -> JsonObject:
        with self.agent_memory.evolution_scope():
            return self._archive_history_impl()

    def _archive_history_impl(self) -> JsonObject:
        shared_archive = getattr(self._collect_ctx, "archive_inputs", None)
        if shared_archive is not None:
            all_names, v2_runs = shared_archive
        else:
            self.guard_scope()
            all_names = set(self.archive.names("runs", limit=10000))
            v2_runs = self.catalog.reconcile(locked=False)
        v2_ids = {str(item["runId"]) for item in v2_runs}
        legacy_ids = sorted(
            {
                name.split("/")[1]
                for name in all_names
                if re.fullmatch(r"runs/\d{8}T\d{6}Z-[a-f0-9]{12}/manifest\.json", name)
            }
            - v2_ids,
        )
        legacy_runs: list[JsonObject] = []
        for run_id in legacy_ids[-500:]:
            try:
                manifest = json_document(self.archive.get(f"runs/{run_id}/manifest.json"), "history manifest")
                if manifest.get("kind") == "safety":
                    continue
                legacy_runs.append(self.read_run(run_id, all_names))
            except BackupError as exc:
                at = datetime.strptime(run_id[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC).isoformat()
                legacy_runs.append({
                    "manifest": {"runId": run_id, "startedAt": at},
                    "verified": False,
                    "envelopes": [],
                    "error": str(exc),
                })
        result = self.catalog.build_history_records(legacy_runs=legacy_runs, run_limit=500)
        return {
            **result,
            "generatedAt": utc_now(),
            "source": self.public_context()["archiveLabel"],
            "mode": "live-lab",
        }

    def change_detail(self, before_run: str, after_run: str, resource_id: str) -> JsonObject:
        with self.agent_memory.evolution_scope():
            if not self.snapshot_only:
                self.guard_scope()
            self.config.read_resource(resource_id)
            before = self.read_run_resource(before_run, resource_id) if before_run else None
            after = self.read_run_resource(after_run, resource_id)
            return history_detail(before, after, resource_id)

    def agent_status(self) -> JsonObject:
        return self.agent_orchestrator.status_summary()

    def bundle_graph(self, run_id: str) -> JsonObject:
        from armbackup.bundle_console import BundleConsole

        with self.agent_memory.evolution_scope():
            return BundleConsole(self).graph(run_id)

    def bundle_inventory(self) -> JsonObject:
        if self.snapshot_only:
            return self.snapshot_section("relations")
        return self.live_bundle_inventory()

    def live_bundle_inventory(self) -> JsonObject:
        from armbackup.bundle_console import BundleConsole

        with self.agent_memory.evolution_scope():
            graph = BundleConsole(self).inventory_graph()
        for node in graph["nodes"]:
            node.pop("body", None)
        return graph

    def bundle_analyze(self, payload: JsonObject) -> JsonObject:
        from armbackup.bundle_console import BundleConsole

        with self.agent_memory.evolution_scope():
            return BundleConsole(self).analyze(payload)

    def bundle_review(self, payload: JsonObject) -> JsonObject:
        from armbackup.bundle_console import BundleConsole

        with self.agent_memory.evolution_scope():
            return BundleConsole(self).prepare(payload)

    def pending_recoveries(self) -> JsonObject:
        from armbackup.bundle_console import BundleConsole

        return RecoveryDesk(BundleConsole(self)).pending()

    def review_recovery(self, payload: JsonObject) -> JsonObject:
        from armbackup.bundle_console import BundleConsole

        with self.agent_memory.evolution_scope():
            return RecoveryDesk(BundleConsole(self)).review(payload)

    def keep_recovery(self, payload: JsonObject) -> JsonObject:
        from armbackup.bundle_console import BundleConsole

        return RecoveryDesk(BundleConsole(self)).keep(payload)

    def restore_targets(self, subscription_id: str = "", *, include_networks: bool = False) -> JsonObject:
        from armbackup.bundle_console import BundleConsole

        with self.agent_memory.evolution_scope():
            return BundleConsole(self).targets(subscription_id, include_networks=include_networks)

    def bundle_backup(self, job: JsonObject, payload: JsonObject) -> JsonObject:
        from armbackup.bundle_console import BundleConsole

        with self.agent_memory.evolution_scope():
            return BundleConsole(self).backup(job, payload)

    def bundle_restore(self, job: JsonObject, payload: JsonObject) -> JsonObject:
        from armbackup.bundle_console import BundleConsole

        with self.agent_memory.evolution_scope():
            return BundleConsole(self).restore(job, payload)

    def events(self, run_id: str, correlation_id: str, ticket: str = "") -> ScopedEvents:
        return ScopedEvents(self.events_factory(run_id), self.config.scope, correlation_id, ticket)

    def backup(self, job: JsonObject, payload: JsonObject) -> JsonObject:
        with self.agent_memory.evolution_scope():
            return self._backup_impl(job, payload)

    def _backup_impl(self, job: JsonObject, payload: JsonObject) -> JsonObject:
        keys(payload, {"label", "policy"}, "backup request")
        label = payload.get("label", "")
        if not isinstance(label, str) or len(label) > 120:
            raise BackupError("Backup label must be at most 120 characters")
        if "policy" in payload:
            job.update({"savePolicy": True, "phase": "saving-policy"})
            policy = self.save_policy(job, {"policy": payload["policy"]})["policy"]
            job.update({"policySaved": True, "savedPolicy": policy, "phase": "preparing-backup"})
        else:
            policy = self.read_policy()
        official = self.config.inventory_scope != "lab"
        if official and not set(policy["types"]) <= OFFICIAL_TYPES:
            raise BackupError("The saved policy contains legacy types; explicitly select and save official supported types first")
        inventory = self.inventory()
        chosen = [raw for raw in inventory if self.selected(raw, policy)]
        if official:
            chosen = [raw for raw in chosen if str(raw["type"]).lower() in OFFICIAL_TYPES]
        job["selectionSummary"] = {
            "inventoryCount": len(inventory),
            "matchedRootCount": len(chosen),
            "selectedCount": len(chosen),
            "scopeCount": len(policy["scopeIds"]),
            "typeCount": len(policy["types"]),
            "tagCount": len(policy["tags"]),
            "types": list(policy["types"]),
        }
        if not chosen:
            raise BackupError("No current workloads match the saved target policy; no empty backup was created")
        root_ids_initial = [str(raw["id"]) for raw in chosen]
        job["backupResourceIds"] = list(root_ids_initial)
        pre_capture_failures: list[JsonObject] = []
        skipped_related_ids: set[str] = set()
        required_roots = {str(raw["id"]).lower() for raw in chosen}
        if official:
            by_id = {raw["id"].lower(): raw for raw in inventory}
            capture_items: list[JsonObject] = []
            identifiers: set[str] = set()
            valid_root_ids: set[str] = set()
            first_failed_detail: JsonObject | None = None
            for raw in list(chosen):
                profile = next((entry for entry in CATALOG["resources"] if entry["type"] == raw["type"].lower()), None)
                if profile is None:
                    continue
                resource = self.config.read_resource(raw["id"])
                expected_profile_api = (
                    self._runtime_api_overrides.get(resource.type)
                    or active_learned_api_versions().get(resource.type)
                    or profile["apiVersion"]
                )
                if self._effective_api(resource.type) != expected_profile_api:
                    err_msg = "Configured capture API differs from the official support profile"
                    pre_capture_failures.append({"id": resource.id, "error": err_msg})
                    if first_failed_detail is None:
                        first_failed_detail = {
                            "resourceId": resource.id,
                            "name": resource.id.rsplit("/", 1)[-1],
                            "resourceType": resource.type,
                            "reason": err_msg,
                        }
                    continue
                observed = self.observe(resource, self._effective_api(resource.type))
                if observed["status"] != "present":
                    obs_reason = str(observed.get("code") or observed.get("status") or "unconfirmed")
                    err_msg = f"Official backup source cannot be confirmed: {resource.id} ({obs_reason})"
                    pre_capture_failures.append({"id": resource.id, "error": err_msg})
                    if first_failed_detail is None:
                        first_failed_detail = {
                            "resourceId": resource.id,
                            "name": resource.id.rsplit("/", 1)[-1],
                            "resourceType": resource.type,
                            "status": str(observed.get("status", "")),
                            "reason": obs_reason,
                        }
                    continue
                # Backup stores the raw ARM response; whether it can be restored is judged separately.
                try:
                    verify_backup_source(observed["raw"])
                except BackupError as exc:
                    raw_props = observed["raw"].get("properties")
                    prov = str(raw_props.get("provisioningState") if isinstance(raw_props, dict) else "" or "Unknown")
                    res_name = str(observed["raw"].get("name") or resource.id.rsplit("/", 1)[-1])
                    err_msg = f"{exc} ({res_name}: provisioningState={prov})"
                    pre_capture_failures.append({"id": resource.id, "error": err_msg})
                    if first_failed_detail is None:
                        first_failed_detail = {
                            "resourceId": resource.id,
                            "name": res_name,
                            "resourceType": resource.type,
                            "provisioningState": prov,
                            "reason": str(exc),
                        }
                    continue
                if resource.id.lower() not in identifiers:
                    identifiers.add(resource.id.lower())
                    capture_items.append(raw)
                valid_root_ids.add(resource.id.lower())
                for child in inventory:
                    if (str(child["type"]).lower() in profile["containedTypes"]
                            and child["id"].lower().startswith(raw["id"].lower() + "/")
                            and child["id"].lower() not in identifiers):
                        identifiers.add(child["id"].lower())
                        capture_items.append(child)
                own_sub_prefix = f"/subscriptions/{self.config.subscription.lower()}/"
                parent_name = str(raw.get("name") or resource.id.rsplit("/", 1)[-1])
                for reference in references(observed["raw"]):
                    if not str(reference["id"]).lower().startswith(own_sub_prefix):
                        continue
                    if related_kind(reference["id"]) not in profile["relatedTypes"]:
                        continue
                    key = str(reference["id"]).lower()
                    if key in identifiers or key in skipped_related_ids:
                        continue
                    related = by_id.get(key)
                    if related is None:
                        try:
                            dependency = self.config.read_resource(reference["id"])
                        except BackupError as exc:
                            dep_name = str(reference["id"]).rsplit("/", 1)[-1]
                            skipped_related_ids.add(key)
                            pre_capture_failures.append({
                                "id": str(reference["id"]),
                                "error": f"{exc} (referenced by {parent_name}: {dep_name})",
                            })
                            continue
                        current = self.observe(dependency, self._effective_api(dependency.type))
                        if current["status"] != "present":
                            dep_reason = str(current.get("code") or current.get("status") or "unconfirmed")
                            skipped_related_ids.add(key)
                            pre_capture_failures.append({
                                "id": dependency.id,
                                "error": f"Required related resource cannot be confirmed: {dependency.id} "
                                         f"({dep_reason}, referenced by {parent_name})",
                            })
                            continue
                        related = current["raw"]
                    identifiers.add(key)
                    capture_items.append(related)
            if not valid_root_ids:
                if first_failed_detail is not None:
                    job["failedResource"] = first_failed_detail
                if pre_capture_failures:
                    job["captureFailures"] = pre_capture_failures[:25]
                    raise BackupError(str(pre_capture_failures[0]["error"]))
                raise BackupError("No current workloads match the saved target policy; no empty backup was created")
            inventory = capture_items
            required_roots = valid_root_ids
            selected = [self.config.read_resource(raw["id"]) for raw in capture_items]
        else:
            selected = [self.config.read_resource(raw["id"]) for raw in chosen]
        job["selectionSummary"]["selectedCount"] = len(selected)
        if not selected:
            raise BackupError("No current workloads match the saved target policy; no empty backup was created")
        job["backupResourceIds"] = list(dict.fromkeys([*root_ids_initial, *(resource.id for resource in selected)]))
        run_id = new_run_id()
        events = self.events(run_id, job["id"])
        job.update({"phase": "discovery", "runId": run_id})
        discovery_config = replace(self.config.capture, resource_groups=(
            () if self.config.inventory_scope == "subscription" else self.config.capture.resource_groups))
        arg, failures = discover(self.arm, discovery_config, [self.config.subscription], events)
        if failures:
            job["discoveryFailures"] = failures[:20]
        rest_ids = {r.id.lower() for r in selected}
        arg_ids = {r.id.lower() for r in arg} if not failures else rest_ids
        selection: JsonObject = {
            **policy,
            "argCount": len(arg),
            "restSelectedCount": len(selected),
            "argLagResourceIds": sorted(rest_ids - arg_ids),
            "scope": self.config.read_scope,
            **({"argDiscoveryDegraded": True} if failures else {}),
        }
        job["phase"] = "capturing"
        merged_capture_apis = {
            **PROFILE_APIS,
            **self.config.capture.api_versions,
            **active_learned_api_versions(),
            **self._runtime_api_overrides,
        }
        capture_config = replace(self.config.capture,
                                 resource_groups=tuple(sorted({resource.group.lower() for resource in selected})),
                                 api_versions=merged_capture_apis)
        with learned_evolution_scope(api_versions=self._runtime_api_overrides):
            manifest = Backup(
                capture_config, self.arm, self.archive, events,
                catalog=self.catalog,
                inventory_scope=self.config.inventory_scope,
                lab_id=self.config.lab_id,
            ).run(
                run_id, inventory=selected, inventory_source="ARM allowed-scope list reconciled with ARG",
                selection=selection,
                resource_metadata={str(raw["id"]).lower(): {"tags": raw.get("tags", {}),
                                                          "ownershipParent": raw.get("ownershipParent", "")}
                                   for raw in inventory if raw["id"].lower() in {resource.id.lower() for resource in selected}},
                verify_capture=(
                    (lambda env, cids: verify_official_capture(env, cids, skipped_related_ids=skipped_related_ids))
                    if official else None
                ),
                kind="scheduled" if job.get("scheduled") else None,
                label=label,
                allow_partial=True,
                required_any_ids=required_roots,
                extra_failures=pre_capture_failures,
            )
        cap_failures = list(manifest.get("captureFailures") or [])
        disc_failures = list(manifest.get("discoveryFailures") or [])
        if cap_failures:
            job["captureFailures"] = cap_failures[:25]
        if disc_failures:
            job["discoveryFailures"] = disc_failures[:20]
        job["captureSummary"] = {
            "discoveredCount": int(manifest.get("discoveredCount", len(selected))),
            "capturedCount": int(manifest.get("capturedCount", 0)),
            "failedCount": len(cap_failures),
        }
        if manifest["status"] != "Captured":
            sample = ""
            if cap_failures:
                first_f = cap_failures[0]
                fname = str(first_f.get("id", "")).rsplit("/", 1)[-1] or "resource"
                sample = f" ({len(cap_failures)} failed; first: {fname} — {first_f.get('error', '')})"
            raise BackupError(f"Backup is incomplete; no verified completion marker was produced{sample}")
        return {
            "runId": run_id,
            "status": "Captured",
            "partial": bool(cap_failures),
            "capturedCount": manifest["capturedCount"],
            "failedCount": len(cap_failures),
            "captureFailures": cap_failures[:25],
            "argLagCount": len(selection["argLagResourceIds"]),
            "label": label,
        }

    def save_policy(self, job: JsonObject, payload: JsonObject) -> JsonObject:
        keys(payload, {"policy"}, "policy request")
        policy = self.validate_policy(payload.get("policy"))
        if self.config.inventory_scope != "lab" and not set(policy["types"]) <= OFFICIAL_TYPES:
            raise BackupError("Only official Application Gateway, Load Balancer, Front Door, Route Table and NSG types may be selected; replace the legacy policy explicitly")
        with self.archive.guard("capture"):
            self.guard_scope()
            previous = self.policy_record()
            revision = (previous.get("revision", 0) if previous else 0) + 1
            events = self.events(job["id"], job["id"])
            events.emit("console_policy_saved", status="Succeeded",
                        resource_id=self.config.scope, policySha256=digest(encode_json(policy)))
            events.flush()
            self.archive.put(f"console/policies/{new_run_id()}.json",
                             encode_json({"policy": policy, "revision": revision,
                                          "savedAt": utc_now(), "operationId": job["id"]}))
        return {"status": "Succeeded", "policy": policy}

    def admin_status(self) -> JsonObject:
        storage: JsonObject = {
            "account": self.config.capture.storage_url,
            "container": self.config.capture.container,
            "archive": self.config.archive_mode,
        }
        if self.config.archive_mode == "local" and self.config.local_archive is not None:
            storage["path"] = str(self.config.local_archive)
        active_ids = {op["id"] for op in self.active_operations()}
        proc_list = self.procedure_store.list_procedures()
        return {
            "schedule": schedule_status(self.archive, datetime.now(UTC)),
            "runnerActive": self.scheduler_active,
            "storage": storage,
            "storageManagement": self.storage_manager.overview(active_job_ids=active_ids),
            "proceduresSummary": {
                "totalCount": len(proc_list),
                "customizedCount": sum(1 for p in proc_list if p.get("customized")),
                "aiEvolvedCount": sum(1 for p in proc_list if p.get("source") == "ai-evolved"),
                "operatorEditedCount": sum(1 for p in proc_list if p.get("source") == "operator"),
                "recentExecutionCount": len(self.feedback_store.list_recent_executions(limit=10)),
            },
            "purge": {"confirmGroup": self.config.confirmation, "phrase": PURGE_PHRASE},
        }

    def procedures_overview(self) -> JsonObject:
        return {
            "observedAt": utc_now(),
            "procedures": self.procedure_store.list_procedures(),
            "recentExecutions": self.feedback_store.list_recent_executions(limit=20),
        }

    def procedure_detail(self, slug_or_type: str) -> JsonObject:
        if not isinstance(slug_or_type, str) or not slug_or_type.strip():
            raise BackupError("절차 문서 식별자(slug 또는 resourceType)가 필요합니다.")
        return self.procedure_store.get_procedure_detail(slug_or_type)

    def validate_procedure_markdown(self, payload: JsonObject) -> JsonObject:
        keys(payload, {"markdown"}, "procedure validate")
        md = payload.get("markdown")
        if not isinstance(md, str):
            raise BackupError("markdown 문자열이 필요합니다.")
        return self.procedure_store.validate_markdown(md)

    def save_procedure_markdown(self, payload: JsonObject) -> JsonObject:
        keys(payload, {"slug", "markdown", "summary"}, "procedure save")
        self.guard_scope()
        slug = payload.get("slug")
        md = payload.get("markdown")
        summary = payload.get("summary", "운영자가 절차 Runbook을 수정했습니다.")
        if not isinstance(slug, str) or not slug.strip() or not isinstance(md, str):
            raise BackupError("slug 및 markdown 문자열이 필요합니다.")
        if not isinstance(summary, str):
            raise BackupError("summary는 문자열이어야 합니다.")
        detail = self.procedure_store.save_operator_markdown(slug, md, summary=summary.strip() or "운영자 수정")
        op_id = str(uuid.uuid4())
        events = self.events(op_id, op_id)
        events.emit(
            "procedure_runbook_saved",
            status="Succeeded",
            resource_id=self.config.scope,
            procedureSlug=str(detail["slug"]),
            revision=int(detail["revision"]),
        )
        events.flush()
        return detail

    def rollback_procedure_markdown(self, payload: JsonObject) -> JsonObject:
        keys(payload, {"slug", "historyBlob", "resetToSeed"}, "procedure rollback")
        self.guard_scope()
        slug = payload.get("slug")
        hist_blob = payload.get("historyBlob", "")
        reset_seed = bool(payload.get("resetToSeed", False))
        if not isinstance(slug, str) or not slug.strip() or not isinstance(hist_blob, str):
            raise BackupError("유효한 slug가 필요합니다.")
        detail = self.procedure_store.rollback_procedure(
            slug,
            target_history_blob=hist_blob,
            reset_to_seed=reset_seed,
        )
        op_id = str(uuid.uuid4())
        events = self.events(op_id, op_id)
        events.emit(
            "procedure_runbook_rolled_back",
            status="Succeeded",
            resource_id=self.config.scope,
            procedureSlug=str(detail["slug"]),
            revision=int(detail["revision"]),
        )
        events.flush()
        return detail

    def feedback_execution_detail(self, job_id_or_blob: str) -> JsonObject:
        if not isinstance(job_id_or_blob, str) or not job_id_or_blob.strip():
            raise BackupError("조회할 실행 작업 ID가 필요합니다.")
        try:
            return self.feedback_store.get_execution_detail(job_id_or_blob)
        except ValueError as exc:
            raise BackupError(str(exc)) from exc

    def storage_explorer(self, prefix: str = "") -> JsonObject:
        listing = self.archive.explore(prefix)
        blobs = listing["blobs"]
        is_blob = self.config.archive_mode == "blob"
        account_url = self.config.capture.storage_url if is_blob else ""
        account_name = (
            account_url.split("//", 1)[1].split(".", 1)[0]
            if is_blob and "//" in account_url else account_url
        )
        return {
            "observedAt": utc_now(),
            "archiveMode": self.config.archive_mode,
            "accountUrl": account_url,
            "accountName": account_name,
            "container": self.config.capture.container if is_blob else "",
            "localPath": (
                str(self.config.local_archive)
                if not is_blob and self.config.local_archive is not None else ""
            ),
            "configuredPrefix": self.config.capture.prefix if is_blob else "",
            "prefix": listing["prefix"],
            "blobCount": len(blobs),
            "totalBytes": sum(int(item["size"]) for item in blobs),
            "truncated": listing["truncated"],
            "scanLimit": listing["scanLimit"],
            "blobs": blobs,
        }

    def save_schedule(self, payload: JsonObject) -> JsonObject:
        schedule = validate_schedule(payload)
        self.guard_scope()
        operation_id = str(uuid.uuid4())
        events = self.events(operation_id, operation_id)
        events.emit("console_schedule_saved", status="Succeeded", resource_id=self.config.scope,
                    scheduleSha256=digest(encode_json(schedule)))
        events.flush()
        write_schedule(self.archive, schedule, operation_id)
        return self.admin_status()

    def save_retention(self, payload: JsonObject) -> JsonObject:
        policy = validate_retention_policy(payload)
        self.guard_scope()
        operation_id = str(uuid.uuid4())
        events = self.events(operation_id, operation_id)
        events.emit("console_retention_saved", status="Succeeded", resource_id=self.config.scope,
                    retentionSha256=digest(encode_json(policy)))
        events.flush()
        self.storage_manager.save_policy(policy, operation_id)
        return self.admin_status()

    def preview_maintenance(self, payload: JsonObject) -> JsonObject:
        keys(payload, {"scope"}, "maintenance preview")
        scope = str(payload.get("scope") or "all")
        active_ids = {op["id"] for op in self.active_operations()}
        return self.storage_manager.maintain(
            scope=scope, dry_run=True, active_job_ids=active_ids,
        )

    def preview_migration(self, payload: JsonObject) -> JsonObject:
        keys(payload, {"pruneLegacy"}, "migration preview")
        prune_legacy = payload.get("pruneLegacy", True)
        if type(prune_legacy) is not bool:
            raise BackupError("pruneLegacy must be boolean")
        return self.storage_manager.migration.run(dry_run=True, prune_legacy=prune_legacy)

    def set_backup_pin(self, payload: JsonObject) -> JsonObject:
        keys(payload, {"runId", "pinned"}, "backup pin")
        run_id = payload.get("runId")
        pinned = payload.get("pinned")
        if not isinstance(run_id, str) or type(pinned) is not bool:
            raise BackupError("runId (string) and pinned (boolean) are required")
        self.guard_scope()
        with self.archive.guard("capture"):
            return self.storage_manager.backups.set_pin(run_id, pinned)

    def run_maintenance_job(self, job: JsonObject, payload: JsonObject) -> JsonObject:
        keys(payload, {"scope"}, "storage maintenance")
        scope = str(payload.get("scope") or "all")
        self.guard_scope()
        job["phase"] = "maintaining-storage"
        events = self.events(job["id"], job["id"])
        active_ids = {op["id"] for op in self.active_operations()} | {job["id"]}
        outcome = self.storage_manager.maintain(
            scope=scope,
            dry_run=False,
            active_job_ids=active_ids,
            events=events,
            scope_resource_id=self.config.scope,
        )
        return outcome

    def run_migration_job(self, job: JsonObject, payload: JsonObject) -> JsonObject:
        keys(payload, {"pruneLegacy"}, "storage migration")
        prune_legacy = payload.get("pruneLegacy", True)
        if type(prune_legacy) is not bool:
            raise BackupError("pruneLegacy must be boolean")
        self.guard_scope()
        job["phase"] = "migrating-format"
        events = self.events(job["id"], job["id"])
        outcome = self.storage_manager.migration.run(dry_run=False, prune_legacy=prune_legacy)
        events.emit(
            "storage_format_migrated",
            status="Succeeded",
            resource_id=self.config.scope,
            migratedCount=int(outcome.get("migratedCount", 0)),
            legacyBlobsRemoved=int(outcome.get("legacyBlobsRemoved", 0)),
        )
        events.flush()
        return outcome

    def run_scheduled_maintenance(self, now: datetime | None = None) -> JsonObject | None:
        policy_rec = self.storage_manager.read_policy()
        if not policy_rec["policy"].get("enabled", True):
            return None
        op_id = new_run_id()
        events = self.events(op_id, op_id)
        active_ids = {op["id"] for op in self.active_operations()}
        return self.storage_manager.maintain(
            scope="all",
            dry_run=False,
            now=now,
            active_job_ids=active_ids,
            events=events,
            scope_resource_id=self.config.scope,
        )

    def purge(self, job: JsonObject, payload: JsonObject) -> JsonObject:
        keys(payload, {"confirmGroup", "confirmPhrase"}, "backup purge")
        if payload.get("confirmGroup") != self.config.confirmation or payload.get("confirmPhrase") != PURGE_PHRASE:
            raise BackupError("Purge confirmation does not match; nothing was deleted")
        with self.archive.guard("capture"):
            self.guard_scope()
            events = self.events(job["id"], job["id"])
            events.emit("console_backups_purge_started", status="PendingApproval", resource_id=self.config.scope)
            events.flush()
            job["phase"] = "purging"
            deleted: dict[str, int] = {}
            try:
                for prefix in PURGE_PREFIXES:
                    deleted[prefix] = self.archive.purge(prefix)
                with self.catalog._mem_lock:
                    self.catalog._month_cache.clear()
            finally:
                job["deleted"] = dict(deleted)
            events.emit("console_backups_purged", status="Succeeded", resource_id=self.config.scope,
                        deleted=sum(deleted.values()))
            events.flush()
        job["phase"] = "rebuilding-view"
        try:
            self.views.wait(self.views.request(force=True))
        except (BackupError, AzureError, OSError, ValueError):
            job["warning"] = "Backups were deleted; the status view will be rebuilt by the next collection."
        return {"status": "Succeeded", "deleted": deleted, "deletedTotal": sum(deleted.values())}

    def assert_restorable(self, observed: JsonObject, *, may_be_missing: bool = True) -> None:
        status = observed.get("status")
        if status == "missing" and observed.get("confirmed") is True and may_be_missing:
            return
        if status != "present":
            raise BackupError("Current state is unconfirmed; restore is blocked")
        raw = object_value(observed.get("raw"), "current resource")
        if is_in_progress_provisioning(raw.get("properties", {}).get("provisioningState")):
            raise BackupError("Resource is still provisioning; wait and regenerate the plan")
        if self.config.inventory_scope == "lab" and raw.get("tags", {}).get("armbackupWorkload") != "true":
            raise BackupError("Restore is restricted to explicitly marked lab workloads")
        if self.config.inventory_scope == "lab" and any(
                raw.get("properties", {}).get(field) for field in ("networkInterfaces", "subnets", "flowLogs")):
            raise BackupError("Attached resources are not eligible for isolated lab restore")

    def prepare(self, payload: JsonObject) -> JsonObject:
        if not self.config.restore_enabled:
            raise BackupError("Restore is disabled in this console configuration")
        self.guard_scope()
        keys(payload, {"resourceId", "runId", "mode", "targetName", "ticket", "reason"}, "restore review")
        source = self.config.resource(payload.get("resourceId", ""))
        target_type(source.id)
        run_id, mode = payload.get("runId"), payload.get("mode")
        if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id) or mode not in {"create", "update"}:
            raise BackupError("Select a verified backup and an explicit create/update mode")
        for field, low, high in (("ticket", 3, 80), ("reason", 5, 500)):
            value = payload.get(field)
            if not isinstance(value, str) or not low <= len(value.strip()) <= high:
                raise BackupError(f"Restore {field} is required ({low}..{high} characters)")
        target_name = payload.get("targetName", "")
        if mode == "create":
            if not isinstance(target_name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}", target_name):
                raise BackupError("New target name must be 1..63 safe characters")
            target_id = source.id.rsplit("/", 1)[0] + "/" + target_name
        else:
            target_id = source.id
        target = self.config.resource(target_id)
        snapshot = load_snapshot(self.archive, run_id, source.id)
        if snapshot.get("raw", {}).get("properties", {}).get("provisioningState") not in {None, "Succeeded"}:
            raise BackupError("Backup captured an in-progress or failed resource; use a stable verified snapshot")
        api = snapshot.get("captureApiVersion")
        if not isinstance(api, str) or api != self.config.capture.api_versions[source.type]:
            raise BackupError("Snapshot API differs from the reviewed live API profile")
        observed_source = self.observe(source, api)
        self.assert_restorable(observed_source)
        observed_target = observed_source if target.id.lower() == source.id.lower() else self.observe(target, api)
        if mode == "create" and observed_target.get("status") != "missing":
            raise BackupError("Create-only target already exists or is unconfirmed")
        if mode == "update":
            self.assert_restorable(observed_target, may_be_missing=False)
        arm_plan = build_plan(snapshot, target.id, api)
        preview_result = compare({**snapshot, "resourceId": target.id}, observed_target,
                                 source.type, complete=True)
        identifier = str(uuid.uuid4())
        now = datetime.now(UTC)
        expires = (now + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
        plan: JsonObject = {
            "id": identifier, "schemaVersion": 1, "scope": self.config.scope,
            "sourceRunId": run_id, "mode": mode, "ticket": payload["ticket"].strip(),
            "reason": payload["reason"].strip(), "createdAt": utc_now(), "expiresAt": expires,
            "expectedTargetFingerprint": observed_target.get("fingerprint"),
            "expectedSourceFingerprint": observed_source.get("fingerprint"),
            "targetWasPresent": observed_target["status"] == "present",
            "sourceWasPresent": observed_source["status"] == "present",
            "noChange": mode == "update" and preview_result["status"] == "same",
            "armPlan": arm_plan,
            "limitations": [
                "Reviewed NSG/route-table settings within the configured subscription",
                "Whole reviewed settings are replaced; absent rules/routes may be removed",
                "Attachments, RBAC, diagnostics, secrets and data plane are not restored",
                "Blob lease coordinates this tool only; external-writer race remains",
            ],
        }
        sha = digest(encode_json(plan))
        events = self.events(identifier, identifier, plan["ticket"])
        with self.archive.guard("capture"):
            events.emit("restore_plan_reviewed", resource_id=target.id, status="PendingApproval",
                        planSha256=sha, sourceRunId=run_id, mode=mode)
            events.flush()
            self.archive.put(f"console/plans/{identifier}.json", encode_json(plan))
        return {"id": identifier, "approvalSha256": sha, "mode": mode,
                "targetResourceId": target.id, "sourceResourceId": source.id,
                "sourceRunId": run_id, "expiresAt": expires, "ticket": plan["ticket"],
                "reason": plan["reason"], "comparison": preview_result,
                "noChange": plan["noChange"], "limitations": plan["limitations"],
                "desiredSettings": arm_plan["body"], "targetWasPresent": plan["targetWasPresent"]}

    def safety_backup(self, plan: JsonObject, job: JsonObject, events: Events) -> str:
        run_id = new_run_id()
        manifest: JsonObject = {
            "schemaVersion": 1, "runId": run_id, "startedAt": utc_now(),
            "status": "Captured", "kind": "safety", "sourcePlanId": plan["id"],
            "sourceRunId": plan["sourceRunId"], "resources": [], "absences": [],
            "inventorySource": "ARM GET immediately before restore", "scope": self.config.scope,
            "label": f"Pre-restore safety · {plan['ticket']}",
            "selection": {"scope": self.config.scope}, "captureFailures": [],
        }
        capture = Backup(
            self.config.capture, self.arm, self.archive, events,
            catalog=self.catalog,
            inventory_scope=self.config.inventory_scope,
            lab_id=self.config.lab_id,
        )
        identifiers = list(dict.fromkeys([plan["armPlan"]["sourceResourceId"],
                                         plan["armPlan"]["targetResourceId"]]))
        envelopes: list[JsonObject] = []
        for identifier in identifiers:
            resource = self.config.resource(identifier)
            observed = self.observe(resource, plan["armPlan"]["apiVersion"])
            self.assert_restorable(observed)
            expected = (plan["expectedTargetFingerprint"]
                        if identifier.lower() == plan["armPlan"]["targetResourceId"].lower()
                        else plan["expectedSourceFingerprint"])
            if observed.get("fingerprint") != expected:
                raise BackupError("Current resource changed after review; no restore was applied")
            if observed["status"] == "present":
                entry, envelope, content = capture.capture_envelope(resource, plan["armPlan"]["apiVersion"])
                events.emit("resource_captured", resource_id=resource.id, status="Succeeded",
                            bytes=len(content), apiVersion=plan["armPlan"]["apiVersion"])
                if digest(encode_json(envelope["raw"])) != expected:
                    raise BackupError("Current configuration changed while capturing safety backup; restore blocked")
                manifest["resources"].append(entry)
                envelopes.append(envelope)
            else:
                manifest["absences"].append({"resourceId": identifier, "observedAt": observed["observedAt"],
                                             "status": "ConfirmedAbsent", "source": "ARM GET"})
        manifest.update({"finishedAt": utc_now(), "capturedCount": len(manifest["resources"]),
                         "discoveredCount": len(identifiers)})
        events.emit("pre_restore_backup_completed", resource_id=plan["armPlan"]["targetResourceId"],
                    status="Succeeded", safetyRunId=run_id, planId=plan["id"],
                    captured=len(manifest["resources"]), absences=len(manifest["absences"]))
        events.flush()
        ingestion = (
            "Degraded" if getattr(events, "degraded", False)
            else ("Accepted" if self.config.capture.logging_enabled else "Disabled")
        )
        chunk_summaries = {
            str(env["resourceId"]).lower(): summarize_envelope_for_catalog(
                env, inventory_scope=self.config.inventory_scope, lab_id=self.config.lab_id,
            )
            for env in envelopes
        }
        pack_name, pack_bytes, _ = build_pack(
            run_id,
            manifest,
            envelopes,
            complete={"completedAt": utc_now(), "logsIngestion": ingestion, "kind": "safety"},
            chunk_summaries=chunk_summaries,
        )
        self.archive.put(pack_name, pack_bytes)
        self.catalog.record_pack(pack_name, pack_bytes, locked=True)
        if not self.read_run(run_id)["verified"]:
            raise BackupError("Safety snapshot could not be read back with matching integrity")
        job["safetyRunId"] = run_id
        return run_id

    def restore(self, job: JsonObject, payload: JsonObject) -> JsonObject:
        keys(payload, {"planId", "approvalSha256", "confirmTarget"}, "restore execution")
        identifier = payload.get("planId")
        if not isinstance(identifier, str) or not IDENTIFIER.fullmatch(identifier):
            raise BackupError("Invalid reviewed plan ID")
        plan = json_document(self.archive.get(f"console/plans/{identifier}.json"), "reviewed plan")
        sha = digest(encode_json(plan))
        if payload.get("approvalSha256") != sha or plan.get("scope") != self.config.scope:
            raise BackupError("Restore approval hash or allowed scope mismatch")
        expires = datetime.fromisoformat(plan["expiresAt"].replace("Z", "+00:00"))
        if expires <= datetime.now(UTC):
            raise BackupError("Restore review expired; regenerate the plan")
        arm_plan = object_value(plan.get("armPlan"), "ARM restore plan")
        target = self.config.resource(arm_plan["targetResourceId"])
        if arm_plan.get("apiVersion") != self.config.capture.api_versions[target.type]:
            raise BackupError("Configured API changed after review; regenerate the restore plan")
        if payload.get("confirmTarget") != target.id.rsplit("/", 1)[1]:
            raise BackupError("Type the exact target resource name to confirm")
        if not self.config.restore_enabled:
            raise BackupError("Restore is disabled")
        if plan.get("noChange") is True:
            raise BackupError("No reviewed configuration changes; refusing an unnecessary update")
        mode: Literal["create", "update"] = plan["mode"]
        if mode not in {"create", "update"}:
            raise BackupError("Invalid stored restore mode")
        events = self.events(job["id"], job["id"], plan["ticket"])
        with self.archive.guard("capture"):
            self.guard_scope()
            claim = f"console/claims/{identifier}.json"
            if self.archive.names(claim):
                raise BackupError("This plan has already been submitted; inspect its operation before retrying")
            self.archive.put(claim, encode_json({"operationId": job["id"], "claimedAt": utc_now()}))
            target_name_short = target.id.rsplit("/", 1)[1]
            steps: list[JsonObject] = [{
                "resourceId": target.id,
                "name": target_name_short,
                "resourceType": target.type,
                "mode": mode,
                "status": "pending",
            }]
            job.update({
                "phase": "safety-backup",
                "operationMode": mode,
                "ticket": plan["ticket"],
                "targetResourceId": target.id,
                "currentResourceName": target_name_short,
                "plannedResources": [target.id],
                "appliedResources": [],
                "verifiedResources": [],
                "totalCount": 1,
                "completedCount": 0,
                "steps": deepcopy(steps),
                "planId": identifier,
                "sourceRunId": plan["sourceRunId"],
            })
            safety_id = self.safety_backup(plan, job, events)
            steps[0]["status"] = "applying"
            job.update({"phase": "applying", "currentStepIndex": 1, "steps": deepcopy(steps)})

            def before_write() -> None:
                self.archive.assert_lock()
                self.guard_scope()
                if expires <= datetime.now(UTC):
                    raise BackupError("Review expired before write; safety backup was retained, no restore applied")
                job["writeAttempted"] = True

            try:
                outcome = apply_plan(
                    arm_plan, digest(encode_json(arm_plan)), self.arm, events, mode=mode,
                    expected_current_sha256=plan["expectedTargetFingerprint"],
                    before_write=before_write,
                )
            except Exception:
                steps[0]["status"] = "failed"
                job["steps"] = deepcopy(steps)
                raise
            steps[0]["status"] = "verifying"
            job.update({
                "phase": "verification",
                "appliedResources": [target.id],
                "completedCount": 1,
                "steps": deepcopy(steps),
            })
            observed = self.observe(target, arm_plan["apiVersion"])
            self.assert_restorable(observed, may_be_missing=False)
            result = compare(
                {"raw": arm_plan["body"], "captureApiVersion": arm_plan["apiVersion"]},
                observed, target.type, complete=True,
            )
            if result["status"] != "same":
                steps[0]["status"] = "failed"
                job["steps"] = deepcopy(steps)
                raise BackupError("Requested subset was applied but full reviewed configuration differs; inspect safety backup")
            steps[0]["status"] = "succeeded"
            job.update({"verifiedResources": [target.id], "steps": deepcopy(steps)})
            events.emit("console_restore_completed", resource_id=target.id, status="Succeeded",
                        safetyRunId=safety_id, planId=identifier, ticket=plan["ticket"],
                        mode=mode)
            events.flush()
            return {**outcome, "safetyRunId": safety_id, "planId": identifier,
                    "ticket": plan["ticket"], "mode": mode, "comparison": result}

    def submit(self, action: str, payload: JsonObject, *, scheduled: bool = False) -> JsonObject:
        if action not in {
            "backup", "policy", "restore", "bundle-backup", "bundle-restore",
            "purge", "maintenance", "migration",
        }:
            raise BackupError("Unsupported console operation")
        with self.jobs_lock:
            if any(not future.done() for future in self.futures.values()):
                raise BackupError("An operation is already running; wait for its result")
            if len(self.jobs) >= 200:
                finished_oldest = [
                    jid for jid, fut in self.futures.items() if fut.done()
                ]
                for stale_id in finished_oldest[:50]:
                    self.jobs.pop(stale_id, None)
                    self.futures.pop(stale_id, None)
                if len(self.jobs) >= 200:
                    raise BackupError("Console operation limit reached; restart after reviewing the journal")
            identifier = str(uuid.uuid4())
            job: JsonObject = {"id": identifier, "action": action, "status": "Queued",
                               "phase": "queued", "startedAt": utc_now(), "scope": self.config.scope,
                               "writeAttempted": False}
            if scheduled:
                job["scheduled"] = True
            if action == "backup" and "policy" in payload:
                job["savePolicy"] = True
            self.archive.put(f"console/jobs/{identifier}/requested.json", encode_json(job))
            self.jobs[identifier] = job
            future = self.executor.submit(self._run_job, job, action, payload)
            self.futures[identifier] = future
            self.views.mark_dirty()
            future.add_done_callback(lambda _f: self.on_state_change())
            return deepcopy(job)

    def _run_job(self, job: JsonObject, action: str, payload: JsonObject) -> None:
        with self.jobs_lock:
            job["status"] = "Running"
        try:
            if self.snapshot_only:
                self.verify_connection()
            with self.agent_memory.evolution_scope():
                result = {
                    "backup": self.backup,
                    "policy": self.save_policy,
                    "restore": self.restore,
                    "bundle-backup": self.bundle_backup,
                    "bundle-restore": self.bundle_restore,
                    "purge": self.purge,
                    "maintenance": self.run_maintenance_job,
                    "migration": self.run_migration_job,
                }[action](job, payload)
            with self.jobs_lock:
                job.update({"status": "Succeeded", "phase": "complete", "result": deepcopy(result)})
        except (BackupError, AzureError, OSError, ValueError) as exc:
            message = str(exc) if isinstance(exc, BackupError) else type(exc).__name__
            failed_res = job.get("failedResource")
            failed_res_id = str(
                job.get("targetResourceId")
                or (failed_res.get("resourceId") if isinstance(failed_res, dict) else "")
                or ""
            )
            diag = safe_error_diagnostics(
                exc,
                operation=action,
                phase=str(job.get("phase", "")),
                resource_id=failed_res_id,
            )
            with self.jobs_lock:
                job.update({
                    "status": "Failed",
                    "error": message,
                    "errorCode": type(exc).__name__,
                    "diagnostics": diag,
                })
                if job["writeAttempted"]:
                    job["warning"] = "Azure write was attempted. Failure is not rollback; inspect current state and safety backup."
            events = self.events(job["id"], job["id"], str(job.get("ticket", "")))
            try:
                events.emit("console_operation_failed", level="Error", status="Failed",
                            resource_id=job.get("targetResourceId", self.config.scope),
                            code=type(exc).__name__, phase=job["phase"], message=message)
                events.flush()
            except (BackupError, AzureError) as log_error:
                with self.jobs_lock:
                    job["logDeliveryError"] = type(log_error).__name__
        finally:
            with self.jobs_lock:
                job["finishedAt"] = utc_now()
                persisted = encode_json(dict(job))
            self.archive.put(f"console/jobs/{job['id']}/finished.json", persisted)
            self.views.invalidate()

    def operation_running(self) -> bool:
        with self.jobs_lock:
            return any(not future.done() for future in self.futures.values())

    def _job_snapshot_unlocked(self, identifier: str) -> JsonObject:
        future, result = self.futures[identifier], self.jobs[identifier]
        snapshot: JsonObject = dict(result)
        if not future.done() and snapshot["status"] in {"Succeeded", "Failed"}:
            snapshot.update({"status": "Running", "phase": "persisting-audit"})
        elif future.done() and future.exception() is not None:
            exc = future.exception()
            snapshot.update({
                "status": "Failed",
                "errorCode": type(exc).__name__ if exc is not None else "RuntimeError",
                "error": "Operation worker failed; inspect current state and durable operation records",
                "warning": "A failed response does not imply rollback",
            })
        return snapshot

    def active_operations(self) -> list[JsonObject]:
        with self.jobs_lock:
            active_ids = [identifier for identifier, future in self.futures.items() if not future.done()]
            return [self._job_snapshot_unlocked(identifier) for identifier in active_ids]

    def jobs_summary(self) -> JsonObject:
        with self.jobs_lock:
            active_ids = [identifier for identifier, future in self.futures.items() if not future.done()]
            done_ids = [identifier for identifier, future in self.futures.items() if future.done()]
            active = [self._job_snapshot_unlocked(identifier) for identifier in active_ids]
            recent = sorted(
                (self._job_snapshot_unlocked(identifier) for identifier in done_ids),
                key=lambda entry: str(entry.get("finishedAt") or entry.get("startedAt") or ""),
                reverse=True,
            )[:10]
        return {"activeOperations": active, "recentOperations": recent}

    def job(self, identifier: str) -> JsonObject:
        with self.jobs_lock:
            if identifier in self.jobs:
                return self._job_snapshot_unlocked(identifier)
        if IDENTIFIER.fullmatch(identifier):
            names = set(self.archive.names(f"console/jobs/{identifier}", limit=10))
            finished_key = f"console/jobs/{identifier}/finished.json"
            requested_key = f"console/jobs/{identifier}/requested.json"
            if finished_key in names:
                return json_document(self.archive.get(finished_key), "operation journal")
            if requested_key in names:
                entry = json_document(self.archive.get(requested_key), "operation request")
                return {
                    **entry,
                    "status": "Unconfirmed",
                    "warning": "No durable terminal record in this archive. The operation may run in another session or have stopped; inspect current Azure state.",
                    "writeAttempted": None,
                }
        raise BackupError("Operation not found in this server session; inspect the configured archive journal")

    def report(self, run_id: str) -> JsonObject:
        state = self.stored_state() if self.snapshot_only else self.state()
        if state.get("statePending"):
            raise BackupError("No verified snapshot is available for this report")
        run = state["latestView"] if run_id == "latest" else next(
            (run for run in state["runs"] if run["id"] == run_id), None,
        )
        if run is None:
            raise BackupError("Report backup is not in the currently loaded history")
        report: JsonObject = {
            "schemaVersion": 1, "generatedAt": utc_now(), "scope": self.config.scope,
            "workspace": self.config.workspace_name, "sourceRunId": run_id,
            "backupStatus": run["status"], "backupAt": run["capturedAt"],
            "viewOnly": run.get("viewOnly", False), "sourceTimesVary": run.get("sourceTimesVary", False),
            "currentObservationStartedAt": state["startedAt"], "currentObservationFinishedAt": state["observedAt"],
            "policy": state["policy"], "warnings": state["warnings"],
            "activityStatus": state["activityStatus"],
            "operations": state["journal"],
            "resources": [{"resourceId": item["resourceId"], "capturedAt": item["capturedAt"],
                           "sourceRunId": item.get("sourceRunId", run_id),
                           "comparison": item["comparison"],
                           "lastObservedActor": state["current"][item["resourceId"].lower()].get("actor")}
                          for item in run["snapshots"]],
            "limitations": self.public_context()["limitations"],
            "dataPlaneIncluded": False,
        }
        return {"report": report, "sha256": digest(encode_json(report))}
