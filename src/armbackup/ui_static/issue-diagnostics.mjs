const defaultEsc = (value) => String(value ?? "").replace(/[&<>"']/g, (ch) => (
  { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]
));
const defaultIcon = (name) => `<svg class="icon" aria-hidden="true"><use href="#i-${name}"/></svg>`;

const PHASE_LABELS = {
  queued: "작업 대기",
  "saving-policy": "백업 대상 설정 저장",
  "preparing-backup": "백업 대상 리소스 확인",
  discovery: "Azure Resource Graph 탐색",
  capturing: "ARM 형상 수집 및 무결성 검증",
  purging: "보관된 백업 삭제",
  "rebuilding-view": "화면 캐시 재구성",
  "safety-backup": "변경 전 안전 백업 수집·검증",
  applying: "Azure ARM 리소스 생성·업데이트 적용",
  "adapting-plan": "오류 피드백 기반 작업 계획 자동 보정",
  verification: "적용 후 실제 형상 대조 검증",
  "persisting-audit": "영속 작업 완료 기록 저장",
  complete: "완료",
};

const ACTION_LABELS = {
  backup: "백업 실행",
  policy: "백업 대상 설정 저장",
  restore: "단일 리소스 복원",
  "bundle-backup": "개별·묶음 백업",
  "bundle-restore": "단일·묶음 복원/복제",
  purge: "보관된 백업 전체 삭제",
};

const STEP_STATUS_LABELS = {
  succeeded: { label: "검증 완료", tone: "safe" },
  verifying: { label: "검증 중", tone: "info" },
  applied: { label: "적용 완료", tone: "safe" },
  applying: { label: "적용 중", tone: "info" },
  running: { label: "진행 중", tone: "info" },
  failed: { label: "실패", tone: "danger" },
  pending: { label: "미실행", tone: "muted" },
};

const CHANGE_KIND_LABELS = {
  dropped: "복원 제외",
  "kept-current": "현재 값 유지",
  placeholder: "임시 샘플 적용",
  "deferred-portal": "포털 직접 설정",
  overridden: "사용자 지정 값",
  renamed: "이름 변경",
  rebound: "네트워크 재연결",
};

function shortResourceName(value = "") {
  const raw = String(value || "").trim();
  if (!raw) return "";
  if (!raw.includes("/")) return raw;
  const parts = raw.split("/").filter(Boolean);
  return parts.at(-1) || raw;
}

function readableArmContext(resourceId = "") {
  const raw = String(resourceId || "").trim();
  if (!raw.startsWith("/")) return raw;
  const parts = raw.split("/").filter(Boolean);
  const rgIdx = parts.findIndex((seg) => seg.toLowerCase() === "resourcegroups");
  const provIdx = parts.findIndex((seg) => seg.toLowerCase() === "providers");
  const rgName = rgIdx !== -1 && parts[rgIdx + 1] ? `리소스 그룹 ${parts[rgIdx + 1]}` : "";
  const typeLabel = provIdx !== -1 && parts[provIdx + 1] && parts[provIdx + 2]
    ? `${parts[provIdx + 1]}/${parts[provIdx + 2]}`
    : "";
  return [rgName, typeLabel].filter(Boolean).join(" · ") || shortResourceName(raw);
}

function redactArmResourceIds(text = "") {
  return String(text || "").replace(
    /\/subscriptions\/[0-9a-fA-F-]+(?:\/resourceGroups\/([^/\s)]+))?(?:\/providers\/([^/\s)]+\/[^/\s)]+))?(?:\/([^/\s)]+))?/gi,
    (_full, rg, type, name) => [rg ? `RG:${rg}` : "구독", type || "", name || ""].filter(Boolean).join(" / "),
  );
}

function formatMoment(value, timezone = "Asia/Seoul") {
  if (!value) return "";
  const parsed = typeof value === "number" ? new Date(value) : new Date(String(value));
  if (!Number.isFinite(parsed.getTime())) return String(value);
  const tz = timezone === "UTC" ? "UTC" : "Asia/Seoul";
  const parts = Object.fromEntries(new Intl.DateTimeFormat("en-CA", {
    timeZone: tz,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
  }).formatToParts(parsed).map((part) => [part.type, part.value]));
  return `${parts.year}.${parts.month}.${parts.day} ${parts.hour}:${parts.minute}:${parts.second} (${tz === "UTC" ? "UTC" : "KST"})`;
}

export function translateReasonFragment(rawText = "") {
  const text = String(rawText || "").trim();
  if (!text) return "";
  if (/No current workloads match the saved target policy/i.test(text)) {
    return "저장한 백업 대상 조건(종류·태그·범위)과 일치하는 현재 Azure 리소스가 0개여서 빈 백업을 생성하지 않았습니다.";
  }
  if (/Official backup requires a stable/i.test(text)) {
    const match = /\(([^:()]+):\s*provisioningState=([^)]+)\)/i.exec(text);
    return match
      ? `대상 리소스 '${match[1]}'가 현재 변경 작업 진행 중('${match[2]}')이어서 이번 백업에서 건너뛰었습니다.`
      : "대상 리소스가 현재 변경 작업 진행 중(Updating/Creating/Deleting)이어서 수집할 수 없습니다.";
  }
  if (/Official backup dependency is not stably provisioned/i.test(text)) {
    return "참조하는 연관·포함 리소스가 현재 변경 작업 진행 중(Updating/Creating/Deleting)입니다.";
  }
  if (/Official backup source cannot be confirmed/i.test(text)) {
    const codeMatch = /\(([^)]+)\)\s*$/.exec(text);
    return `백업 대상 리소스의 현재 상태를 ARM에서 확인하지 못했습니다${codeMatch ? ` (${codeMatch[1]})` : ""}.`;
  }
  if (/Required related resource cannot be confirmed/i.test(text)) {
    const refMatch = /\(([^,)]+),\s*referenced by ([^)]+)\)/i.exec(text);
    return refMatch
      ? `'${refMatch[2]}' 리소스가 참조하는 필수 연관 리소스를 조회하지 못했습니다 (${refMatch[1]}).`
      : "주 리소스가 참조하는 필수 연관 리소스의 존재 또는 읽기 권한을 확인하지 못했습니다.";
  }
  if (/A required related resource changed or was omitted during capture/i.test(text)) {
    return "캡처 도중 필수 연관 리소스가 변경되었거나 누락되어 불완전 백업 저장을 차단했습니다.";
  }
  if (/An independent Load Balancer backend pool was omitted during capture/i.test(text)) {
    return "Load Balancer 하위 백엔드 풀 중 일부가 캡처에서 누락되어 완료 표식을 생성하지 않았습니다.";
  }
  if (/ARG discovery failed/i.test(text)) {
    const detail = /\(([^)]+)\)/.exec(text)?.[1];
    return `Azure Resource Graph(ARG) 리소스 탐색에 실패했습니다${detail ? ` (${detail})` : ""}.`;
  }
  if (/Backup is incomplete; no verified completion marker was produced/i.test(text)) {
    const countMatch = /\((\d+)\s+failed;\s*first:\s*([^—)]+)(?:—\s*([^)]+))?\)/i.exec(text);
    if (countMatch) {
      const inner = translateReasonFragment(countMatch[3] || "") || (countMatch[3] || "").trim();
      return `대상 리소스 중 ${countMatch[1]}개 캡처·검증에 실패해 완료 표식 생성을 중단했습니다 (${countMatch[2].trim()}${inner ? `: ${inner}` : ""}).`;
    }
    return "일부 대상 리소스의 형상 수집 또는 무결성 검증에 실패해 백업 완료 표식을 생성하지 않았습니다.";
  }
  if (/Bundle backup is incomplete/i.test(text)) {
    return "선택한 관계 묶음 중 일부 리소스 수집에 실패해 묶음 백업을 완료하지 못했습니다.";
  }
  if (/The saved policy contains legacy types|Only official .* types may be selected/i.test(text)) {
    return "저장된 대상 정책에 이전 버전 리소스 종류가 포함되어 있습니다. 지원 리소스 종류를 다시 선택해 저장해 주세요.";
  }
  if (/Select valid resource scopes and at least one supported type/i.test(text)) {
    return "최소 1개 이상의 허용 범위(관리 그룹·구독·리소스 그룹)와 지원 리소스 종류를 선택해야 합니다.";
  }
  if (/Invalid tag condition/i.test(text)) {
    return "태그 조건의 키 또는 값이 비어 있거나 허용 형식을 벗어났습니다.";
  }
  if (/Blob (?:container preflight|write|read|listing|pointer .*?) failed/i.test(text)) {
    if (/AuthorizationPermissionMismatch/i.test(text)) {
      return "백업 Storage 컨테이너 접근 권한(Storage Blob Data Contributor)이 없거나 RBAC 전파 중입니다.";
    }
    if (/AuthorizationFailure|PublicNetworkAccess/i.test(text)) {
      return "백업 Storage Account의 네트워크 방화벽 또는 사설 엔드포인트(Private Endpoint) 설정에서 접근이 차단되었습니다.";
    }
    return `백업 Storage Blob 작업에 실패했습니다 (${text}).`;
  }
  if (/Storage DNS must resolve only to private addresses/i.test(text)) {
    return "Storage 주소가 공인 IP로 풀이되어 사설 엔드포인트 보안 정책에 의해 연결을 거부했습니다.";
  }
  if (/Storage DNS resolution failed/i.test(text)) {
    return "백업 Storage Account 도메인 이름을 DNS에서 풀이하지 못했습니다.";
  }
  if (/Cannot (?:initialize|acquire) scope lock|Backup scope lease was lost/i.test(text)) {
    return "백업 저장소 동시 실행 방지 잠금(Blob Lease)을 획득하지 못했거나 작업 중 잠금이 해제되었습니다.";
  }
  if (/An operation is already running/i.test(text)) {
    return "서버에서 이미 다른 백업·복원·관리 작업이 실행 중입니다.";
  }
  if (/Restore is disabled/i.test(text)) {
    return "현재 서버 환경 설정(ARMBACKUP_RESTORE_ENABLED=false)에서 복원·복제 쓰기가 비활성화되어 있습니다.";
  }
  if (/changed after review|changed before write|disappeared before write|appeared before write/i.test(text)) {
    return "계획 검토 이후 대상 또는 원본 리소스가 외부에서 변경되어 덮어쓰기 방지를 위해 작업을 중단했습니다.";
  }
  if (/expired/i.test(text)) {
    return "검토한 실행 계획의 유효 시간이 만료되어 적용하지 않았습니다.";
  }
  if (/post-write verification/i.test(text)) {
    return "Azure 리소스 쓰기는 완료되었으나 사후 형상 대조에서 일부 속성 차이가 감지되었습니다.";
  }
  if (/RequestDisallowedByPolicy|DisallowedByPolicy/i.test(text)) {
    return "구독 또는 관리 그룹에 할당된 Azure Policy 정책에 의해 요청이 거부되었습니다.";
  }
  if (/ScopeLocked/i.test(text)) {
    return "대상이나 상위 범위의 읽기 전용(ReadOnly) 잠금 때문에 Azure가 변경을 거부했습니다.";
  }
  if (/LinkedAuthorizationFailed/i.test(text)) {
    return "연결하려는 참조 리소스(서브넷·공용 IP·WAF·Key Vault 등)에 대한 관리 ID 권한이 부족합니다.";
  }
  if (/AuthorizationFailed|HTTP 403/i.test(text)) {
    return /^ARM HTTP 403/i.test(text)
      ? "ARM HTTP 403 권한 거부"
      : "Azure 리소스 또는 콘솔 요청에 대한 권한(RBAC 또는 허용 출처/IP)이 거부되었습니다.";
  }
  if (/StaticIPNotAvailable|SubnetIsFull/i.test(text)) {
    return "지정한 정적 사설 IP가 이미 사용 중이거나 대상 서브넷에 여유 주소가 없습니다.";
  }
  if (/DnsRecordInUse/i.test(text)) {
    return "지정한 공용 IP DNS 도메인 레이블이 해당 리전에서 이미 사용 중입니다.";
  }
  if (/ClientAuthenticationError|CredentialUnavailableError/i.test(text)) {
    return "서버의 Azure 관리 ID(Managed Identity) 또는 인증 자격 증명으로 토큰을 발급받지 못했습니다.";
  }
  return text;
}

export function summarizeJobError(job) {
  if (!job || typeof job !== "object") return "";
  const raw = String(job.error || "").trim();
  const translated = translateReasonFragment(raw);
  if (translated && translated !== raw) return translated;
  if (Array.isArray(job.captureFailures) && job.captureFailures.length) {
    const first = job.captureFailures[0];
    const name = shortResourceName(first.id) || "리소스";
    const sub = translateReasonFragment(first.error || "");
    return `리소스 ${job.captureFailures.length}개 캡처 실패 (${name}${sub ? ` · ${sub}` : ""})`;
  }
  if (job.failedResource?.name) {
    const reason = translateReasonFragment(job.failedResource.reason || "");
    return `'${job.failedResource.name}' 확인 실패${reason ? ` · ${reason}` : ""}`;
  }
  return translated || "서버 작업 중 오류가 발생했습니다.";
}

function decodeStateWarningItem(line) {
  const text = String(line || "").trim();
  if (/^Log Analytics:/i.test(text)) {
    const detail = text.replace(/^Log Analytics:\s*/i, "");
    return {
      badge: "로그 연동",
      badgeTone: "warning",
      name: "Log Analytics Workspace / DCR 점검 필요",
      meta: "백업 · 복원 · Storage 작업 이력은 정상 동작 (Fail-open)",
      detail: `${detail} — ARMBACKUP_LOG_* 환경 변수(Workspace ID/GUID, DCR 불변 ID, DCE 엔드포인트)와 관리 ID의 'Monitoring Metrics Publisher' · 'Log Analytics Reader' 역할을 확인하세요.`,
    };
  }
  if (/^Management Group:/i.test(text)) {
    const detail = text.replace(/^Management Group:\s*/i, "");
    return {
      badge: "상위 계층",
      badgeTone: "info",
      name: "Management Group 상위 계층 미표시",
      meta: "구독 · 리소스 그룹 단위 백업·복원에는 영향 없음",
      detail: `${detail} — 관리 그룹 계층 트리까지 표시하려면 관리 ID에 상위 관리 그룹의 'Management Group Reader' 역할이 필요합니다.`,
    };
  }
  if (/^Activity Log/i.test(text)) {
    const rgMatch = /^Activity Log \(([^)]+)\):\s*(.*)$/i.exec(text);
    const rgName = rgMatch?.[1] || "리소스 그룹";
    const detail = rgMatch?.[2] || text;
    return {
      badge: "변경 주체",
      badgeTone: "warning",
      name: `활동 로그 조회 제한 (${rgName})`,
      meta: "형상 비교 · 백업 · 복원 기능에는 영향 없음",
      detail: /2,000-event limit/i.test(detail)
        ? `조회 기간 내 활동 로그 이벤트가 2,000건을 초과하여 '${rgName}'의 일부 '최근 변경 주체' 표시가 생략되었습니다. 필요 시 ARMBACKUP_ACTIVITY_DAYS 값을 줄이세요.`
        : `${detail} — 활동 로그 읽기 권한(Reader) 또는 서비스 응답 상태를 확인하세요.`,
    };
  }
  if (/^Backup\s+\S+:/i.test(text)) {
    const runMatch = /^Backup\s+([^:]+):\s*(.*)$/i.exec(text);
    return {
      badge: "백업 무결성",
      badgeTone: "danger",
      name: `과거 백업 실행본 검증 제외 (${runMatch?.[1] || "실행본"})`,
      meta: "다른 검증된 정상 백업본은 그대로 사용 가능",
      detail: `${runMatch?.[2] || text} — 완료 표식(COMPLETE.json) 또는 SHA-256 해시가 일치하지 않아 복원 후보에서 자동 제외했습니다.`,
    };
  }
  if (/^Relations:/i.test(text)) {
    return {
      badge: "관계 그래프",
      badgeTone: "warning",
      name: "관계 그래프 사전 수집 미완료",
      meta: "다음 수집 주기 또는 복원 화면 진입 시 재확인",
      detail: text.replace(/^Relations:\s*/i, ""),
    };
  }
  return {
    badge: "경고",
    badgeTone: "warning",
    name: "상태 확인 주의 항목",
    meta: "현재 조회 범위 참고",
    detail: text,
  };
}

function buildJobBreakdown(job) {
  if (!job || typeof job !== "object") return { title: "", items: [] };
  const items = [];
  if (job.savePolicy) {
    items.push({
      badge: job.policySaved ? "완료" : "실패",
      badgeTone: job.policySaved ? "safe" : "danger",
      name: "1단계 · 백업 대상 설정 저장",
      meta: job.policySaved ? "저장소에 새 대상 정책이 정상 반영됨" : "대상 정책이 변경되지 않음 (이전 설정 유지)",
      detail: job.policySaved
        ? "입력한 리소스 종류·태그·허용 범위는 저장되었으며 다음 수동/예약 백업에도 유지됩니다."
        : "정책 유효성 검증 또는 저장소 쓰기 단계에서 중단되어 백업 실행 단계로 진입하지 않았습니다.",
    });
    items.push({
      badge: job.policySaved ? "실패" : "미실행",
      badgeTone: job.policySaved ? "danger" : "muted",
      name: `2단계 · 백업 실행 (${PHASE_LABELS[job.phase] || job.phase || "중단"})`,
      meta: job.selectionSummary
        ? `전체 조회 ${job.selectionSummary.inventoryCount ?? 0}개 · 조건 일치 ${job.selectionSummary.selectedCount ?? job.selectionSummary.matchedRootCount ?? 0}개`
        : "백업 단계에서 중단됨",
      detail: summarizeJobError(job),
    });
  }
  if (job.failedResource && typeof job.failedResource === "object") {
    const fr = job.failedResource;
    items.push({
      badge: "실패 대상",
      badgeTone: "danger",
      name: fr.name || shortResourceName(fr.resourceId) || "대상 리소스",
      meta: [
        fr.resourceType || "",
        fr.referencedBy ? `'${fr.referencedBy}'에서 참조됨` : "",
        fr.provisioningState ? `provisioningState=${fr.provisioningState}` : "",
      ].filter(Boolean).join(" · "),
      detail: translateReasonFragment(fr.reason || "") || fr.reason || "",
    });
  }
  if (Array.isArray(job.discoveryFailures) && job.discoveryFailures.length) {
    for (const df of job.discoveryFailures.slice(0, 10)) {
      items.push({
        badge: "ARG 실패",
        badgeTone: "danger",
        name: `Resource Graph 테이블: ${df.table || "Resources"}`,
        meta: df.subscriptionId ? `구독 ${df.subscriptionId}` : "",
        detail: translateReasonFragment(df.error || "") || df.error || "",
      });
    }
  }
  if (Array.isArray(job.captureFailures) && job.captureFailures.length) {
    for (const cf of job.captureFailures.slice(0, 15)) {
      items.push({
        badge: "캡처 실패",
        badgeTone: "danger",
        name: shortResourceName(cf.id) || cf.id || "리소스",
        meta: readableArmContext(cf.id || ""),
        detail: redactArmResourceIds(translateReasonFragment(cf.error || "") || cf.error || ""),
      });
    }
  }
  if (Array.isArray(job.steps) && job.steps.length) {
    const agentSteps = Array.isArray(job.agent?.steps) ? job.agent.steps : [];
    job.steps.forEach((step, idx) => {
      const st = STEP_STATUS_LABELS[step.status] || { label: step.status || "대기", tone: "muted" };
      const ag = agentSteps[idx];
      const lastFeedback = Array.isArray(ag?.feedback) && ag.feedback.length ? ag.feedback.at(-1) : null;
      items.push({
        badge: st.label,
        badgeTone: st.tone,
        name: `${idx + 1}. ${step.name || shortResourceName(step.resourceId)} (${step.mode || job.operationMode || "apply"})`,
        meta: [step.resourceType || "", step.revised ? "계획 자동 보정 재시도됨" : ""].filter(Boolean).join(" · "),
        detail: lastFeedback
          ? `[HTTP ${lastFeedback.httpStatus || "-"} · ${lastFeedback.code || ""}] ${lastFeedback.message || ""}`
          : "",
      });
    });
  }
  if (Array.isArray(job.verification?.diffs) && job.verification.diffs.length) {
    for (const diff of job.verification.diffs.slice(0, 10)) {
      items.push({
        badge: "사후 불일치",
        badgeTone: "warning",
        name: diff.path || "속성 경로",
        meta: shortResourceName(job.verification.resourceId || ""),
        detail: `목표값: ${diff.beforePresent ? JSON.stringify(diff.before) : "(없음)"} / 현재값: ${diff.afterPresent ? JSON.stringify(diff.after) : "(없음)"}`,
      });
    }
  }
  if (!items.length) return { title: "", items: [] };
  const title = job.savePolicy ? "단계별 실행 및 실패 지점"
    : Array.isArray(job.captureFailures) && job.captureFailures.length ? `캡처·검증 실패 리소스 (${job.captureFailures.length}건)`
      : Array.isArray(job.steps) && job.steps.length ? `리소스별 실행 단계 (${job.steps.length}건)`
        : "세부 실패 항목";
  return { title, items };
}

function classifyRootCause(combinedText, { level, details, job, diag, httpStatus }) {
  const hay = `${combinedText} ${diag?.armCode || ""} ${diag?.azureCode || ""} ${diag?.errorType || ""} ${(diag?.subCodes || []).join(" ")}`;

  // 1a. Partial backup success (healthy resources saved, failed items isolated)
  if (details?.kind === "backup-partial") {
    const capCount = Number(details.capturedCount ?? job?.result?.capturedCount ?? 0);
    const failCount = Number(details.failedCount ?? job?.result?.failedCount ?? (details.captureFailures?.length || 0));
    return {
      categoryLabel: "부분 백업 완료 · 실패 항목 격리",
      dialogTitle: "백업 부분 완료 상세 · 제외·실패 항목 안내",
      headline: `정상 확인된 리소스 ${capCount}개는 완료 표식·SHA-256 검증과 함께 보관되었으며, 오류가 발생한 ${failCount}개 항목만 이번 백업에서 제외되었습니다.`,
      safetyNote: `보관된 ${capCount}개 리소스는 즉시 비교·복원·복제에 사용할 수 있습니다. 실패한 ${failCount}개 항목의 이전 정상 백업본도 그대로 보존됩니다.`,
      safetyTone: "caution",
      causes: [
        "개별 리소스 1~2개의 조회 거부(HTTP 403), 진행 중인 배포(Updating/Deleting), 또는 참조 리소스 누락 때문에 나머지 정상 리소스의 백업까지 중단되지 않도록 실패 항목만 분리했습니다.",
      ],
      steps: [
        "아래 제외·실패 항목 목록에서 실패한 리소스 이름과 사유를 확인하세요.",
        "권한 부족(HTTP 403) 항목이라면 해당 리소스 그룹에 관리 ID의 'Reader' 역할을 부여하세요.",
        "변경 진행 중(Updating/Creating/Deleting)이었던 리소스는 Azure 배포 완료 후 다시 백업하면 포함됩니다.",
      ],
    };
  }

  // 1b. Partial bundle completion / portal TODOs
  if (details?.kind === "bundle-partial") {
    const todos = Array.isArray(details.portalTodos) ? details.portalTodos : [];
    const skipped = Array.isArray(details.omittedOrKept) ? details.omittedOrKept : [];
    return {
      categoryLabel: todos.length ? "포털 후속 설정 안내" : "속성 자동 제외 · 현재 값 유지 안내",
      dialogTitle: todos.length ? "복원·복제 완료 · 포털 후속 설정 상세" : "복원·복제 완료 · 제외·유지 속성 상세",
      headline: todos.length
        ? `복원·복제는 정상 완료되었으며, 사용자가 선택한 ${todos.length}건의 후속 설정을 Azure 포털에서 마무리해야 합니다.`
        : `복원·복제는 정상 완료되었으며, ARM 제약상 복원할 수 없거나 불변인 속성 ${skipped.length}건은 제외 또는 현재 값으로 유지했습니다.`,
      safetyNote: "대상 리소스의 프로비저닝 완료(Succeeded)와 사후 형상 검증을 마쳤습니다.",
      safetyTone: "safe",
      causes: todos.length
        ? ["복원·복제 설정 중 '완료 후 포털에서 직접 설정'으로 체크 해제한 항목(인증서 비밀값, 정적 IP, 백엔드 풀 대상 등)은 빈 상태 또는 동적 값으로 먼저 안전하게 배포되었습니다."]
        : ["업로드형 SSL 인증서 개인키(PFX)나 생성 후 변경할 수 없는 불변(Immutable) 속성은 Azure ARM 백업 원본만으로 덮어쓸 수 없어 자동으로 제외하거나 기존 값을 보존했습니다."],
      steps: todos.length
        ? [
          "아래 목록의 각 리소스와 설정 위치를 확인한 뒤 'Azure 포털에서 열기' 링크로 이동하세요.",
          "포털에서 해당 IP·백엔드 풀·인증서·연관 리소스를 연결하고 서비스 정상 응답을 확인하세요.",
          "후속 구성을 마친 뒤 [백업 현황]에서 새 백업을 실행해 최신 형상을 보관하는 것을 권장합니다.",
        ]
        : [
          "아래 제외·유지된 속성 경로와 사유를 확인하고 추가 수동 조치가 필요한 항목이 있는지 검토하세요.",
          "업로드형 PFX 인증서가 제외된 경우 Key Vault 인증서 연동 또는 포털 재업로드를 진행하세요.",
        ],
    };
  }

  // 2. State warnings collection
  if (details?.kind === "state-warnings" && Array.isArray(details.warnings) && details.warnings.length) {
    return {
      categoryLabel: "부분 조회 제한 · 환경 경고",
      dialogTitle: "상태 경고 상세 및 영향 범위",
      headline: `${details.warnings.length}건의 부가 조회·연동 경고가 감지되었습니다.`,
      safetyNote: "핵심 백업·형상 비교·복원·복제 및 Storage 작업 완료 기록 기능은 중단 없이 정상 동작합니다.",
      safetyTone: "caution",
      causes: [
        "상위 관리 그룹 조회 권한, 활동 로그 이벤트 한도, Log Analytics 연동 설정, 또는 손상된 과거 백업 실행본 중 일부에서 부분 제한이 발생했습니다.",
      ],
      steps: [
        "아래 항목별 안내에서 각 경고가 어떤 화면 정보에만 영향을 주는지 확인하세요.",
        "권한 또는 환경 변수 조치가 필요한 항목(Log Analytics DCR/GUID, Management Group Reader 등)을 점검한 뒤 '새로고침'을 실행하세요.",
      ],
    };
  }

  // 3. Current-only resources
  if (details?.kind === "current-only") {
    const count = Array.isArray(details.extras) ? details.extras.length : 0;
    return {
      categoryLabel: "기준 백업 외 현재 리소스",
      dialogTitle: "선택한 기준 백업에 없는 현재 자원 상세",
      headline: `현재 조회된 Azure 리소스 중 선택한 비교 기준 백업 시점에는 포함되지 않았던 리소스가 ${count}개 있습니다.`,
      safetyNote: "Configuration Vault는 백업에 없던 현재 리소스를 절대 자동 삭제하지 않습니다.",
      safetyTone: "safe",
      causes: [
        "기준 백업이 생성된 이후에 새로 배포된 리소스이거나, 당시 [백업 대상] 정책 범위·태그·종류 조건에서 제외되어 있던 리소스입니다.",
      ],
      steps: [
        "아래 목록에서 새로 추가된 정상 리소스인지, 임시/드리프트 리소스인지 확인하세요.",
        "앞으로 보호 대상에 포함해야 하는 리소스라면 [백업 대상]에서 범위를 확인한 뒤 새 백업을 실행하세요.",
      ],
    };
  }

  // 4. Storage explorer truncated warning
  if (details?.kind === "storage-truncated") {
    return {
      categoryLabel: "저장소 조회 한도 안내",
      dialogTitle: "저장소 Blob 집계 한도 상세 안내",
      headline: "컨테이너 내 Blob 개수가 많아 단일 요청 안전 한도까지만 우선 집계했습니다.",
      safetyNote: "실제 저장된 백업 파일은 누락 없이 모두 보관되어 있으며 백업·복원 동작에는 영향이 없습니다.",
      safetyTone: "safe",
      causes: [
        "대규모 컨테이너에서 브라우저·서버 응답 지연을 막기 위해 한 번에 스캔하는 최대 Blob 수를 제한하고 있습니다.",
      ],
      steps: [
        "왼쪽 디렉터리 계층에서 특정 백업 폴더(예: runs/<실행ID> 또는 console/jobs)를 선택한 뒤 하위 경로 단위로 정밀 조회하세요.",
        "오래된 불필요 백업을 정리하려면 [관리] 화면의 보관 정책 및 정리 기능을 검토하세요.",
      ],
    };
  }

  // 5. Policy matched 0 workloads (very common cause of "대상 저장 완료 · 백업 실패"!)
  if (/No current workloads match the saved target policy/i.test(hay)) {
    const sum = job?.selectionSummary;
    return {
      categoryLabel: "백업 대상 조건 불일치 (0건)",
      dialogTitle: job?.savePolicy ? "백업 실패 상세 진단 · 대상 설정은 저장됨" : "백업 실패 상세 진단 · 일치 대상 없음",
      headline: "저장한 백업 대상 조건(리소스 종류 ∩ 태그 조건 ∩ 허용 범위)에 해당하는 현재 Azure 리소스가 0개여서 백업을 생성하지 않았습니다.",
      safetyNote: job?.policySaved
        ? "입력한 백업 대상 설정은 저장소에 정상 저장되었습니다. 다만 0개짜리 빈 백업을 성공으로 오인하지 않도록 백업 실행만 중단했습니다."
        : "기존 백업과 Azure 리소스에는 아무 변경도 발생하지 않았습니다.",
      safetyTone: "caution",
      causes: [
        sum
          ? `현재 범위에서 조회된 지원 리소스 총 ${sum.inventoryCount ?? 0}개 중 선택 조건(종류 ${sum.typeCount ?? 0}개 · 범위 ${sum.scopeCount ?? 0}개 · 태그 조건 ${sum.tagCount ?? 0}개)을 모두 만족하는 리소스가 0개입니다.`
          : "선택한 리소스 종류가 허용된 구독·리소스 그룹 안에 실제로 존재하지 않거나, 추가한 태그 조건(AND 결합)과 대소문자/값이 일치하지 않습니다.",
        "태그 조건을 여러 개 추가한 경우 모든 태그 조건을 동시에 만족해야 대상에 포함됩니다.",
      ],
      steps: [
        "[백업 대상] 화면 오른쪽의 '다음 백업의 예상 대상' 숫자가 1개 이상인지 먼저 확인하세요.",
        "01 '수집할 리소스 종류'에 실제 배포된 리소스 종류가 체크되어 있는지 확인하세요.",
        "02 '태그 조건'에 오타나 불필요한 조건이 없는지 확인하고, 테스트 시 태그 조건을 잠시 비워 예상 대상 수가 늘어나는지 확인하세요.",
        "03 '허용된 리소스 체계'에서 리소스가 들어 있는 구독 또는 리소스 그룹이 선택되어 있는지 확인한 뒤 다시 '대상 저장 후 백업'을 실행하세요.",
      ],
      quickAction: { label: "백업 대상 설정 확인", hash: "#settings" },
    };
  }

  // 6. In-progress provisioningState during backup or restore
  if (/Official backup requires a stable|Official backup dependency is not stably provisioned|still provisioning|Resource group is not in a stable state/i.test(hay)) {
    const fr = job?.failedResource;
    return {
      categoryLabel: "리소스 변경 작업 진행 중",
      dialogTitle: job?.savePolicy ? "백업 실패 상세 진단 · 대상 설정은 저장됨" : "리소스 변경 진행 중 상세 진단",
      headline: fr?.name
        ? `리소스 '${fr.name}'가 현재 Azure에서 변경 작업 중('${fr.provisioningState || "진행 중"}')이어서 수집하지 못했습니다.`
        : "선택한 모든 대상 리소스가 현재 변경 중(Updating/Creating/Deleting)이어서 백업을 완료하지 못했습니다.",
      safetyNote: job?.policySaved
        ? "백업 대상 설정은 정상 저장되었습니다. 프로비저닝 실패(Failed) 상태인 정적 리소스는 정상 백업되지만, 실시간 변경 중(Updating/Deleting)인 불완전 상태는 안전을 위해 건너뜁니다."
        : "실시간 변경 중인 불완전 형상을 덮어쓰지 않고 중단했습니다.",
      safetyTone: "caution",
      causes: [
        "Azure에서 배포·수정·삭제가 실시간 진행 중인 리소스(Updating/Creating/Deleting)는 조회 시점마다 형상이 달라질 수 있어 완료될 때까지 대기해야 합니다.",
      ],
      steps: [
        "Azure 포털에서 해당 리소스의 진행 중인 배포 작업이 완료(Succeeded 또는 정지 상태)될 때까지 1~3분 기다린 뒤 다시 실행하세요.",
        "여러 리소스를 함께 백업하면 변경 중인 항목만 건너뛰고 나머지 리소스는 정상 백업됩니다.",
      ],
    };
  }

  // 7. Storage RBAC / Private Endpoint / DNS / Lease issues
  if (/AuthorizationPermissionMismatch|Blob (?:container preflight|write|read|listing|pointer)|Storage HTTP 403|Storage DNS|PublicNetworkAccessNotPermitted|scope lock|scope lease/i.test(hay)) {
    const isNetwork = /AuthorizationFailure|PublicNetworkAccess|Storage DNS/i.test(hay);
    const isLease = /scope lock|scope lease|LeaseAlreadyPresent|409/i.test(hay);
    if (isLease) {
      return {
        categoryLabel: "저장소 동시 실행 잠금 충돌",
        dialogTitle: "백업 저장소 잠금(Lease) 상세 진단",
        headline: "백업 컨테이너의 동시 실행 방지 잠금(Blob Lease)이 이미 사용 중이거나 갱신에 실패했습니다.",
        safetyNote: "중복 쓰기로 인한 백업 손상을 막기 위해 작업을 안전하게 중단했습니다.",
        safetyTone: "caution",
        causes: [
          "다른 수동/예약 백업, 복원, 또는 백그라운드 수집 작업이 동시에 저장소 잠금을 보유하고 있거나 직전 비정상 종료된 잠금(최대 60초)이 아직 만료되지 않았습니다.",
        ],
        steps: [
          "진행 중인 다른 작업이 있는지 상단 진행 알림과 [로그] → '작업 완료 기록' 탭에서 확인하세요.",
          "약 1분 뒤 다시 시도하고, 계속 반복되면 Storage Account 연결 지연을 점검하세요.",
        ],
      };
    }
    if (isNetwork) {
      return {
        categoryLabel: "Storage 사설 네트워크 · 방화벽 차단",
        dialogTitle: "백업 저장소 네트워크 연결 상세 진단",
        headline: "백업 Storage Account로의 사설 네트워크 경로(Private Endpoint / DNS / 방화벽)가 차단되었습니다.",
        safetyNote: "저장소에 접근하지 못해 변경 작업은 실행되지 않았습니다.",
        safetyTone: "danger",
        causes: [
          "Storage Account가 공용 네트워크 차단(PublicNetworkAccess=Disabled)으로 구성된 상태에서 App Service VNet 통합, Private Endpoint, 또는 Private DNS Zone(privatelink.blob.core.windows.net) 설정이 누락·불일치했을 가능성이 큽니다.",
        ],
        steps: [
          "App Service [네트워킹]에서 VNet 통합(Outbound VNet Integration)이 연결되어 있는지 확인하세요.",
          "Storage Account의 Private Endpoint 연결 상태가 'Approved'인지, 연결된 VNet에 'privatelink.blob.core.windows.net' Private DNS Zone이 링크되어 사설 IP(10.x/172.x/192.168.x)로 풀이되는지 확인하세요.",
          "Storage Account [네트워킹] 방화벽 설정과 ARMBACKUP_STORAGE_ACCOUNT / ARMBACKUP_STORAGE_URL 설정값을 확인하세요.",
        ],
      };
    }
    return {
      categoryLabel: "Storage RBAC 권한 부족",
      dialogTitle: "백업 저장소 권한(RBAC) 상세 진단",
      headline: "App Service 관리 ID에 백업 Storage 컨테이너를 읽고 쓸 권한이 부족합니다.",
      safetyNote: "권한 거부로 중단되었으며 기존 데이터 손상은 없습니다.",
      safetyTone: "danger",
      causes: [
        "구독의 일반 'Contributor(기여자)' 역할에는 Blob 데이터 평면 읽기·쓰기 권한이 포함되지 않습니다.",
        "App Service에 연결된 관리 ID(사용자 할당 관리 ID 우선 참조, 미연결 시 시스템 할당 관리 ID)에 'Storage Blob Data Contributor' 역할이 없거나 방금 부여해 아직 전파 중일 수 있습니다.",
      ],
      steps: [
        "Azure 포털 → 백업 Storage Account(또는 컨테이너) → [액세스 제어(IAM)]에서 App Service의 관리 ID에 'Storage Blob Data Contributor' 역할이 할당되어 있는지 확인하세요.",
        "역할을 방금 추가했다면 Azure RBAC 전파(보통 5~10분)를 기다린 뒤 '상태 다시 확인'을 눌러 주세요.",
        "App Service [ID(Identity)] 블레이드에 의도한 사용자 할당 관리 ID(umi-...)가 정상 연결되어 있는지 확인하세요.",
      ],
    };
  }

  // 8. Authentication / Session 401 / Key Vault unresolved / Managed Identity failure
  if (httpStatus === 401 || /로그인 세션|로그인 페이지로 이동|Sign in required/i.test(hay)) {
    return {
      categoryLabel: "운영자 로그인 세션 만료 (HTTP 401)",
      dialogTitle: "로그인 세션 확인 필요",
      headline: "운영자 로그인 세션이 만료되었거나 확인할 수 없습니다.",
      safetyNote: "요청은 실행되지 않았으며 다시 로그인하면 계속 작업할 수 있습니다.",
      safetyTone: "safe",
      causes: [
        "일정 시간 미사용으로 세션이 만료되었거나, App Service 재시작·새 배포로 인해 서버의 인메모리 세션이 초기화되었습니다.",
      ],
      steps: [
        "'다시 로그인' 버튼을 눌러 운영자 계정으로 로그인하세요.",
        "로그인 직후에도 같은 현상이 반복되면 지정된 HTTPS 기본 도메인으로 접속했는지, 브라우저 쿠키 차단이 없는지 확인하세요.",
      ],
    };
  }
  if (/keyvault_unresolved|Key Vault password reference/i.test(hay)) {
    return {
      categoryLabel: "Key Vault 비밀 참조 미해결",
      dialogTitle: "Key Vault 자격 증명 참조 점검 안내",
      headline: "App Service가 Key Vault의 관리자 비밀번호 비밀값을 아직 읽지 못했습니다.",
      safetyNote: "비밀값이 확인되기 전까지 로그인이 안전하게 보류됩니다.",
      safetyTone: "caution",
      causes: [
        "App Service 관리 ID에 Key Vault의 'Key Vault Secrets User' 역할이 없거나, 권한 부여 후 웹앱이 아직 참조를 새로 고치지 않았습니다.",
      ],
      steps: [
        "Key Vault [액세스 제어(IAM)]에서 관리 ID에 'Key Vault Secrets User' 역할을 확인하세요.",
        "권한 부여 후 App Service를 재시작하거나 ARMBACKUP_AUTH_PASSWORD_HASH 직접 해시 구성을 확인하세요.",
      ],
    };
  }
  if (/ClientAuthenticationError|CredentialUnavailableError|managed_identity/i.test(hay)) {
    return {
      categoryLabel: "Azure 관리 ID 인증 실패",
      dialogTitle: "서버 Azure 관리 ID(Managed Identity) 상세 진단",
      headline: "서버가 Azure 관리 ID로 인증 토큰을 발급받지 못했습니다.",
      safetyNote: "Azure API 호출 전 인증 단계에서 중단되어 리소스 변경은 없습니다.",
      safetyTone: "danger",
      causes: [
        "App Service에 사용자 할당 관리 ID(UAMI)와 시스템 할당 관리 ID(SAMI)가 모두 연결되어 있지 않거나, ARMBACKUP_MANAGED_IDENTITY_CLIENT_ID에 지정한 ID가 웹앱에 할당되지 않았습니다.",
      ],
      steps: [
        "Azure 포털 → App Service → [ID(Identity)] 메뉴에서 사용자 할당 관리 ID(umi-...) 또는 시스템 할당 관리 ID가 연결(On/Added)되어 있는지 확인하세요.",
        "환경 변수 ARMBACKUP_MANAGED_IDENTITY_CLIENT_ID / RESOURCE_ID를 수동 지정한 경우 실제 연결된 관리 ID와 일치하는지 확인하세요 (비워 두면 연결된 UAMI → SAMI 순으로 자동 탐색합니다).",
      ],
    };
  }

  // 9. Console origin / session token 403 vs Azure ARM RBAC 403
  if (/Console session is missing or expired|Only the configured console origin|Only this loopback origin|approved tenant operator/i.test(hay)
      || (httpStatus === 403 && !/ARM HTTP 403|AuthorizationFailed|LinkedAuthorizationFailed/i.test(hay))) {
    const isCsrfSession = /Console session is missing or expired/i.test(hay);
    return {
      categoryLabel: isCsrfSession ? "콘솔 탭 세션 갱신 필요" : "콘솔 접근 제어 차단 (HTTP 403)",
      dialogTitle: isCsrfSession ? "페이지 새로고침 필요 안내" : "콘솔 접근 거부(HTTP 403) 상세 진단",
      headline: isCsrfSession
        ? "서버 재시작 또는 재배포로 인해 현재 열려 있던 브라우저 탭의 세션 토큰이 만료되었습니다."
        : "현재 접속 주소·IP 또는 계정 권한이 콘솔 보안 정책에서 거부되었습니다.",
      safetyNote: "요청은 실행되지 않았습니다.",
      safetyTone: "safe",
      causes: isCsrfSession
        ? ["페이지를 열어 둔 상태에서 App Service가 재시작되면 위조 요청 방지를 위해 새 세션 토큰이 발급됩니다."]
        : ["지정된 WEBSITE_HOSTNAME 외 다른 주소로 접속했거나, App Service 네트워킹 IP 제한 규칙 또는 인증 프록시(EasyAuth)에서 차단되었습니다."],
      steps: isCsrfSession
        ? ["'페이지 새로고침'을 눌러 새 콘솔 세션 토큰을 받아 다시 시도하세요."]
        : [
          "지정된 공식 App Service HTTPS 주소로 접속했는지 확인하세요.",
          "App Service [네트워킹] → 인바운드 트래픽(액세스 제한)에 현재 접속 공인 IP가 허용되어 있는지 확인하세요.",
        ],
    };
  }

  // 10. Azure ARM RBAC 403 (AuthorizationFailed / LinkedAuthorizationFailed / Required related resource 403)
  if (/LinkedAuthorizationFailed|AuthorizationFailed|ARM HTTP 403|InsufficientAccessError/i.test(hay)) {
    const isLinked = /LinkedAuthorizationFailed/i.test(hay);
    return {
      categoryLabel: isLinked ? "연결(참조) 리소스 권한 부족" : "Azure ARM RBAC 권한 부족",
      dialogTitle: job?.savePolicy ? "백업 실패 상세 진단 · Azure 권한 부족" : "Azure RBAC 권한 거부 상세 진단",
      headline: isLinked
        ? "대상 리소스가 연결하려는 다른 리소스(서브넷·공용 IP·WAF·Key Vault 등)에 대한 관리 ID 권한이 부족합니다."
        : "App Service 관리 ID에 해당 Azure 범위 또는 리소스에 대한 작업 권한(RBAC)이 부족합니다.",
      safetyNote: job?.writeAttempted
        ? "일부 선행 단계 쓰기가 시도되었을 수 있으니 아래 단계별 실행 내역과 안전 백업을 반드시 확인하세요."
        : (job?.policySaved ? "백업 대상 설정은 저장되었으나 Azure 조회 권한 부족으로 백업이 중단되었습니다." : "권한 거부로 중단되었으며 리소스 변경은 없습니다."),
      safetyTone: job?.writeAttempted ? "danger" : "caution",
      causes: [
        isLinked
          ? "복원·복제 대상 리소스 그룹의 권한만 있고, 참조하는 공유 VNet/서브넷이나 공용 IP가 속한 다른 리소스 그룹/구독에 권한이 없을 때 발생합니다."
          : "조회·백업에는 대상 구독(또는 허용 리소스 그룹)의 'Reader(독자)' 역할이 필요하며, 복원·복제에는 해당 리소스를 생성·수정할 수 있는 역할(예: 'Contributor' 또는 'Network Contributor')이 필요합니다.",
      ],
      steps: [
        "Azure 포털 → 대상 구독 또는 리소스 그룹 → [액세스 제어(IAM)]에서 App Service 관리 ID(UAMI 우선)에 필요한 역할(백업: Reader / 복원·복제: Contributor 등)이 할당되어 있는지 확인하세요.",
        isLinked
          ? "공유 VNet/서브넷·WAF 정책·공용 IP가 별도 공용 리소스 그룹에 있다면 해당 리소스 그룹에도 네트워크 연결 권한(Network Contributor 등)을 부여하거나 다른 대상 서브넷으로 바인딩하세요."
          : "특정 리소스 그룹에만 권한이 부여된 환경이라면 [백업 대상]에서 구독 전체 대신 권한이 있는 리소스 그룹만 선택하세요.",
        "백업 중 다른 리소스 그룹의 연관 리소스 조회에서 403이 발생했다면 아래 '세부 실패 항목'에서 어떤 연관 리소스에서 거부되었는지 확인하세요.",
      ],
    };
  }

  // 11. Azure Policy denial
  if (/RequestDisallowedByPolicy|DisallowedByPolicy/i.test(hay)) {
    return {
      categoryLabel: "Azure Policy 정책 차단",
      dialogTitle: "Azure Policy 정책 거부 상세 진단",
      headline: "구독 또는 관리 그룹에 적용된 Azure Policy 거버넌스 규칙이 해당 요청을 차단했습니다.",
      safetyNote: job?.writeAttempted
        ? "정책 차단 이전 단계에서 일부 동반 리소스가 생성되었을 수 있으니 아래 단계별 내역을 확인하세요."
        : "정책에 의해 요청이 거부되어 대상 리소스는 변경되지 않았습니다.",
      safetyTone: job?.writeAttempted ? "danger" : "caution",
      causes: [
        "조직 랜딩존의 Azure Policy(허용 리전 제한, 리소스 명명 규칙, 필수 태그 누락, 공인 IP 생성 금지, 특정 SKU 제한 등) 조건을 만족하지 못했습니다.",
      ],
      steps: [
        "Azure 포털 → 대상 구독/리소스 그룹 → [활동 로그(Activity Log)] 또는 [정책(Policy)]에서 실패 시각의 'RequestDisallowedByPolicy' 상세 항목과 정책 이름을 확인하세요.",
        "복제 설정에서 허용된 리전·명명 규칙(접두사/접미사/직접 입력)·사설 서브넷 바인딩으로 값을 조정하거나, 공용 IP 동반 복제를 제외하고 다시 계획을 검토하세요.",
      ],
    };
  }

  // 12. Post-write verification / partial bundle apply
  if (/post-write verification|Requested subset was applied|Bundle resource provisioning failed|Bundle resource provisioning timeout/i.test(hay) || job?.writeAttempted) {
    return {
      categoryLabel: "적용 중 오류 · 사후 검증 불일치",
      dialogTitle: "복원·복제 실행 실패 및 안전 점검 안내",
      headline: "Azure 리소스 쓰기 요청 이후 프로비저닝 실패, 시간 초과, 또는 목표 형상과의 부분 불일치가 감지되었습니다.",
      safetyNote: `중요: 실패는 자동 롤백을 의미하지 않습니다.${job?.safetyRunId ? ` 작업 직전 캡처한 안전 백업(${job.safetyRunId})이 보관되어 있습니다.` : " 실제 Azure 상태를 반드시 확인하세요."}`,
      safetyTone: "danger",
      causes: [
        diag?.armCode
          ? `Azure ARM 적용 중 '${diag.armCode}'${diag.target ? ` (대상 속성: ${diag.target})` : ""} 응답이 반환되었습니다.`
          : "Azure가 일부 속성을 기본값으로 변형했거나 백엔드·네트워크 제약으로 프로비저닝이 실패(Failed) 또는 지연되었습니다.",
      ],
      steps: [
        "아래 '리소스별 실행 단계'에서 이미 적용된 리소스와 실패한 리소스·속성 경로를 먼저 확인하세요.",
        "Azure 포털과 [백업 현황]의 '새로고침'으로 대상 리소스의 현재 실제 상태를 확인하세요.",
        job?.recoveryPending
          ? "복원·복제 화면에서 이어서 진행, 되돌리기, 그대로 두기 중 하나를 선택하세요. 고르기 전에는 아무것도 바꾸지 않습니다."
          : "안전 백업 시점과 현재 형상을 비교한 뒤 재적용 여부를 결정하세요.",
      ],
      quickAction: { label: "복원·복제 화면 열기", hash: "#restore" },
    };
  }

  // 13. IP / Subnet / DNS / Reference / Drift / Plan Expiration conflicts
  if (/StaticIPNotAvailable|SubnetIsFull|DnsRecordInUse|InvalidResourceReference|ResourceNotFound|ParentResourceNotFound|changed after review|changed before write|disappeared before write|appeared before write|expired|서브넷|정적 사설 IP|이름.*중복|바꿀 수 없는 필드/i.test(hay)) {
    return {
      categoryLabel: "리소스 충돌 · 사전 조건 불일치",
      dialogTitle: "복원·복제 사전 조건 및 충돌 상세 진단",
      headline: translateReasonFragment(combinedText),
      safetyNote: "사전 검증에서 차단되어 실제 Azure 리소스 덮어쓰기는 수행되지 않았습니다.",
      safetyTone: "safe",
      causes: [
        "계획을 검토한 뒤 실제 Azure 리소스가 외부에서 변경되었거나, 지정한 정적 사설 IP·DNS 도메인 레이블·서브넷/참조 리소스가 대상 환경과 충돌합니다.",
      ],
      steps: [
        "계획 만료 또는 외부 변경(Drift)인 경우 '새로고침'으로 최신 상태를 불러온 뒤 복원·복제 계획을 다시 생성하세요.",
        "사설 IP·DNS 레이블 충돌인 경우 복원·복제 설정에서 사용 가능한 다른 값으로 변경하거나 체크박스를 해제해 '완료 후 포털에서 설정'으로 전환하세요.",
        "참조 리소스(VNet/서브넷/공용 IP/Key Vault 비밀) 오류인 경우 대상 구독·리전의 유효한 리소스로 바인딩을 다시 선택하세요.",
      ],
    };
  }

  // 14. Incomplete backup / ARG discovery failure
  if (/Backup is incomplete|Bundle backup is incomplete|ARG discovery failed|Official backup source cannot be confirmed|Required related resource cannot be confirmed/i.test(hay)) {
    return {
      categoryLabel: "백업 수집 · 무결성 검증 실패",
      dialogTitle: job?.savePolicy ? "백업 실패 상세 진단 · 대상 설정은 저장됨" : "백업 실패 상세 진단",
      headline: summarizeJobError(job) || translateReasonFragment(combinedText),
      safetyNote: job?.policySaved
        ? "입력한 백업 대상 설정은 저장소에 정상 반영되었습니다. 일부 리소스가 누락된 불완전 스냅샷을 정상 백업으로 표시하지 않도록 완료 표식 생성을 보류했습니다."
        : "기존 정상 백업본은 그대로 보존되며 불완전한 실행본은 복원 기준에서 자동 제외됩니다.",
      safetyTone: "caution",
      causes: [
        "선택된 주 리소스 또는 자동 동반 수집 대상(연관 공용 IP·WAF·백엔드 풀 등) 중 하나 이상에서 권한 거부(403), 리소스 삭제/이동, 프로비저닝 미완료, 또는 Resource Graph 조회 오류가 발생했습니다.",
      ],
      steps: [
        "아래 '캡처·검증 실패 리소스' 또는 '세부 실패 항목'에서 정확히 어떤 리소스와 오류 코드에서 실패했는지 확인하세요.",
        "실패 사유가 HTTP 403 권한 오류라면 해당 리소스가 속한 리소스 그룹에도 관리 ID의 'Reader' 역할을 부여하세요.",
        "실패 사유가 삭제 중이거나 비정상 상태인 리소스라면 Azure 포털에서 상태를 정리하거나 [백업 대상] 범위를 조정한 뒤 다시 백업하세요.",
      ],
    };
  }

  // 15. Background collection failed / delayed
  if (details?.kind === "collection" || /최근 수집 실패|수집이 지연되고 있습니다|저장본 무결성 오류/i.test(hay)) {
    return {
      categoryLabel: "백그라운드 상태 수집 지연·실패",
      dialogTitle: "백그라운드 수집 상태 상세 진단",
      headline: translateReasonFragment(combinedText),
      safetyNote: "마지막으로 검증된 정상 저장본을 화면에 유지하며, 오래된 데이터 기반의 오작동을 막기 위해 쓰기 작업만 일시 잠금됩니다.",
      safetyTone: "caution",
      causes: [
        "호스팅 환경의 백그라운드 수집기가 Azure API 응답 지연, 관리 ID 권한 미전파, 또는 Storage 연결 오류로 최근 주기의 스냅샷을 갱신하지 못했습니다.",
      ],
      steps: [
        "'새로고침'을 눌러 최신 목록 및 수집 완료 여부를 즉시 다시 확인하세요.",
        "계속 실패 상태라면 관리 ID의 구독 'Reader' 및 Storage 'Storage Blob Data Contributor' 권한을 점검하세요.",
        "App Service 로그 스트림에서 'snapshot_collection_failed' 이벤트의 ErrorCode를 확인하세요.",
      ],
    };
  }

  // 16. Log Analytics query failure
  if (details?.kind === "logs-error" || /Log query|Log Analytics/i.test(hay)) {
    return {
      categoryLabel: "Log Analytics 조회 오류",
      dialogTitle: "Log Analytics 로그 조회 상세 진단",
      headline: "지정된 Log Analytics Workspace에서 실행 로그를 조회하지 못했습니다.",
      safetyNote: "백업·복원·복제 동작에는 영향이 없으며, '작업 완료 기록' 탭에서 Storage에 보관된 영속 작업 이력을 바로 확인할 수 있습니다.",
      safetyTone: "safe",
      causes: [
        "Workspace에 아직 ArmBackup_CL 사용자 지정 테이블이 생성·수집되지 않았거나, 관리 ID에 해당 Workspace의 'Log Analytics Reader' 권한이 없거나, ARMBACKUP_LOG_WORKSPACE_GUID 설정이 실제 Workspace의 고객 ID(GUID)와 다를 수 있습니다.",
      ],
      steps: [
        "당장 작업 결과를 확인하려면 옆의 '작업 완료 기록' 탭을 선택하세요.",
        "Log Analytics 연동이 필요한 경우 Workspace의 'Log Analytics Reader' 역할과 DCR의 'Monitoring Metrics Publisher' 역할, 그리고 Workspace GUID 설정값을 확인하세요.",
      ],
      quickAction: { label: "로그 화면 열기", hash: "#logs" },
    };
  }

  // 17. Network / Timeout / Module load / Transport error
  if (details?.kind === "transport-error" || details?.kind === "module-load"
      || /서버 응답을 확인하지 못했습니다|화면 모듈을 불러오지 못했습니다|대기가 길어졌습니다|Timeout|AbortError|ConnectionError|transport exhausted/i.test(hay)) {
    return {
      categoryLabel: "네트워크 지연 · 응답 미확인",
      dialogTitle: "통신 지연 및 작업 상태 확인 안내",
      headline: "서버 또는 Azure 엔드포인트와의 응답이 지연되었거나 연결이 일시 중단되었습니다.",
      safetyNote: "주의: 이미 제출한 백업·복원·복제 작업은 서버 백그라운드에서 계속 진행 중일 수 있습니다. 응답 미수신이 작업 실패나 취소를 뜻하지 않습니다.",
      safetyTone: "caution",
      causes: [
        "사설망/방화벽 순단, App Service 재시작·콜드 스타트, 또는 대규모 리소스 조회로 인해 브라우저 대기 시간을 초과했습니다.",
      ],
      steps: [
        "방금 백업·복원·복제를 실행했다면 중복 실행하지 말고 먼저 '상태 다시 확인' 또는 [로그] → '작업 완료 기록'에서 작업 진행 여부를 확인하세요.",
        "단순 조회나 화면 로딩 중 발생한 오류라면 네트워크 연결을 확인한 뒤 페이지를 새로고침하세요.",
      ],
    };
  }

  // 18. Default fallback (still structured and helpful!)
  return {
    categoryLabel: level === "warning" ? "운영 확인 필요" : "요청 처리 오류",
    dialogTitle: level === "warning" ? "경고 상세 및 점검 안내" : "오류 상세 및 트러블슈팅 안내",
    headline: translateReasonFragment(combinedText) || "요청을 처리하는 중 확인이 필요한 문제가 발생했습니다.",
    safetyNote: job?.writeAttempted
      ? "Azure 쓰기가 시도되었을 수 있으므로 실제 리소스 상태와 안전 백업을 확인하세요."
      : "성공으로 가정하지 않고 작업을 중단했으며 기존 백업 데이터는 보존됩니다.",
    safetyTone: level === "warning" ? "caution" : (job?.writeAttempted ? "danger" : "safe"),
    causes: [
      diag?.armCode || diag?.azureCode
        ? `서비스에서 오류 코드 '${diag.armCode || diag.azureCode}'${diag.httpStatus ? ` (HTTP ${diag.httpStatus})` : ""}를 반환했습니다.`
        : "입력 조건 검증, 대상 리소스 현재 상태, 또는 서버·권한 구성을 확인해야 합니다.",
    ],
    steps: [
      "아래 진단 메타데이터와 원문 메시지에서 실패한 작업 단계와 대상 이름을 확인하세요.",
      "'상태 다시 확인'으로 최신 상태를 갱신한 뒤 조건을 점검하고 다시 시도하세요.",
      "동일 오류가 반복되면 하단 '진단 정보 복사'로 상세 내용을 복사해 운영 로그와 대조하세요.",
    ],
  };
}

export function analyzeIssue(input = {}) {
  const level = ["error", "warning", "info", "success"].includes(input.level) ? input.level : "error";
  const message = String(input.message || "").trim();
  const details = input.details && typeof input.details === "object" ? input.details : {};
  const job = details.job && typeof details.job === "object" ? details.job : null;
  const diag = (details.diagnostics && typeof details.diagnostics === "object" ? details.diagnostics : null)
    || (job?.diagnostics && typeof job.diagnostics === "object" ? job.diagnostics : null);
  const workspace = (details.workspace && typeof details.workspace === "object" ? details.workspace : null)
    || (input.workspace && typeof input.workspace === "object" ? input.workspace : null);
  const timezone = input.timezone || details.timezone || "Asia/Seoul";
  const httpStatus = Number(details.httpStatus || diag?.httpStatus || 0) || 0;
  const combinedText = [message, details.serverError, job?.error].filter(Boolean).join("\n");

  const core = classifyRootCause(combinedText, { level, details, job, diag, httpStatus });

  let breakdownTitle = "";
  let breakdownItems = [];
  if (details.kind === "backup-partial") {
    const capFailures = Array.isArray(details.captureFailures) && details.captureFailures.length
      ? details.captureFailures
      : (Array.isArray(job?.captureFailures) ? job.captureFailures : []);
    breakdownTitle = `이번 백업에서 제외·실패한 항목 (${capFailures.length}건)`;
    breakdownItems = capFailures.slice(0, 20).map((cf) => ({
      badge: "백업 제외",
      badgeTone: "warning",
      name: shortResourceName(cf.id) || cf.id || "리소스",
      meta: readableArmContext(cf.id || ""),
      detail: redactArmResourceIds(translateReasonFragment(cf.error || "") || cf.error || ""),
    }));
  } else if (job) {
    const built = buildJobBreakdown(job);
    breakdownTitle = built.title;
    breakdownItems = built.items;
  } else if (details.kind === "state-warnings" && Array.isArray(details.warnings)) {
    breakdownTitle = `감지된 상태 경고 (${details.warnings.length}건)`;
    breakdownItems = details.warnings.map(decodeStateWarningItem);
  } else if (details.kind === "bundle-partial") {
    const todos = Array.isArray(details.portalTodos) ? details.portalTodos : [];
    const skipped = Array.isArray(details.omittedOrKept) ? details.omittedOrKept : [];
    breakdownTitle = todos.length
      ? `포털 후속 설정 및 자동 조정 항목 (${todos.length + skipped.length}건)`
      : `자동 제외 · 현재 값 유지 항목 (${skipped.length}건)`;
    breakdownItems = [
      ...todos.map((todo) => ({
        badge: "포털 설정",
        badgeTone: "info",
        name: `${todo.resource || "리소스"} · ${todo.title || todo.kind || "후속 설정"}`,
        meta: todo.target ? shortResourceName(todo.target) : "",
        detail: todo.portalGuide || "Azure 포털에서 직접 설정을 완료하세요.",
      })),
      ...skipped.map((item) => ({
        badge: CHANGE_KIND_LABELS[item.change] || item.change || "조정됨",
        badgeTone: "warning",
        name: `${item.resource || "리소스"} · ${item.path || "속성"}`,
        meta: "",
        detail: item.reason || "",
      })),
    ];
  } else if (details.kind === "current-only" && Array.isArray(details.extras)) {
    breakdownTitle = `기준 백업에 없는 현재 리소스 (${details.extras.length}건)`;
    breakdownItems = details.extras.slice(0, 30).map((res) => ({
      badge: "현재만 존재",
      badgeTone: "warning",
      name: res.name || shortResourceName(res.id),
      meta: res.typeLabel || res.type || "",
      detail: readableArmContext(res.id || ""),
    }));
  }

  const metaRows = [];
  const formattedAt = formatMoment(input.at || job?.finishedAt || job?.startedAt || details.finishedAt || Date.now(), timezone);
  if (formattedAt) metaRows.push({ label: "발생 시각", value: formattedAt });
  const opCode = job?.action
    ? (job.savePolicy ? "대상 저장 후 백업 (policy + backup)" : `${ACTION_LABELS[job.action] || job.action} (${job.action})`)
    : (details.operation || diag?.operation || "");
  if (opCode) metaRows.push({ label: "수행 작업", value: opCode, mono: Boolean(!job?.action) });
  const phaseRaw = job?.phase || diag?.phase || "";
  if (phaseRaw) {
    metaRows.push({ label: "실패 단계", value: `${PHASE_LABELS[phaseRaw] || phaseRaw} (${phaseRaw})` });
  }
  const codeParts = [
    httpStatus ? `HTTP ${httpStatus}` : "",
    diag?.armCode || diag?.azureCode || details.errorCode || job?.errorCode || "",
    ...(Array.isArray(diag?.subCodes) ? diag.subCodes : []),
  ].filter(Boolean);
  if (codeParts.length) {
    metaRows.push({ label: "상태 · 오류 코드", value: [...new Set(codeParts)].join(" · "), mono: true });
  }
  const targetInfo = diag?.target
    || job?.failedResource?.name
    || job?.currentResourceName
    || diag?.resourceName
    || shortResourceName(job?.targetResourceId || "");
  if (targetInfo) {
    metaRows.push({ label: "관련 대상 · 경로", value: targetInfo, mono: true });
  }
  if (Array.isArray(diag?.supportedApiVersions) && diag.supportedApiVersions.length) {
    metaRows.push({ label: "지원 API 버전", value: diag.supportedApiVersions.slice(0, 5).join(", "), mono: true });
  }
  if (job?.id || details.refreshId) {
    metaRows.push({ label: "작업 ID", value: job?.id || details.refreshId, mono: true });
  }
  if (job?.runId) {
    metaRows.push({ label: "백업 실행 ID", value: job.runId, mono: true });
  }
  if (job?.safetyRunId) {
    metaRows.push({ label: "안전 백업 ID", value: job.safetyRunId, mono: true });
  }
  if (Array.isArray(job?.appliedResources) && (job.totalCount || job.plannedResources?.length)) {
    const total = job.totalCount || job.plannedResources?.length || job.appliedResources.length;
    metaRows.push({
      label: "리소스 반영 현황",
      value: `적용 ${job.appliedResources.length}/${total}개 · 사후 검증 ${(job.verifiedResources || []).length}/${total}개`,
    });
  }
  if (workspace?.scope) {
    const scopeLabel = workspace.inventoryScope === "subscription"
      ? `${workspace.subscriptionName || "지정 구독"} (구독 범위)`
      : (workspace.resourceGroup ? `리소스 그룹 ${workspace.resourceGroup}` : redactArmResourceIds(workspace.scope));
    metaRows.push({ label: "작업 범위", value: scopeLabel });
  }

  const rawSource = [
    job?.error ? `[작업 오류 원문] ${redactArmResourceIds(job.error)}` : "",
    details.serverError && details.serverError !== job?.error ? `[서버 응답 원문] ${redactArmResourceIds(details.serverError)}` : "",
    redactArmResourceIds(message),
  ].filter(Boolean);
  const rawMessage = [...new Set(rawSource)].join("\n");

  const levelLabel = level === "error" ? "오류" : level === "warning" ? "경고" : "확인 안내";
  const copyLines = [
    `[Configuration Vault 진단 요약]`,
    `- 구분: ${levelLabel} · ${core.categoryLabel}`,
    `- 요약: ${core.headline}`,
    `- 안전 상태: ${core.safetyNote}`,
    ...metaRows.map((row) => `- ${row.label}: ${row.value}`),
    ``,
    `[추정 원인]`,
    ...core.causes.map((cause) => `- ${cause}`),
    ``,
    `[점검 순서]`,
    ...core.steps.map((step, index) => `${index + 1}. ${step}`),
    ...(breakdownItems.length ? [
      ``,
      `[${breakdownTitle}]`,
      ...breakdownItems.map((item) => `- [${item.badge}] ${item.name}${item.meta ? ` (${item.meta})` : ""}${item.detail ? `: ${item.detail}` : ""}`),
    ] : []),
    ...(rawMessage ? [``, `[원문 메시지]`, rawMessage] : []),
  ];

  return {
    level,
    levelLabel,
    categoryLabel: core.categoryLabel,
    dialogTitle: core.dialogTitle,
    headline: core.headline,
    safetyNote: core.safetyNote,
    safetyTone: core.safetyTone || "safe",
    causes: core.causes,
    steps: core.steps,
    breakdownTitle,
    breakdownItems,
    metaRows,
    rawMessage,
    quickAction: core.quickAction || null,
    copyText: copyLines.join("\n"),
  };
}

export function renderIssueDialogHtml(report, { esc = defaultEsc, icon = defaultIcon } = {}) {
  const toneIcon = report.level === "error" ? "alert" : report.level === "warning" ? "alert" : "info";
  const safetyIcon = report.safetyTone === "danger" ? "alert" : report.safetyTone === "caution" ? "info" : "shield";
  return `
    <div class="issue-detail-modal">
      <section class="issue-summary-card ${esc(report.level)}" aria-label="문제 요약">
        <div class="issue-summary-head">
          <span class="issue-badge ${esc(report.level)}">${icon(toneIcon)}${esc(report.levelLabel)}</span>
          <span class="issue-category">${esc(report.categoryLabel)}</span>
        </div>
        <p class="issue-headline">${esc(report.headline)}</p>
        <div class="issue-safety-note ${esc(report.safetyTone)}">${icon(safetyIcon)}<span>${esc(report.safetyNote)}</span></div>
      </section>

      <section class="issue-section" aria-label="추정 원인">
        <h3 class="issue-section-title">추정 원인</h3>
        <ul class="issue-cause-list">${report.causes.map((cause) => `<li>${esc(cause)}</li>`).join("")}</ul>
      </section>

      <section class="issue-section" aria-label="트러블슈팅 점검 순서">
        <h3 class="issue-section-title">트러블슈팅 점검 순서</h3>
        <ol class="procedure issue-steps">${report.steps.map((step) => `<li><span>${esc(step)}</span></li>`).join("")}</ol>
      </section>

      ${report.breakdownItems.length ? `
      <section class="issue-section" aria-label="${esc(report.breakdownTitle)}">
        <h3 class="issue-section-title">${esc(report.breakdownTitle)}</h3>
        <ul class="issue-breakdown-list">${report.breakdownItems.map((item) => `
          <li class="issue-breakdown-item">
            <div class="issue-breakdown-top">
              <span class="issue-step-pill ${esc(item.badgeTone || "muted")}">${esc(item.badge)}</span>
              <strong>${esc(item.name)}</strong>
              ${item.meta ? `<span class="issue-breakdown-meta">${esc(item.meta)}</span>` : ""}
            </div>
            ${item.detail ? `<p class="issue-breakdown-detail">${esc(item.detail)}</p>` : ""}
          </li>`).join("")}
        </ul>
      </section>` : ""}

      ${report.metaRows.length ? `
      <section class="issue-section" aria-label="진단 메타데이터">
        <h3 class="issue-section-title">진단 정보</h3>
        <dl class="result-meta issue-meta">${report.metaRows.map((row) => `
          <div><dt>${esc(row.label)}</dt><dd class="${row.mono ? "mono" : ""}">${esc(row.value)}</dd></div>`).join("")}
        </dl>
      </section>` : ""}

      ${report.rawMessage ? `
      <details class="plan-proof issue-raw">
        <summary>원문 메시지 보기</summary>
        <pre>${esc(report.rawMessage)}</pre>
      </details>` : ""}
    </div>`;
}

export async function copyDiagnosticText(text, doc = document) {
  const nav = doc.defaultView?.navigator || (typeof navigator !== "undefined" ? navigator : null);
  if (nav?.clipboard?.writeText) {
    await nav.clipboard.writeText(text);
    return true;
  }
  return false;
}

export function openStandaloneIssueDialog(doc, item) {
  const modal = doc?.querySelector?.("#app-dialog");
  const titleEl = doc?.querySelector?.("#dialog-title");
  const bodyEl = doc?.querySelector?.("#dialog-body");
  const actionsEl = doc?.querySelector?.("#dialog-actions");
  if (!modal || !titleEl || !bodyEl || !actionsEl) return false;
  const trigger = doc.activeElement;
  const report = analyzeIssue(item);
  titleEl.textContent = report.dialogTitle;
  bodyEl.innerHTML = renderIssueDialogHtml(report);
  actionsEl.replaceChildren();

  const copyBtn = doc.createElement("button");
  copyBtn.type = "button";
  copyBtn.className = "button";
  copyBtn.textContent = "진단 정보 복사";
  copyBtn.addEventListener("click", async () => {
    try {
      const ok = await copyDiagnosticText(report.copyText, doc);
      copyBtn.textContent = ok ? "복사됨" : "원문에서 직접 복사해 주세요";
    } catch {
      copyBtn.textContent = "원문에서 직접 복사해 주세요";
    }
  });

  const closeBtn = doc.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "button primary";
  closeBtn.textContent = "확인";
  const close = () => {
    modal.close?.();
    if (trigger && trigger.isConnected && typeof trigger.focus === "function") {
      trigger.focus({ preventScroll: true });
    } else {
      doc.querySelector?.("#notification-bell, #main")?.focus?.({ preventScroll: true });
    }
  };
  closeBtn.addEventListener("click", close);
  const headClose = doc.querySelector?.("#dialog-close");
  if (headClose && !headClose.dataset?.standaloneBound) {
    if (headClose.dataset) headClose.dataset.standaloneBound = "1";
    headClose.addEventListener("click", close);
  }
  actionsEl.append(copyBtn, closeBtn);
  if (modal.open) modal.close?.();
  modal.showModal?.();
  closeBtn.focus?.({ preventScroll: true });
  return true;
}
