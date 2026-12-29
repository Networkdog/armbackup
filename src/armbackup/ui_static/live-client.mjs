import { summarizeJobError } from "./issue-diagnostics.mjs";
import { SUPPORTED_RESOURCES } from "./support-catalog.mjs";

export class ConsoleError extends Error {
  constructor(message, status = 0, loginUrl = "", details = null) {
    super(message);
    this.name = "ConsoleError";
    this.status = status;
    this.loginUrl = loginUrl;
    this.details = details;
  }
}

export function stateContentChanged(previous, next) {
  if (!previous) return true;
  const beforeHash = previous.materializedView?.contentSha256;
  const afterHash = next.materializedView?.contentSha256;
  if ([beforeHash, afterHash].every((value) => typeof value === "string" && /^[a-f0-9]{64}$/.test(value))) {
    return beforeHash !== afterHash;
  }
  function stable(value) {
    if (Array.isArray(value)) return value.map(stable);
    if (value && typeof value === "object") {
      return Object.fromEntries(Object.keys(value).sort().map((key) => [key, stable(value[key])]));
    }
    return value;
  }
  function content(state) {
    const values = Object.fromEntries(Object.entries(state).filter(([key]) =>
      !["startedAt", "observedAt", "materializedView", "viewRefresh", "cacheRecovery", "collection", "activeOperations"].includes(key)));
    values.current = Object.fromEntries(Object.entries(state.current || {}).map(([id, observed]) =>
      [id, Object.fromEntries(Object.entries(observed).filter(([key]) => key !== "observedAt"))]));
    if (values.changeHistory) values.changeHistory = Object.fromEntries(
      Object.entries(values.changeHistory).filter(([key]) => key !== "generatedAt"));
    return JSON.stringify(stable(values));
  }
  return content(previous) !== content(next);
}

export function snapshotHealth(state, now = Date.now()) {
  const at = Date.parse(state.startedAt || state.observedAt);
  const maxAge = (state.materializedView?.maxAgeSeconds || 900) * 1000;
  const expired = !Number.isFinite(at) || at > now || now - at > maxAge;
  return {
    expired,
    stale: expired || state.materializedView?.requiresLiveRefresh === true || state.collection?.status === "Failed",
    message: state.collection?.status === "Failed"
      ? `최근 수집 실패 · 마지막 정상 데이터를 표시합니다. ${state.collection.error || "서버 수집 로그를 확인하세요."}`
      : expired ? "수집이 지연되고 있습니다. 마지막 정상 데이터를 표시하며 실행을 잠급니다."
        : state.collection?.status === "Running" ? "백그라운드 수집기가 새 데이터를 수집 중입니다. 마지막 정상 데이터를 표시합니다." : "",
  };
}

function responseError(response, operation = "") {
  const meta = { kind: "http-non-json", httpStatus: response.status, redirected: Boolean(response.redirected), operation };
  if (response.status === 401) {
    return new ConsoleError("HTTP 401 · 로그인 세션을 확인하지 못했습니다. 지정된 운영자 계정으로 다시 로그인하세요.", 401, "", meta);
  }
  if (response.status === 403) {
    return new ConsoleError("HTTP 403 · 접근이 거부되었습니다. 허용된 계정과 App Service 인증·요청 출처 설정을 확인하세요.", 403, "", meta);
  }
  if (!response.ok) return new ConsoleError(`HTTP ${response.status} · 서버 또는 게이트웨이가 JSON 오류 응답을 반환하지 않았습니다.`, response.status, "", meta);
  if (response.redirected) {
    return new ConsoleError("HTTP 401 · 로그인 페이지로 이동했습니다. 지정된 운영자 계정으로 다시 로그인하세요.", 401, "", meta);
  }
  return new ConsoleError("서버에서 올바른 JSON을 받지 못했습니다. 작업 성공을 가정하지 않습니다.", response.status, "", meta);
}

export const TERMINAL = new Set(["Succeeded", "Failed"]);
export const RANK = { critical: 0, unknown: 1, warning: 2, minor: 3, same: 4 };
export const WORKFLOWS = {
  all: { name: "전체 현황", hint: "고객과 보호 상태를 함께 확인합니다.", status: "all" },
  oncall: { name: "당직·장애 대응", hint: "최근 백업 실패·백업 없음·24시간 이상 미백업을 먼저 확인합니다.", status: "attention" },
  change: { name: "변경 검토", hint: "백업 이후 달라진 속성과 최신 성공 관리 작업을 확인합니다.", status: "changed" },
  backup: { name: "백업 운영", hint: "저장한 대상 정책으로 지금 백업하고, 완료 표식과 수집 범위를 확인합니다.", status: "all" },
  audit: { name: "감사·인수인계", hint: "관측 시각·근거·티켓을 포함한 보고서와 실제 실행 로그를 확인합니다.", status: "all" },
};

export function rowsFor(state, runId, filters = {}) {
  const run = runId === "latest" ? state.latestView : state.runs.find((item) => item.id === runId);
  if (!run) return [];
  const resources = new Map(state.resources.map((resource) => [resource.id.toLowerCase(), resource]));
  const rows = run.snapshots.map((snapshot) => {
    const resource = resources.get(snapshot.resourceId.toLowerCase());
    if (!resource || !snapshot.comparison) throw new ConsoleError("서버의 비교 데이터가 불완전합니다. 다시 조회해 주세요.");
    return { resource, snapshot, observation: state.current[snapshot.resourceId.toLowerCase()], ...snapshot.comparison };
  });
  if (runId === "latest") {
    const backed = new Set(run.snapshots.map((snapshot) => snapshot.resourceId.toLowerCase()));
    for (const resource of state.resources) {
      if (resource.inPolicy === false) continue;
      if (!backed.has(resource.id.toLowerCase()) && state.current[resource.id.toLowerCase()]?.status === "present") {
        rows.push({ resource, observation: state.current[resource.id.toLowerCase()], status: "unknown",
          reason: "검증된 일반 백업이 없습니다.", diffs: [], profile: "unbacked-view",
          snapshot: { resourceId: resource.id, complete: false, capturedAt: null, restoreSupported: false,
            raw: {}, viewOnly: true } });
      }
    }
  }
  return rows.filter((row) => {
    if (filters.status === "attention" && !["critical", "unknown"].includes(row.status)) return false;
    if (filters.status === "changed" && !["critical", "warning", "minor"].includes(row.status)) return false;
    if (filters.status && !["all", "attention", "changed"].includes(filters.status) && row.status !== filters.status) return false;
    if (filters.customer && (row.resource.tags?.customer || row.snapshot.raw?.tags?.customer) !== filters.customer) return false;
    if (filters.type && row.resource.type !== filters.type) return false;
    if (filters.query) {
      const text = `${row.resource.name} ${row.resource.id} ${row.resource.type} ${JSON.stringify(row.snapshot.raw?.tags || {})}`.toLowerCase();
      if (!text.includes(filters.query.trim().toLowerCase())) return false;
    }
    return true;
  }).sort((a, b) => (filters.priority ? RANK[a.status] - RANK[b.status] : 0)
    || a.resource.name.localeCompare(b.resource.name, "en"));
}

const BLOCKED_REASON_LABELS = {
  "No reviewed restore field contract for this type": "검토된 복원 프로필이 없는 리소스 종류입니다.",
  "This resource is not an official selectable backup type": "공식 복원 지원 대상 리소스 종류가 아닙니다.",
  "Restore requires an explicitly marked LAB workload": "명시적 LAB 표식이 있는 리소스만 복원할 수 있습니다.",
  "Resource properties are missing or malformed": "백업 원본의 속성 구조가 불완전하여 복원할 수 없습니다.",
  "Application Gateway SKU name must be a string": "Application Gateway SKU 형식을 확인할 수 없습니다.",
  "Load Balancer SKU name must be a string": "Load Balancer SKU 형식을 확인할 수 없습니다.",
};

export function readableBlockedReason(blockedReason) {
  const trimmed = String(blockedReason ?? "").trim();
  if (!trimmed) return "검토된 복원 프로필이 없습니다.";
  return BLOCKED_REASON_LABELS[trimmed] || trimmed;
}

export function restoreAvailability(state, row) {
  if (!state.workspace.restoreEnabled) {
    return { allowed: false, cloneAllowed: false, reason: "이 서버에서 복원을 허용하지 않았습니다." };
  }
  if (row?.snapshot?.viewOnly) {
    return { allowed: false, cloneAllowed: false, reason: "보관된 검증 백업이 없습니다. 먼저 백업을 실행해 주세요." };
  }
  if (!row?.snapshot.complete) {
    return { allowed: false, cloneAllowed: false, reason: "완료 표식·무결성을 검증한 백업을 선택해 주세요." };
  }
  const kind = String(row.resource?.type || "").toLowerCase();
  if (kind && !SUPPORTED_RESOURCES.some((entry) =>
    entry.type === kind || entry.containedTypes.includes(kind) || entry.relatedTypes.includes(kind))) {
    const reason = "1차 지원 범위 밖의 리소스입니다. 기존 백업 조회·비교만 지원합니다.";
    return { allowed: false, cloneAllowed: false, reason, cloneReason: reason };
  }
  if (!row.snapshot.restoreSupported) {
    const reason = `이 형상은 비교만 지원합니다. ${readableBlockedReason(row.snapshot.blockedReason)}`;
    return { allowed: false, cloneAllowed: false, reason, cloneReason: reason };
  }
  const cloneReason = "원본 리소스를 변경하지 않고 선택한 백업 형상으로 새 위치에 복제합니다.";
  const observed = row.observation;
  const recoverableFailed = observed?.status === "present"
    && ["Failed", "Canceled"].includes(observed.provisioningState)
    && !observed.warnings?.length;
  if (row.status === "unknown" && !recoverableFailed) {
    return {
      allowed: false, cloneAllowed: true, cloneReason,
      reason: "현재 형상·수집 범위가 미확인입니다. 다시 조회하고 원인을 해결해 주세요.",
    };
  }
  if (!observed || !(observed.status === "present" || (observed.status === "missing" && observed.confirmed))) {
    return {
      allowed: false, cloneAllowed: true, cloneReason,
      reason: "현재 리소스의 존재 여부를 확인하지 못했습니다.",
    };
  }
  const partialNote = row.snapshot.omittedCount > 0
    ? ` (복원 불가 속성 ${row.snapshot.omittedCount}개는 제외·현재 값 유지로 안내합니다.)`
    : "";
  return {
    allowed: true, cloneAllowed: true,
    cloneReason: cloneReason + partialNote,
    reason: (recoverableFailed
      ? `현재 프로비저닝 실패(${observed.provisioningState}) 상태입니다. 검증된 백업 형상으로 목표 상태 복구를 검토합니다.`
      : "단일 또는 관계 묶음을 선택하고 검토 계획·티켓·안전 백업 후 적용합니다.") + partialNote,
  };
}

const IN_PROGRESS_PROVISIONING_STATES = new Set([
  "updating",
  "creating",
  "deleting",
  "provisioning",
  "migrating",
  "upgrading",
  "moving",
  "inprogress",
  "running",
  "accepted",
  "pending",
  "starting",
  "stopping",
  "deallocating",
]);

const CONTAINED_PARENT_PREFIXES = [
  "microsoft.cdn/profiles/",
  "microsoft.network/loadbalancers/",
  "microsoft.network/firewallpolicies/",
  "microsoft.network/privatednszones/",
  "microsoft.storage/storageaccounts/",
  "microsoft.compute/virtualmachines/",
  "microsoft.compute/virtualmachinescalesets/",
  "microsoft.web/sites/",
];

export function isProvisioningInProgress(value) {
  if (typeof value !== "string" || !value.trim()) return false;
  return IN_PROGRESS_PROVISIONING_STATES.has(value.trim().toLowerCase());
}

export function containedParentId(resourceId = "", resourceType = "") {
  const type = String(resourceType || "").toLowerCase();
  if (!CONTAINED_PARENT_PREFIXES.some((prefix) => type.startsWith(prefix))) return "";
  const parts = String(resourceId || "").split("/");
  return parts.length > 9 ? parts.slice(0, 9).join("/") : "";
}

export function immediateBackupAvailability(state, row, { busy = false, stale = false } = {}) {
  if (!row?.resource?.id) {
    return {
      allowed: false,
      targetResourceId: "",
      targetName: "",
      promotedFromChild: false,
      reason: "즉시 백업할 항목을 먼저 선택해 주세요.",
    };
  }
  if (busy) {
    return {
      allowed: false,
      targetResourceId: row.resource.id,
      targetName: row.resource.name,
      promotedFromChild: false,
      reason: "진행 중인 작업이 끝난 뒤 즉시 백업을 실행할 수 있습니다.",
    };
  }
  if (stale) {
    return {
      allowed: false,
      targetResourceId: row.resource.id,
      targetName: row.resource.name,
      promotedFromChild: false,
      reason: "최신 ARM 상태 확인 전입니다. 새로고침 후 즉시 백업을 실행해 주세요.",
    };
  }
  const parentId = containedParentId(row.resource.id, row.resource.type);
  const kind = String(row.resource.type || "").toLowerCase();
  if (!SUPPORTED_RESOURCES.some((entry) => entry.type === kind || entry.containedTypes.includes(kind))) {
    return {
      allowed: false,
      targetResourceId: row.resource.id,
      targetName: row.resource.name,
      promotedFromChild: Boolean(parentId),
      reason: "1차 지원 범위 밖의 리소스입니다. 기존 백업 조회·비교만 지원합니다.",
    };
  }
  if (parentId) {
    const parentRes = state?.resources?.find((item) => item.id.toLowerCase() === parentId.toLowerCase());
    const parentName = parentRes?.name || parentId.split("/").at(-1) || "";
    const parentObs = state?.current?.[parentId.toLowerCase()];
    if (parentObs?.status === "missing") {
      return {
        allowed: false,
        targetResourceId: parentRes?.id || parentId,
        targetName: parentName,
        promotedFromChild: true,
        reason: `상위 주 리소스(${parentName})가 현재 Azure에 존재하지 않아 즉시 백업할 수 없습니다.`,
      };
    }
    if (!parentObs || parentObs.status !== "present") {
      return {
        allowed: false,
        targetResourceId: parentRes?.id || parentId,
        targetName: parentName,
        promotedFromChild: true,
        reason: `상위 주 리소스(${parentName})의 현재 상태를 조회하지 못해 즉시 백업할 수 없습니다.`,
      };
    }
    if (isProvisioningInProgress(parentObs.provisioningState)) {
      return {
        allowed: false,
        targetResourceId: parentRes?.id || parentId,
        targetName: parentName,
        promotedFromChild: true,
        reason: `상위 주 리소스(${parentName})가 프로비저닝 변경 진행 중(${parentObs.provisioningState})입니다. 작업이 정착된 뒤 백업해 주세요.`,
      };
    }
    const childObs = row.observation || state?.current?.[row.resource.id.toLowerCase()];
    if (childObs?.status === "present" && isProvisioningInProgress(childObs.provisioningState)) {
      return {
        allowed: false,
        targetResourceId: parentRes?.id || parentId,
        targetName: parentName,
        promotedFromChild: true,
        reason: `현재 하위 리소스가 프로비저닝 변경 진행 중(${childObs.provisioningState})입니다. 작업이 정착된 뒤 백업해 주세요.`,
      };
    }
    return {
      allowed: true,
      targetResourceId: parentRes?.id || parentId,
      targetName: parentName,
      promotedFromChild: true,
      reason: `포함 하위 리소스이므로 상위 주 리소스(${parentName}) 및 연관 구성과 함께 즉시 백업합니다.`,
    };
  }
  const observed = row.observation || state?.current?.[row.resource.id.toLowerCase()];
  if (observed?.status === "missing") {
    return {
      allowed: false,
      targetResourceId: row.resource.id,
      targetName: row.resource.name,
      promotedFromChild: false,
      reason: "현재 Azure에 존재하지 않는 리소스여서 즉시 백업할 수 없습니다. 보관된 백업으로 복원·복제를 검토하세요.",
    };
  }
  if (!observed || observed.status !== "present") {
    const code = observed?.code || "조회 미확인";
    return {
      allowed: false,
      targetResourceId: row.resource.id,
      targetName: row.resource.name,
      promotedFromChild: false,
      reason: `현재 리소스 상태를 조회하지 못해(${code}) 즉시 백업할 수 없습니다.`,
    };
  }
  if (isProvisioningInProgress(observed.provisioningState)) {
    return {
      allowed: false,
      targetResourceId: row.resource.id,
      targetName: row.resource.name,
      promotedFromChild: false,
      reason: `현재 프로비저닝 변경 진행 중(${observed.provisioningState})입니다. 작업이 정착된 뒤 백업해 주세요.`,
    };
  }
  return {
    allowed: true,
    targetResourceId: row.resource.id,
    targetName: row.resource.name,
    promotedFromChild: false,
    reason: "",
  };
}

export function currentOnly(state, runId) {
  const run = runId === "latest" ? state.latestView : state.runs.find((item) => item.id === runId);
  const ids = new Set((run?.snapshots || []).map((snapshot) => snapshot.resourceId.toLowerCase()));
  return state.resources.filter((resource) => resource.inPolicy !== false && !ids.has(resource.id.toLowerCase())
    && state.current[resource.id.toLowerCase()]?.status === "present");
}

export function initialRun(state, preferred = "") {
  if (preferred === "latest" && state.latestView?.snapshots.length) return "latest";
  return state.runs.find((run) => run.id === preferred)?.id
    || (state.latestView?.snapshots.length ? "latest" : "")
    || state.runs.find((run) => run.status === "Captured" && run.kind !== "safety")?.id
    || (state.latestView && state.resources?.length ? "latest" : "")
    || state.runs.find((run) => run.status === "Captured")?.id
    || state.runs[0]?.id || "";
}

export function readableJob(job) {
  if (job.savePolicy && job.status === "Failed") {
    return job.policySaved ? "대상 저장 완료 · 백업 실패" : "대상 저장 실패 · 백업 미실행";
  }
  const actions = { backup: "백업", policy: "대상 설정 저장", restore: "복원",
    "bundle-backup": job.origin === "status" ? "개별 항목 백업" : "묶음 백업",
    "bundle-restore": job.recovery ? (job.recovery.choice === "undo" ? "되돌리기" : "이어서 진행")
      : job.operationMode === "clone" ? "단일·묶음 복제" : "단일·묶음 복원",
    purge: "모든 백업 삭제",
    maintenance: "저장소 보존 정리",
    migration: "백업 포맷 마이그레이션" };
  const phases = { queued: "대기", "saving-policy": "대상 설정 저장", "preparing-backup": "대상 저장 완료 · 백업 준비",
    discovery: "ARG·현재 범위 확인", capturing: "ARM 형상 수집·지정 저장소 보관",
    purging: "저장된 백업 삭제", "maintaining-storage": "보존 정책 평가·파일 정리",
    "migrating-format": "v2 패키지 변환·재독출 검증", "rebuilding-view": "화면 데이터 다시 구성",
    "safety-backup": "현재 형상 안전 백업·무결성 확인", applying: "ARM 적용·프로비저닝 대기",
    "adapting-plan": "피드백 기반 작업 계획 자동 수정",
    verification: "사후 형상 검증", "persisting-audit": "영속 완료 기록 보관", complete: "완료" };
  const actionLabel = job.savePolicy ? "대상 저장 후 백업" : actions[job.action] || job.action;
  const phaseLabel = phases[job.phase] || job.phase;
  const stepSuffix = job.totalCount > 0 && ["applying", "verification"].includes(job.phase)
    ? ` (${job.phase === "verification" ? (job.verifiedResources?.length ?? 0) : (job.currentStepIndex || job.completedCount || 0)}/${job.totalCount}${job.currentResourceName ? ` · ${job.currentResourceName}` : ""})`
    : "";
  return `${actionLabel} · ${phaseLabel}${stepSuffix}`;
}

export function jobFailureError(current) {
  const stage = current.savePolicy ? current.policySaved ? "대상 저장 완료 · 백업 실패\n" : "대상 저장 실패 · 백업 미실행\n" : "";
  const friendly = summarizeJobError(current);
  const raw = String(current.error || "작업 실패").trim();
  const reasonText = friendly || raw;
  const rollbackWarning = current.recoveryPending
    ? "\n자동으로 되돌리지 않았습니다. 복원·복제 화면에서 처리 방법을 선택하세요."
    : current.recoveryError
      ? "\n작업 기록을 저장하지 못해 이어서 진행하거나 되돌릴 수 없습니다. Azure 상태를 확인하고 안전 백업으로 복원하세요."
      : current.recoveryPending === false ? "\nAzure 리소스는 작업 전과 같습니다."
        : current.warning ? "\nAzure가 변경됐을 수 있습니다. 실패는 롤백을 의미하지 않습니다." : "";
  return new ConsoleError(
    `${stage}${reasonText}${current.safetyRunId ? ` · 안전 백업 ${current.safetyRunId}` : ""}${rollbackWarning}`,
    0,
    "",
    {
      kind: "job-failed",
      job: current,
      diagnostics: current.diagnostics || null,
    },
  );
}

export function validateReview(input) {
  if (!input.resourceId || !input.runId) throw new ConsoleError("리소스와 백업을 선택해 주세요.");
  if (!["create", "update"].includes(input.mode)) throw new ConsoleError("복원 방식을 선택해 주세요.");
  if (input.mode === "create" && !/^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$/.test(input.targetName || "")) {
    throw new ConsoleError("신규 이름은 영문·숫자·점·밑줄·하이픈 1~63자입니다.");
  }
  if (typeof input.ticket !== "string" || input.ticket.trim().length < 3 || input.ticket.length > 80) {
    throw new ConsoleError("변경·장애 티켓을 3~80자로 입력해 주세요.");
  }
  if (typeof input.reason !== "string" || input.reason.trim().length < 5 || input.reason.length > 500) {
    throw new ConsoleError("복원 사유를 5~500자로 입력해 주세요.");
  }
  return { ...input, ticket: input.ticket.trim(), reason: input.reason.trim() };
}

export class LiveClient {
  constructor(fetcher = window.fetch.bind(window)) {
    this.fetcher = fetcher;
    this.session = null;
  }

  async request(path, payload) {
    const method = payload === undefined ? "GET" : "POST";
    const operationLabel = `${method} ${path}`;
    const headers = { Accept: "application/json" };
    if (this.session) headers["X-Console-Token"] = this.session.sessionToken;
    if (payload !== undefined) headers["Content-Type"] = "application/json";
    let response;
    try {
      response = await this.fetcher(path, {
        method, headers,
        ...(payload === undefined ? {} : { body: JSON.stringify(payload) }),
        credentials: "same-origin", cache: "no-store",
        signal: AbortSignal.timeout(path === "/api/session" || path.startsWith("/api/state") ? 15_000 : 120_000),
      });
    } catch (error) {
      if (!(error instanceof Error)) throw error;
      throw new ConsoleError(
        `서버 응답을 확인하지 못했습니다. ${error.name} · 이미 제출한 작업은 재실행하지 말고 작업 ID로 확인해 주세요.`,
        0,
        "",
        {
          kind: "transport-error",
          operation: operationLabel,
          errorCode: error.name,
          serverError: error.message || error.name,
        },
      );
    }
    let data;
    try { data = await response.json(); }
    catch (error) {
      if (!(error instanceof SyntaxError)) throw error;
      throw responseError(response, operationLabel);
    }
    if (!response.ok) {
      const message = typeof data?.error === "string" && data.error
        ? `HTTP ${response.status} · ${data.error}` : responseError(response, operationLabel).message;
      throw new ConsoleError(
        message,
        response.status,
        data?.loginUrl === "/login" ? "/login" : "",
        {
          kind: "api-error",
          httpStatus: response.status,
          errorCode: typeof data?.code === "string" ? data.code : "",
          serverError: typeof data?.error === "string" ? data.error : "",
          serverNote: typeof data?.message === "string" ? data.message : "",
          diagnostics: data?.diagnostics && typeof data.diagnostics === "object" ? data.diagnostics : null,
          operation: operationLabel,
        },
      );
    }
    if (!data || typeof data !== "object" || Array.isArray(data)) {
      throw new ConsoleError("서버가 JSON 객체를 반환하지 않았습니다. 작업 성공을 가정하지 않습니다.", response.status, "", {
        kind: "http-non-json",
        httpStatus: response.status,
        operation: operationLabel,
      });
    }
    return data;
  }

  async connect() {
    const session = await this.request("/api/session");
    if (session.mode !== "live-lab" || !session.sessionToken || !session.workspace?.scope) {
      throw new ConsoleError("명시적인 실환경 콘솔이 아닙니다. 예시 데이터로 대체하지 않았습니다.");
    }
    this.session = session;
    return session;
  }

  async state(fresh = false) { return this.request(fresh ? "/api/state?fresh=1" : "/api/state"); }
  async refreshState(force = false, onProgress = () => {}, sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))) {
    let refresh = await this.request("/api/state/refresh", { force });
    for (let attempt = 0; attempt < 1200; attempt++) {
      onProgress(refresh);
      if (refresh.status === "Failed") {
        throw new ConsoleError(`현재 상태 갱신 실패: ${refresh.error || "서버 갱신 작업을 확인하세요."}`, 0, "", {
          kind: "state-refresh-failed",
          refreshId: refresh.id || "",
          errorCode: refresh.errorCode || "",
          serverError: refresh.error || "",
          startedAt: refresh.startedAt || "",
          finishedAt: refresh.finishedAt || "",
          diagnostics: refresh.diagnostics || null,
          operation: "POST /api/state/refresh",
        });
      }
      if (refresh.status === "Succeeded") {
        if (refresh.state?.mode !== "live-lab" || !Array.isArray(refresh.state.runs) || !Array.isArray(refresh.state.resources)) {
          throw new ConsoleError("갱신된 실환경 상태 형식이 올바르지 않습니다.");
        }
        return refresh.state;
      }
      if (refresh.status !== "Running" || !refresh.id) throw new ConsoleError("상태 갱신 작업 형식이 올바르지 않습니다.");
      await sleep(1000);
      refresh = await this.request(`/api/state/refresh?id=${encodeURIComponent(refresh.id)}`);
    }
    throw new ConsoleError("현재 상태 갱신이 지연되고 있습니다. 저장본은 최신 ARM 상태가 아닙니다.");
  }
  async review(input) { return this.request("/api/restore/review", validateReview(input)); }
  async logs(filters) { return this.request("/api/logs", filters); }
  async report(runId) { return this.request(`/api/report?runId=${encodeURIComponent(runId)}`); }
  async history() { return this.request("/api/history"); }
  async relations() { return this.request("/api/relations"); }
  async restoreTargets(subscriptionId = "", { networks = false } = {}) {
    const params = [];
    if (subscriptionId) params.push(`subscriptionId=${encodeURIComponent(subscriptionId)}`);
    if (networks) params.push("networks=1");
    return this.request(`/api/restore-targets${params.length ? `?${params.join("&")}` : ""}`);
  }
  async admin() { return this.request("/api/admin"); }
  async proceduresOverview() { return this.request("/api/procedures"); }
  async procedureDetail(slug) { return this.request(`/api/procedures/detail?slug=${encodeURIComponent(slug)}`); }
  async validateProcedure(markdown) { return this.request("/api/admin/procedures/validate", { markdown }); }
  async saveProcedure(slug, markdown, summary = "") { return this.request("/api/admin/procedures/save", { slug, markdown, summary }); }
  async rollbackProcedure(slug, { historyBlob = "", resetToSeed = false } = {}) {
    return this.request("/api/admin/procedures/rollback", { slug, historyBlob, resetToSeed });
  }
  async feedbackExecution(jobId) { return this.request(`/api/feedback/execution?jobId=${encodeURIComponent(jobId)}`); }
  async agentStatus() { return this.request("/api/agent"); }
  async storage(prefix = "") {
    return this.request(prefix ? `/api/storage?prefix=${encodeURIComponent(prefix)}` : "/api/storage");
  }
  async saveSchedule(input) { return this.request("/api/admin/schedule", input); }
  async saveRetention(input) { return this.request("/api/admin/retention", input); }
  async previewMaintenance(scope = "all") { return this.request("/api/admin/maintenance/preview", { scope }); }
  async previewMigration(pruneLegacy = true) { return this.request("/api/admin/migration/preview", { pruneLegacy }); }
  async setBackupPin(runId, pinned) { return this.request("/api/admin/pin", { runId, pinned }); }
  async bundle(runId) { return this.request(`/api/bundle?runId=${encodeURIComponent(runId)}`); }
  async bundleAnalyze(input) { return this.request("/api/bundle/analyze", input); }
  async bundleReview(input) { return this.request("/api/bundle/review", input); }
  async recoveries() { return this.request("/api/bundle/recovery"); }
  async reviewRecovery(input) { return this.request("/api/bundle/recovery/review", input); }
  async keepRecovery(jobId) { return this.request("/api/bundle/recovery/keep", { jobId }); }
  async diagnostics(resourceId) { return this.request(`/api/diagnostics?resourceId=${encodeURIComponent(resourceId)}`); }
  async historyDetail(record) {
    const query = new URLSearchParams({ beforeRunId: record.beforeRunId,
      afterRunId: record.afterRunId, resourceId: record.resourceId });
    return this.request(`/api/history/detail?${query}`);
  }

  async jobs() { return this.request("/api/jobs"); }
  async job(identifier) { return this.request(`/api/jobs/${encodeURIComponent(identifier)}`); }
  async submitOperation(action, payload) { return this.request(`/api/${action}`, payload); }

  async operation(action, payload, onProgress, sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))) {
    const job = await this.submitOperation(action, payload);
    onProgress(job);
    return this.waitJob(job.id, onProgress, sleep);
  }

  async waitJob(identifier, onProgress, sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))) {
    for (let attempt = 0, limit = 1200; attempt < limit; attempt++) {
      await sleep(1000);
      const current = await this.job(identifier);
      if (current.action === "bundle-restore") limit = 3600;
      onProgress(current);
      if (current.status === "Failed") {
        throw jobFailureError(current);
      }
      if (current.status === "Succeeded") return current;
    }
    throw new ConsoleError(`작업 ${identifier}의 대기가 길어졌습니다. 다시 제출하지 말고 실행 상태를 확인해 주세요.`);
  }
}
