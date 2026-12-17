// Microsoft Foundry Agent plan pipeline, live step-feedback revision tracker, and evolutionary memory inspector.

const REVISION_KIND_LABELS = {
  "api-version-upgrade": "API 버전 자동 업그레이드",
  "drop-readonly-field": "미지원·읽기전용 속성 제외",
  "keep-immutable-field": "불변 속성 현재 값 유지",
  "resolve-ip-conflict": "실시간 서브넷 사설 IP 충돌 해소",
  "resolve-dns-conflict": "공용 IP DNS 도메인 레이블 중복 해소",
  "stabilize-retry": "실시간 상태 확인 및 안정화 재시도",
};

const MEMORY_KIND_LABELS = {
  api_version_override: "Azure API 버전 진화",
  drop_field: "읽기 전용·비호환 속성 제외",
  immutable_field: "생성 후 불변 속성 학습",
  execution_insight: "복원·복제 수행 인사이트",
};

const STEP_STATE_META = {
  planned: { label: "계획됨", icon: "clock", cls: "state-planned" },
  skipped: { label: "변경 없음 생략", icon: "check", cls: "state-skipped" },
  running: { label: "수행 중", icon: "refresh", cls: "state-running" },
  applied: { label: "ARM 적용 완료", icon: "check", cls: "state-applied" },
  verifying: { label: "사후 검증 중", icon: "search", cls: "state-verifying" },
  succeeded: { label: "검증 완료", icon: "check", cls: "state-succeeded" },
  failed: { label: "실패", icon: "alert", cls: "state-failed" },
};

function engineBadgeHtml(agent, { esc, icon }) {
  const isFoundry = agent?.engineMode === "foundry-agent";
  const isRunbook = agent?.engineMode === "procedure-runbook";
  const label = isFoundry
    ? `Foundry Agent · ${agent.model || "gpt-4.1"}`
    : (isRunbook ? "절차 Runbook · LLM 미사용" : "적응형 제어 평면 에이전트");
  const loopTurns = Number(agent?.loopTurns) || 0;
  const harnessBadge = agent?.harnessVersion
    ? `<span class="count-pill agent-harness-pill">${icon("shield")}${esc(isFoundry && loopTurns > 0 ? `하네스 v${agent.harnessVersion} · 검증 ${loopTurns}회` : `하네스 v${agent.harnessVersion} · 스키마 검증됨`)}</span>`
    : "";
  return `<span class="agent-engine-badge ${isFoundry ? "is-foundry" : "is-adaptive"}">${icon(isRunbook ? "logs" : "spark")}${esc(label)}</span>${harnessBadge}`;
}

export function renderAgentPlanCard(agentPlan, {
  esc,
  icon,
  actions = [],
  clone = false,
  optionNotesBySource = null,
}) {
  if (!agentPlan || typeof agentPlan !== "object") return "";
  const steps = Array.isArray(agentPlan.steps) ? agentPlan.steps : [];
  const recalled = Array.isArray(agentPlan.recalledMemories) ? agentPlan.recalledMemories : [];
  const version = Number(agentPlan.planVersion) || 1;
  const actionByKey = new Map(
    (Array.isArray(actions) ? actions : []).map((act) => [String(act.resourceId || "").toLowerCase(), act]),
  );

  const recalledHtml = recalled.length
    ? `<details class="agent-memory-drawer">
        <summary>${icon("layers")}이전 실행에서 학습된 진화 메모리 ${recalled.length}건을 계획에 반영했습니다</summary>
        <ul class="agent-memory-list">
          ${recalled.map((mem) => `<li>
            <span class="relation-label placeholder">${esc(MEMORY_KIND_LABELS[mem.kind] || mem.kind)}</span>
            <strong>${esc(mem.resourceType || "")}</strong>
            <small>${esc(mem.summary || mem.reason || mem.apiVersion || mem.fieldPath || "")}</small>
          </li>`).join("")}
        </ul>
      </details>`
    : "";

  const fallbackHtml = agentPlan.fallbackReason
    ? `<p class="agent-fallback-note" role="note">${icon("info")}<span>Foundry 원격 호출 대신 로컬 적응형 계획 엔진으로 전환했습니다 (${esc(agentPlan.fallbackReason)}). 단계별 피드백 보정과 진화 메모리는 동일하게 동작합니다.</span></p>`
    : "";

  const tableHtml = steps.length
    ? `<div class="table-scroll plan-table-wrap">
        <table class="plan-table agent-step-table" aria-label="에이전트 리소스별 작업 계획 단계">
          <thead>
            <tr>
              <th class="plan-col-step">순서</th>
              <th class="plan-col-resource">대상 리소스 · 종류</th>
              <th class="plan-col-rationale">계획 근거 · 검증 기준</th>
              <th class="plan-col-op">작업</th>
            </tr>
          </thead>
          <tbody>
            ${steps.map((step) => {
              const meta = STEP_STATE_META[step.status] || STEP_STATE_META.planned;
              const opText = step.operation === "clone" ? "복제 생성" : (step.operation === "update" ? "업데이트" : "생성");
              const act = actionByKey.get(String(step.resourceId || "").toLowerCase());
              const targetName = step.name || act?.name || String(step.resourceId || "").split("/").at(-1);
              const srcId = String(step.sourceResourceId || act?.sourceResourceId || "");
              const srcKey = srcId.toLowerCase();
              const srcName = srcId.split("/").at(-1);
              const previewAttr = srcKey ? ` data-preview-for="${esc(srcKey)}"` : "";
              const mappingHtml = clone && srcName && srcName !== targetName
                ? `<span class="plan-item-mapping">${esc(srcName)} ${icon("arrow")} <strong${previewAttr}>${esc(targetName)}</strong></span>`
                : `<strong${previewAttr}>${esc(targetName)}</strong>`;
              const precond = Array.isArray(step.preconditions) && step.preconditions.length ? step.preconditions[0] : "";
              const optNote = optionNotesBySource instanceof Map ? optionNotesBySource.get(srcKey) : "";
              const checkParts = [
                optNote || "",
                precond ? `사전 점검: ${precond}` : "",
                step.verification ? `검증: ${step.verification}` : "",
              ].filter(Boolean).join(" · ");
              return `<tr class="agent-step-row ${meta.cls}" title="${esc(step.resourceId || "")}">
                <td class="plan-col-step"><span class="agent-step-num">${esc(step.step)}</span></td>
                <td class="plan-col-resource">
                  <div class="agent-step-ident">
                    ${mappingHtml}
                    <small>${esc(step.label || step.resourceType || "")} · API <code>${esc(step.apiVersion || "—")}</code></small>
                  </div>
                </td>
                <td class="plan-col-rationale">
                  <p class="agent-step-rationale">${esc(step.rationale || "")}</p>
                  ${checkParts ? `<small class="agent-step-check">${esc(checkParts)}</small>` : ""}
                </td>
                <td class="plan-col-op"><span class="relation-label ${step.risk === "medium" || step.risk === "high" ? "placeholder" : ""}">${esc(opText)}</span></td>
              </tr>`;
            }).join("")}
          </tbody>
        </table>
      </div>`
    : "";

  return `<div class="plan-subsection agent-plan-block" role="region" aria-label="Foundry 에이전트 동적 작업 계획">
    <div class="plan-subsection-head">
      <div class="plan-subsection-title-group">
        <h3 class="plan-subsection-title">단계별 실행 계획</h3>
        ${engineBadgeHtml(agentPlan, { esc, icon })}
        <span class="count-pill">계획 v${version}</span>
      </div>
      <button type="button" class="button small ghost" data-bundle="agent-memory">${icon("storage")}진화 메모리${recalled.length ? ` (${recalled.length})` : ""}</button>
    </div>
    ${agentPlan.strategy ? `<p class="agent-strategy-text">${esc(agentPlan.strategy)}</p>` : ""}
    ${fallbackHtml}
    ${recalledHtml}
    ${tableHtml}
  </div>`;
}

export function renderAgentExecutionPipeline(agent, { esc, icon, formatTime }) {
  if (!agent || typeof agent !== "object") return "";
  const steps = Array.isArray(agent.steps) ? agent.steps : [];
  const revisions = Array.isArray(agent.revisions) ? agent.revisions : [];
  const timeline = Array.isArray(agent.timeline) ? agent.timeline : [];
  const version = Number(agent.planVersion) || 1;

  const revisionHtml = revisions.length
    ? `<div class="agent-revisions-box" role="region" aria-label="단계별 피드백 기반 계획 수정 내역">
        <div class="agent-subhead">
          <strong>${icon("refresh")}피드백 취합 및 실시간 계획 수정 (${revisions.length}건 · 현재 v${version})</strong>
        </div>
        <ul class="agent-revision-list">
          ${revisions.map((rev) => `<li>
            <div class="agent-revision-top">
              <span class="side-badge status-warning">v${esc(rev.version)} · ${esc(REVISION_KIND_LABELS[rev.kind] || rev.kind)}</span>
              <small>${formatTime ? esc(formatTime(rev.at)) : ""}</small>
            </div>
            <strong>${esc(rev.summary || "")}</strong>
            <small>${esc(rev.reason || "")}</small>
          </li>`).join("")}
        </ul>
      </div>`
    : "";

  const stepsHtml = steps.length
    ? `<div class="table-scroll plan-table-wrap">
        <table class="plan-table agent-step-table is-live" aria-label="리소스별 실시간 수행 및 피드백 상태">
          <thead>
            <tr>
              <th class="plan-col-step">순서</th>
              <th class="plan-col-resource">대상 리소스 · API</th>
              <th class="plan-col-rationale">실시간 피드백 · 보정 내역</th>
              <th class="plan-col-op">상태</th>
            </tr>
          </thead>
          <tbody>
            ${steps.map((step) => {
              const meta = STEP_STATE_META[step.status] || STEP_STATE_META.planned;
              const feedbacks = Array.isArray(step.feedback) ? step.feedback : [];
              const lastFb = feedbacks.at(-1);
              const attemptText = Number(step.attempts) > 1 ? ` · 재시도 ${step.attempts}회` : "";
              const durText = typeof step.durationMs === "number" ? ` · ${(step.durationMs / 1000).toFixed(1)}s` : "";
              return `<tr class="agent-step-row ${meta.cls} ${step.revised ? "is-revised" : ""}">
                <td class="plan-col-step"><span class="agent-step-num">${esc(step.step)}</span></td>
                <td class="plan-col-resource">
                  <div class="agent-step-ident">
                    <strong>${esc(step.name || String(step.resourceId || "").split("/").at(-1))}</strong>
                    <small>${esc(step.label || step.resourceType || "")} · API <code>${esc(step.apiVersion || "—")}</code>${esc(attemptText)}${esc(durText)}</small>
                  </div>
                </td>
                <td class="plan-col-rationale">
                  ${step.revisionSummary ? `<small class="agent-step-revision-note">${icon("refresh")}계획 보정: ${esc(step.revisionSummary)}</small>` : ""}
                  ${lastFb ? `<small class="agent-step-feedback">[${esc(lastFb.code || lastFb.httpStatus)}] ${esc(lastFb.message || "")}</small>` : `<small class="agent-step-check">${esc(step.rationale || "수행 대기")}</small>`}
                </td>
                <td class="plan-col-op"><span class="agent-step-badge ${meta.cls}">${icon(meta.icon)}${esc(step.revised && step.status === "running" ? "계획 수정 재실행" : meta.label)}</span></td>
              </tr>`;
            }).join("")}
          </tbody>
        </table>
      </div>`
    : "";

  const timelineHtml = timeline.length > 1
    ? `<details class="agent-timeline-drawer">
        <summary>에이전트 판단·수행 타임라인 (${timeline.length}건)</summary>
        <ol class="agent-timeline-list">
          ${timeline.map((ev) => `<li>
            <span class="agent-timeline-time">${formatTime ? esc(formatTime(ev.at)) : ""}</span>
            <div><strong>${esc(ev.title || "")}</strong><small>${esc(ev.detail || "")}</small></div>
          </li>`).join("")}
        </ol>
      </details>`
    : "";

  return `<div class="agent-live-execution">
    <div class="agent-card-head">
      <div class="agent-card-title">
        ${engineBadgeHtml(agent, { esc, icon })}
        <span class="count-pill">${version > 1 ? `계획 v${version} (보정됨)` : `계획 v${version}`}</span>
      </div>
    </div>
    ${revisionHtml}
    ${stepsHtml}
    ${timelineHtml}
  </div>`;
}

export function renderAgentResultSummary(agent, { esc, icon }) {
  if (!agent || typeof agent !== "object") return "";
  const steps = Array.isArray(agent.steps) ? agent.steps : [];
  const revisions = Array.isArray(agent.revisions) ? agent.revisions : [];
  const newMemories = Array.isArray(agent.newMemories) ? agent.newMemories : [];
  const promotedProcs = Array.isArray(agent.promotedProcedures) ? agent.promotedProcedures : [];
  const evolvedBp = agent.evolvedBlueprint && typeof agent.evolvedBlueprint === "object" ? agent.evolvedBlueprint : null;
  const version = Number(agent.planVersion) || 1;

  const promotedHtml = promotedProcs.length
    ? `<div class="agent-evolved-box">
        <strong>${icon("logs")}검증 통과 후 절차 Runbook ${promotedProcs.length}건이 다음 리비전으로 자동 승격되었습니다</strong>
        <ul class="agent-memory-list">
          ${promotedProcs.map((p) => `<li>
            <span class="side-badge verified">v${esc(String(p.fromRevision))} → v${esc(String(p.toRevision))}</span>
            <strong>${esc(p.resourceType || "")}</strong>
            <small>${esc((p.changes || []).join(", "))}</small>
          </li>`).join("")}
        </ul>
      </div>`
    : "";

  const blueprintHtml = evolvedBp
    ? `<div class="agent-evolved-box">
        <strong>${icon("storage")}Storage Account 저장 계획 세대 v${esc(evolvedBp.generation)} 갱신 완료 (${esc(evolvedBp.maturity === "battle-hardened" ? "실전 보정 검증됨" : "검증 완료")})</strong>
        <small>${esc(evolvedBp.summary || "다음번 복원·복제 시 Storage Account에서 진화된 계획을 빠르게 참조합니다.")}</small>
      </div>`
    : "";

  const memoriesHtml = newMemories.length
    ? `<div class="agent-evolved-box">
        <strong>${icon("spark")}신규 자가 진화 메모리 ${newMemories.length}건이 Blob 저장소에 축적되었습니다 (다음 복원·복제 시 자동 반영)</strong>
        <ul class="agent-memory-list">
          ${newMemories.map((mem) => `<li>
            <span class="relation-label placeholder">${esc(MEMORY_KIND_LABELS[mem.kind] || mem.kind)}</span>
            <strong>${esc(mem.resourceType || "")}</strong>
            <small>${esc(mem.summary || mem.reason || "")}</small>
          </li>`).join("")}
        </ul>
      </div>`
    : "";

  const revisionsSummaryHtml = revisions.length
    ? `<ul class="agent-revision-list compact">
        ${revisions.map((rev) => `<li>
          <span class="side-badge status-warning">v${esc(rev.version)}</span>
          <strong>${esc(rev.summary || "")}</strong>
          <small>${esc(rev.reason || "")}</small>
        </li>`).join("")}
      </ul>`
    : "";

  return `<div class="agent-result-summary">
    <div class="agent-card-head">
      <div class="agent-card-title">
        ${engineBadgeHtml(agent, { esc, icon })}
        <span class="count-pill">${steps.length}단계 완료 · 최종 계획 v${version}</span>
        ${revisions.length ? `<span class="side-badge status-warning">실시간 계획 보정 ${revisions.length}건 반영</span>` : '<span class="side-badge verified">초기 계획 무결 통과</span>'}
      </div>
      <button type="button" class="button small ghost" data-bundle="agent-memory">${icon("storage")}진화 메모리 열람</button>
    </div>
    ${revisionsSummaryHtml}
    ${promotedHtml}
    ${blueprintHtml}
    ${memoriesHtml}
  </div>`;
}

export function renderAgentMemoryDialogBody(status, { esc, icon, formatTime }) {
  if (!status || typeof status !== "object") {
    return `<p class="workbench-empty">에이전트 메모리 정보를 불러오지 못했습니다.</p>`;
  }
  const recent = Array.isArray(status.recentMemories) ? status.recentMemories : [];
  const apiEntries = Object.entries(status.learnedApiVersions || {});
  const planStore = status.planStore && typeof status.planStore === "object" ? status.planStore : null;
  const learnMcp = status.learnMcp && typeof status.learnMcp === "object" ? status.learnMcp : null;
  const procs = status.procedures && typeof status.procedures === "object" ? status.procedures : null;
  const recentBlueprints = Array.isArray(planStore?.recentBlueprints) ? planStore.recentBlueprints : [];
  const connBadge = status.foundryConfigured
    ? `<span class="side-badge verified">절차 Runbook 기본 (LLM 0회) + Foundry 진화 대기 · ${esc(status.modelDeployment || "gpt-4.1")}</span>`
    : `<span class="side-badge unverified">절차 Runbook 단독 모드 (ARMBACKUP_FOUNDRY_PROJECT_ENDPOINT 미설정)</span>`;
  const learnMcpBadge = learnMcp?.enabled
    ? `<span class="side-badge verified">활성 · ${esc(learnMcp.endpoint || "https://learn.microsoft.com/api/mcp")}${learnMcp.queryCount ? ` (조회 ${Number(learnMcp.queryCount)}회)` : ""}</span>`
    : `<span class="side-badge unverified">비활성 (ARMBACKUP_LEARN_MCP_ENABLED=false)</span>`;

  const planStoreSection = planStore && (planStore.blueprintCount || planStore.cachedPlanCount)
    ? `<div class="agent-modal-section">
        <h3>Storage Account 저장 계획 및 진화 청사진 (빠른 참조 캐시 ${Number(planStore.cachedPlanCount) || 0}건 · 청사진 ${Number(planStore.blueprintCount) || 0}종 · Blob <code>console/agent-plans/</code>)</h3>
        ${recentBlueprints.length ? `<ul class="agent-memory-list">
          ${recentBlueprints.map((bp) => `<li>
            <span class="relation-label placeholder">세대 v${esc(bp.generation)} · ${esc(bp.maturity === "battle-hardened" ? "실전 보정됨" : bp.maturity === "verified" ? "검증됨" : "초안")}</span>
            <strong>${esc(bp.slug || bp.blueprintKey)}</strong>
            <small>${esc(bp.latestSummary || "")} · 성공 ${Number(bp.executionSuccessCount) || 0}회${bp.inFlightReplanCount ? ` · 실시간 보정 ${bp.inFlightReplanCount}건` : ""}${bp.updatedAt && formatTime ? ` · ${esc(formatTime(bp.updatedAt))}` : ""}</small>
          </li>`).join("")}
        </ul>` : ""}
      </div>`
    : "";

  const apiSection = apiEntries.length
    ? `<div class="agent-modal-section">
        <h3>학습된 Azure API 버전 매핑 (${apiEntries.length}건)</h3>
        <ul class="agent-memory-list">
          ${apiEntries.map(([rtype, ver]) => `<li><strong>${esc(rtype)}</strong><code>${esc(ver)}</code></li>`).join("")}
        </ul>
      </div>`
    : "";

  const recentSection = recent.length
    ? `<div class="agent-modal-section">
        <h3>축적된 자가 진화 메모리 (${status.memoryCount || recent.length}건 · Blob <code>console/agent-memory/</code>)</h3>
        <ul class="agent-memory-list">
          ${recent.map((mem) => `<li>
            <span class="relation-label placeholder">${esc(MEMORY_KIND_LABELS[mem.kind] || mem.kind)}</span>
            <strong>${esc(mem.resourceType || "")}</strong>
            <small>${esc(mem.summary || mem.reason || mem.fieldPath || mem.apiVersion || "")}${mem.createdAt && formatTime ? ` · ${esc(formatTime(mem.createdAt))}` : ""}</small>
          </li>`).join("")}
        </ul>
      </div>`
    : `<p class="workbench-empty">아직 축적된 진화 메모리가 없습니다. 복원·복제 수행 과정에서 새로운 API 버전이나 속성 규칙이 발견되면 자동으로 이곳에 기록되어 다음 작업의 컨텍스트로 활용됩니다.</p>`;

  return `<div class="agent-memory-modal">
    <div class="agent-modal-status">
      <div><strong>에이전트 엔진</strong><div>${connBadge}</div></div>
      <div><strong>Microsoft Learn MCP</strong><div>${learnMcpBadge}</div></div>
      <div><strong>에이전트 식별자</strong><code>${esc(status.agentName || "armbackup-restore-agent")}</code></div>
      <div><strong>절차 Runbook · 누적 학습</strong><span>절차 ${Number(procs?.totalCount || 0)}종(수정·진화 ${Number(procs?.customizedCount || 0)}종) · API 버전 ${Number(status.learnedApiVersionCount) || 0}건 · 속성 규칙 ${Number(status.learnedFieldRuleCount) || 0}건</span></div>
    </div>
    ${planStoreSection}
    ${apiSection}
    ${recentSection}
  </div>`;
}
