const SOURCE_LABELS = {
  seed: "기본 Seed",
  operator: "운영자 수정",
  "ai-evolved": "AI 자동 진화",
};

const SOURCE_BADGE_CLASSES = {
  seed: "unverified",
  operator: "status-warning",
  "ai-evolved": "verified",
};

export function createProcedureAdminState() {
  return {
    overview: null,
    selectedSlug: "",
    detail: null,
    draftMarkdown: "",
    summary: "",
    selectedHistoryBlob: "",
    dirty: false,
    loading: false,
    saving: false,
    validation: null,
  };
}

export function renderProcedureAdminSection(procState, summaryMeta, { esc, icon, date, timezone, busy }) {
  const st = procState || createProcedureAdminState();
  const procedures = Array.isArray(st.overview?.procedures) ? st.overview.procedures : [];
  const executions = Array.isArray(st.overview?.recentExecutions) ? st.overview.recentExecutions : [];
  const detail = st.detail;
  const locked = busy || st.loading || st.saving;
  const meta = summaryMeta || {
    totalCount: procedures.length,
    customizedCount: procedures.filter((p) => p.customized).length,
    aiEvolvedCount: procedures.filter((p) => p.source === "ai-evolved").length,
    operatorEditedCount: procedures.filter((p) => p.source === "operator").length,
  };

  const optionsHtml = procedures.map((p) => {
    const srcText = SOURCE_LABELS[p.source] || p.source;
    const apiTag = p.preferredApiVersion ? ` · API ${p.preferredApiVersion}` : "";
    const selected = p.slug === st.selectedSlug ? "selected" : "";
    return `<option value="${esc(p.slug)}" ${selected}>[${esc(srcText)} v${esc(String(p.revision))}] ${esc(p.title)} (${esc(p.resourceType)}${esc(apiTag)})</option>`;
  }).join("");

  const historyList = Array.isArray(detail?.history) ? detail.history.filter((h) => !h.isCurrent) : [];
  const historyOptionsHtml = historyList.length
    ? historyList.map((h) => {
        const sel = h.blobName === st.selectedHistoryBlob ? "selected" : "";
        return `<option value="${esc(h.blobName)}" ${sel}>${esc(h.versionLabel)} · ${esc(h.actor || "archive")}${h.timestamp ? ` · ${esc(h.timestamp)}` : ""}</option>`;
      }).join("")
    : `<option value="">보관된 이전 리비전 없음</option>`;

  const sourceBadge = detail
    ? `<span class="side-badge ${SOURCE_BADGE_CLASSES[detail.source] || "unverified"}">${esc(SOURCE_LABELS[detail.source] || detail.source)} · v${esc(String(detail.revision))}${st.dirty ? " (편집 중)" : ""}</span>`
    : "";

  const editorBlock = !st.overview && st.loading
    ? `<div class="operation-strip" role="status"><span class="spinner"></span><span>절차 Runbook 및 실행 피드백 목록을 불러오고 있습니다…</span></div>`
    : `<div class="admin-subsection">
        <div class="proc-admin-head">
          <label class="field proc-select-field">
            <span>리소스별 복원·복제 절차 Runbook 선택 (전체 ${Number(meta.totalCount || 0)}종 · 운영 수정 ${Number(meta.operatorEditedCount || 0)}종 · AI 진화 ${Number(meta.aiEvolvedCount || 0)}종)</span>
            <select id="admin-proc-select" ${locked || !procedures.length ? "disabled" : ""}>${optionsHtml || "<option value=''>절차 문서 없음</option>"}</select>
          </label>
          <div class="proc-head-badges">
            ${sourceBadge}
            ${detail?.spec?.apiPolicy?.preferredApiVersion ? `<span class="count-pill">기본 GA API <code>${esc(detail.spec.apiPolicy.preferredApiVersion)}</code></span>` : ""}
            ${detail ? `<span class="count-pill">즉시 복구 규칙 ${Number(detail.spec?.knownRemediations?.length || 0)}개</span>` : ""}
            <button type="button" class="button small" data-action="admin-proc-reload" ${locked ? "disabled" : ""}>${icon("refresh")}새로고침</button>
          </div>
        </div>
        ${detail ? `
          <label class="field">
            <span>절차 문서 본문 (Markdown 설명 + <code>\`\`\`json armbackup-procedure</code> 실행 명세 블록 · 코드 배포 없이 즉시 반영)</span>
            <textarea id="admin-proc-markdown" class="procedure-markdown-editor" rows="15" spellcheck="false" ${locked ? "disabled" : ""}>${esc(st.draftMarkdown)}</textarea>
          </label>
          <div class="proc-editor-bar">
            <label class="field proc-summary-field">
              <span>변경 요약 메모 (개정 이력 기록용)</span>
              <input type="text" id="admin-proc-summary" placeholder="예: 2025-08-01 API 전환 및 신규 읽기 전용 속성 제외" value="${esc(st.summary || "")}" ${locked ? "disabled" : ""}>
            </label>
            <div class="admin-actions">
              <button type="button" class="button" data-action="admin-proc-validate" ${locked || !st.draftMarkdown.trim() ? "disabled" : ""}>${icon("shield")}문법·스키마 검증</button>
              <button type="button" class="button primary" data-action="admin-proc-save" ${locked || !st.dirty ? "disabled" : ""}>${icon("check")}절차 문서 저장 (즉시 반영)</button>
            </div>
          </div>
          <div class="proc-rollback-bar">
            <label class="field proc-history-field">
              <span>이전 개정본 롤백 (<code>console/procedures/revisions/</code>)</span>
              <select id="admin-proc-history-select" ${locked || !historyList.length ? "disabled" : ""}>${historyOptionsHtml}</select>
            </label>
            <div class="admin-actions">
              <button type="button" class="button small" data-action="admin-proc-rollback" ${locked || !historyList.length ? "disabled" : ""}>${icon("restore")}선택 버전으로 롤백</button>
              <button type="button" class="button small" data-action="admin-proc-reset-seed" ${locked || !detail.hasSeed || detail.source === "seed" ? "disabled" : ""}>${icon("refresh")}초기 Seed로 복원</button>
            </div>
          </div>
        ` : ""}
      </div>`;

  const execRows = executions.slice(0, 10).map((ex) => {
    const ok = ex.status === "Succeeded";
    const engineLabel = ex.llmInvoked
      ? `AI 진화 개입 (${esc((ex.llmTriggerReasons || []).join(", ") || "예외 복구")})`
      : "절차 Runbook (LLM 미사용)";
    const promotedCount = Array.isArray(ex.promotedProcedures) ? ex.promotedProcedures.length : 0;
    return `<tr>
      <td><code>${esc(String(ex.jobId || "").slice(0, 8))}</code><div class="small-text muted">${ex.startedAt && date ? esc(date(ex.startedAt, true)) : ""}</div></td>
      <td>${esc(ex.mode || "-")}</td>
      <td><span class="side-badge ${ok ? "verified" : "status-critical"}">${ok ? "성공" : "실패"}</span></td>
      <td>전체 ${Number(ex.apiCallCount || 0)}회 (PUT ${Number(ex.putCallCount || 0)} · 오류 ${Number(ex.errorCallCount || 0)})</td>
      <td>${engineLabel}${promotedCount ? ` · <span class="side-badge verified">절차 승격 ${promotedCount}건</span>` : ""}</td>
      <td><button type="button" class="button small" data-action="admin-view-feedback" data-feedback-blob="${esc(ex.manifestBlob || ex.jobId || "")}">${icon("logs")}API 호출 로그</button></td>
    </tr>`;
  }).join("");

  const feedbackBlock = `<div class="admin-subsection">
    <h3 class="admin-subheading">복원·복제 작업 실행 원장 및 ARM API Flight Recorder (<code>console/feedback/</code>)</h3>
    ${execRows ? `<div class="table-scroll"><table class="data-table proc-feedback-table">
      <thead><tr><th>작업 · 시각 (${esc(timezone || "KST")})</th><th>모드</th><th>결과</th><th>ARM API 호출</th><th>수행 · 진화 내역</th><th>상세 트레이스</th></tr></thead>
      <tbody>${execRows}</tbody>
    </table></div>` : `<p class="small-text muted">아직 기록된 복원·복제 실행 피드백 로그가 없습니다. 복원 또는 복제를 실행하면 모든 ARM API 요청·응답 트레이스가 자동 기록됩니다.</p>`}
  </div>`;

  return `<section class="panel admin-panel" id="admin-procedures-panel" aria-labelledby="admin-procedures-title">
    <div class="panel-header">
      <h2 class="panel-title" id="admin-procedures-title">복원·복제 절차 Runbook 및 진화 피드백</h2>
      <span class="panel-header-note">코드 분리 절차 · Zero-LLM 기본 실행 · 검증 후 자동 진화</span>
    </div>
    <div class="panel-body">
      ${editorBlock}
      ${feedbackBlock}
      <p class="small-text muted">평상시 복원·복제는 LLM을 호출하지 않고 활성 절차 Runbook만으로 실행됩니다. 미지의 오류나 신규 Azure API 스키마 비호환 발생 시에만 AI 에이전트가 위 ARM API 호출 로그와 Microsoft Learn 공식 문서를 참조해 복구하고, 실제 Azure 적용·사후 검증까지 성공한 패치만 새 리비전으로 자동 승격합니다.</p>
    </div>
  </section>`;
}

export function renderFeedbackDetailDialogHtml(detail, { esc, date, timezone }) {
  if (!detail || typeof detail !== "object") {
    return `<p class="workbench-empty">실행 피드백 상세 정보를 불러오지 못했습니다.</p>`;
  }
  const manifest = detail.manifest || {};
  const calls = Array.isArray(detail.apiCalls) ? detail.apiCalls : [];
  const promoted = Array.isArray(manifest.promotedProcedures) ? manifest.promotedProcedures : [];

  const promotedHtml = promoted.length
    ? `<div class="agent-modal-section">
        <h3>검증 완료 후 자동 승격된 절차 Runbook (${promoted.length}건)</h3>
        <ul class="agent-memory-list">
          ${promoted.map((p) => `<li>
            <span class="side-badge verified">v${esc(String(p.fromRevision))} → v${esc(String(p.toRevision))}</span>
            <strong>${esc(p.resourceType)}</strong>
            <small>${esc((p.changes || []).join(", "))}</small>
          </li>`).join("")}
        </ul>
      </div>`
    : "";

  const callRows = calls.map((c) => {
    const err = c.armError || c.error;
    const statusBadge = err || (c.httpStatus && c.httpStatus >= 400)
      ? `<span class="side-badge status-critical">HTTP ${esc(String(c.httpStatus || "ERR"))}</span>`
      : `<span class="side-badge verified">HTTP ${esc(String(c.httpStatus || 200))}</span>`;
    const pollNote = c.pollCount > 1 ? ` · 폴링 ${Number(c.pollCount)}회 병합` : "";
    const detailText = err
      ? `${esc(err.code || err.type || "Error")}${err.target ? ` (${esc(err.target)})` : ""}: ${esc(err.message || "")}`
      : `${c.provisioningState ? `provisioningState=${esc(c.provisioningState)}` : ""}${c.correlationId ? ` · corr=${esc(String(c.correlationId).slice(0, 12))}` : ""}${c.requestSummary?.propertyKeys ? ` · keys=[${esc(c.requestSummary.propertyKeys.slice(0, 6).join(", "))}]` : ""}`;
    return `<tr>
      <td>${Number(c.seq || 0)}</td>
      <td>${esc(c.phase || "-")}${c.step ? ` #${Number(c.step)}` : ""}</td>
      <td><strong>${esc(c.method || "")}</strong> <code>${esc(String(c.path || "").split("/providers/").at(-1) || c.path || "")}</code></td>
      <td><code>${esc(c.apiVersion || "-")}</code></td>
      <td>${statusBadge} <span class="small-text muted">${Number(c.durationMs || 0)}ms${esc(pollNote)}</span></td>
      <td><small>${detailText || "-"}</small></td>
    </tr>`;
  }).join("");

  return `<div class="agent-memory-modal">
    <div class="agent-modal-status">
      <div><strong>작업 ID · 모드</strong><code>${esc(manifest.jobId || "-")} (${esc(manifest.mode || "-")})</code></div>
      <div><strong>실행 주체 · LLM 호출</strong><span>${manifest.llmInvoked ? `AI 진화 개입 (${esc((manifest.llmTriggerReasons || []).join(", "))})` : "절차 Runbook 단독 수행 (LLM 0회)"}</span></div>
      <div><strong>시작 · 종료 (${esc(timezone || "KST")})</strong><span>${manifest.startedAt && date ? esc(date(manifest.startedAt)) : "-"} → ${manifest.finishedAt && date ? esc(date(manifest.finishedAt, true)) : "-"}</span></div>
      <div><strong>총 ARM API 기록</strong><span>${calls.length}건 (PUT ${Number(manifest.putCallCount || 0)}회 · 오류 ${Number(manifest.errorCallCount || 0)}회)</span></div>
    </div>
    ${promotedHtml}
    <div class="agent-modal-section">
      <h3>시간순 ARM API 호출 트레이스 (<code>api-calls.jsonl</code>)</h3>
      ${callRows ? `<div class="table-scroll"><table class="data-table proc-api-trace-table">
        <thead><tr><th>#</th><th>구간</th><th>메서드 · 대상</th><th>API 버전</th><th>응답 · 지연</th><th>상세 / 오류 진단</th></tr></thead>
        <tbody>${callRows}</tbody>
      </table></div>` : `<p class="small-text muted">기록된 API 호출 내역이 없습니다.</p>`}
    </div>
  </div>`;
}
