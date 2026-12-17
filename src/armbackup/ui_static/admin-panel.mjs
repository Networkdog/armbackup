import { formatBytes } from "./storage-explorer.mjs";
import { renderProcedureAdminSection } from "./procedure-admin.mjs";

export const TODAY_LABELS = {
  disabled: "예약 꺼짐", waiting: "실행 전", due: "실행 대기", running: "실행 중", retrying: "재시도 대기",
  succeeded: "오늘 백업 완료", failed: "오늘 백업 실패", missed: "시각이 지나 오늘은 건너뜀",
};

const RETENTION_CATEGORY_LABELS = {
  viewCache: "화면 상태 캐시 (console/views)",
  plansAndClaims: "만료된 복원 계획·승인 (plans·claims)",
  operationJournal: "작업 실행 이력 (console/jobs)",
  scheduleHistory: "일일 예약 실행 기록 (schedule-runs)",
  configRevisions: "이전 설정 개정본 (policies·schedule)",
  orphanMetadata: "고아 라벨·오래된 마이그레이션 보고서",
  agentMemory: "초과 에이전트 메모리 (agent-memory)",
};

export function validTime(value) {
  return /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(value || "");
}

export function scheduleDirty(admin, form) {
  const saved = admin?.schedule?.schedule;
  return !!saved && (saved.time !== form.time || saved.enabled !== form.enabled);
}

export function purgeReady(admin, form) {
  return !!admin?.purge && form.confirmGroup === admin.purge.confirmGroup
    && form.confirmPhrase === admin.purge.phrase;
}

export function defaultRetentionFields(admin) {
  const saved = admin?.storageManagement?.retention?.policy;
  const internal = saved?.internal || {};
  const backup = saved?.backup || {};
  return {
    retentionEnabled: saved?.enabled ?? true,
    viewOrphanGraceMinutes: Number(internal.viewOrphanGraceMinutes ?? 15),
    planRetentionHours: Number(internal.planRetentionHours ?? 24),
    claimRetentionDays: Number(internal.claimRetentionDays ?? 7),
    jobRetentionDays: Number(internal.jobRetentionDays ?? 90),
    jobMaxCount: Number(internal.jobMaxCount ?? 100),
    scheduleRunRetentionDays: Number(internal.scheduleRunRetentionDays ?? 90),
    configHistoryMaxRevisions: Number(internal.configHistoryMaxRevisions ?? 10),
    agentMemoryMaxCount: Number(internal.agentMemoryMaxCount ?? 200),
    dailyKeepDays: Number(backup.dailyKeepDays ?? 30),
    weeklyKeepDays: Number(backup.weeklyKeepDays ?? 90),
    monthlyKeepDays: Number(backup.monthlyKeepDays ?? 365),
    safetyKeepDays: Number(backup.safetyKeepDays ?? 14),
    incompleteKeepDays: Number(backup.incompleteKeepDays ?? 7),
    minVerifiedRuns: Number(backup.minVerifiedRuns ?? 3),
    protectLatestPerResource: backup.protectLatestPerResource ?? true,
    coolTierAfterDays: Number(backup.coolTierAfterDays ?? 30),
    pruneLegacy: true,
  };
}

export function buildRetentionPayload(form) {
  const int = (val) => (Number.isInteger(Number(val)) && String(val).trim() !== "" ? Number(val) : NaN);
  return {
    enabled: Boolean(form.retentionEnabled),
    internal: {
      viewOrphanGraceMinutes: int(form.viewOrphanGraceMinutes),
      planRetentionHours: int(form.planRetentionHours),
      claimRetentionDays: int(form.claimRetentionDays ?? 7),
      jobRetentionDays: int(form.jobRetentionDays),
      jobMaxCount: int(form.jobMaxCount),
      scheduleRunRetentionDays: int(form.scheduleRunRetentionDays ?? 90),
      configHistoryMaxRevisions: int(form.configHistoryMaxRevisions),
      agentMemoryMaxCount: int(form.agentMemoryMaxCount ?? 200),
    },
    backup: {
      dailyKeepDays: int(form.dailyKeepDays),
      weeklyKeepDays: int(form.weeklyKeepDays),
      monthlyKeepDays: int(form.monthlyKeepDays),
      safetyKeepDays: int(form.safetyKeepDays),
      incompleteKeepDays: int(form.incompleteKeepDays ?? 7),
      minVerifiedRuns: int(form.minVerifiedRuns),
      protectLatestPerResource: Boolean(form.protectLatestPerResource),
      coolTierAfterDays: int(form.coolTierAfterDays),
    },
  };
}

export function validRetentionForm(form) {
  const p = buildRetentionPayload(form);
  const inRange = (v, lo, hi) => Number.isInteger(v) && v >= lo && v <= hi;
  if (!inRange(p.internal.viewOrphanGraceMinutes, 5, 1440)) return false;
  if (!inRange(p.internal.planRetentionHours, 1, 720)) return false;
  if (!inRange(p.internal.claimRetentionDays, 1, 365)) return false;
  if (!inRange(p.internal.jobRetentionDays, 1, 730)) return false;
  if (!inRange(p.internal.jobMaxCount, 10, 2000)) return false;
  if (!inRange(p.internal.scheduleRunRetentionDays, 7, 730)) return false;
  if (!inRange(p.internal.configHistoryMaxRevisions, 1, 100)) return false;
  if (!inRange(p.internal.agentMemoryMaxCount, 10, 2000)) return false;
  if (!inRange(p.backup.dailyKeepDays, 1, 365)) return false;
  if (!inRange(p.backup.weeklyKeepDays, p.backup.dailyKeepDays, 730)) return false;
  if (!inRange(p.backup.monthlyKeepDays, p.backup.weeklyKeepDays, 3650)) return false;
  if (!inRange(p.backup.safetyKeepDays, 1, 365)) return false;
  if (!inRange(p.backup.incompleteKeepDays, 1, 90)) return false;
  if (!inRange(p.backup.minVerifiedRuns, 1, 100)) return false;
  const cool = p.backup.coolTierAfterDays;
  if (!Number.isInteger(cool) || cool < 0 || cool > 3650 || (cool > 0 && cool < 30)) return false;
  return true;
}

export function retentionDirty(admin, form) {
  const saved = admin?.storageManagement?.retention?.policy;
  if (!saved) return false;
  const current = buildRetentionPayload(form);
  if (current.enabled !== Boolean(saved.enabled)) return true;
  for (const [k, v] of Object.entries(current.internal)) {
    if (v !== saved.internal?.[k]) return true;
  }
  for (const [k, v] of Object.entries(current.backup)) {
    if (v !== saved.backup?.[k]) return true;
  }
  return false;
}

function lastResult(last, date, esc) {
  if (!last) return "아직 예약 실행 기록이 없습니다.";
  const failed = last.status !== "Succeeded";
  return `${esc(last.day)} · ${last.attempt}회차 · ${failed ? "실패" : "성공"} · ${esc(date(last.finishedAt))}${failed && last.error ? ` · ${esc(last.error)}` : ""}`;
}

function lastMaintenanceText(last, date, timezone, esc) {
  if (!last?.completedAt) return "아직 실행한 보존 정리가 없습니다.";
  return `${esc(date(last.completedAt))} ${esc(timezone)} · 내부 ${Number(last.internalDeletedBlobs || 0).toLocaleString("en-US")}개(${esc(formatBytes(last.internalDeletedBytes || 0))}) · 만료 백업 ${Number(last.backupDeletedRuns || 0).toLocaleString("en-US")}건(${esc(formatBytes(last.backupDeletedBytes || 0))}) 정리`;
}

export function maintenancePreviewDialogHtml(preview, { esc }) {
  const internal = preview.internal;
  const backup = preview.backup;
  const catRows = (internal?.categories || [])
    .filter((item) => item.candidateCount > 0 || item.keptCount > 0)
    .map((item) => `<dt>${esc(RETENTION_CATEGORY_LABELS[item.category] || item.category)}</dt><dd>정리 ${Number(item.candidateCount).toLocaleString("en-US")}개 (${esc(formatBytes(item.candidateBytes))}) · 유지 ${Number(item.keptCount).toLocaleString("en-US")}개</dd>`)
    .join("");
  const expiredRuns = (backup?.expiredRuns || []).slice(0, 10)
    .map((run) => `<li><code>${esc(run.runId)}</code> · ${esc(run.kind)} · ${esc(String(run.ageDays))}일 경과 · ${esc(formatBytes(run.bytes))} (${esc(run.reason)})</li>`)
    .join("");
  const protectedRuns = (backup?.protectedRuns || []).slice(0, 8)
    .map((run) => `<li><code>${esc(run.runId)}</code> · 보호 사유: ${esc(run.reason)}</li>`)
    .join("");
  return `<p>실제 파일을 삭제하지 않은 모의 계산 결과입니다.</p>
    ${internal ? `<h3 class="admin-subheading">내부 관리·캐시 정리 대상 (${Number(internal.candidateCount).toLocaleString("en-US")}개 · ${esc(formatBytes(internal.candidateBytes))})</h3>
      <dl class="summary-list">${catRows || "<dt>내부 운영 데이터</dt><dd>정리 대상 없음</dd>"}</dl>` : ""}
    ${backup ? `<h3 class="admin-subheading">백업 보존 평가 (전체 ${Number(backup.totalRuns).toLocaleString("en-US")}건 중 만료 ${Number(backup.expiredRunCount).toLocaleString("en-US")}건 · ${esc(formatBytes(backup.expiredBytes))})</h3>
      <dl class="summary-list">
        <dt>유지 백업</dt><dd>${Number(backup.keptRunCount).toLocaleString("en-US")}건 (영구 핀 ${Number(backup.pinnedRunCount || 0).toLocaleString("en-US")}건 포함)</dd>
        <dt>Cool 티어 전환 예정</dt><dd>${Number(backup.coolTierCandidateCount || 0).toLocaleString("en-US")}건</dd>
      </dl>
      ${expiredRuns ? `<p class="small-text muted">만료 삭제 대상 (최대 10건 표시)</p><ul class="guide-list">${expiredRuns}</ul>` : '<p class="small-text muted">만료되어 삭제할 백업이 없습니다.</p>'}
      ${protectedRuns ? `<p class="small-text muted">가드레일로 자동 보호된 백업</p><ul class="guide-list">${protectedRuns}</ul>` : ""}` : ""}`;
}

export function migrationPreviewDialogHtml(preview, { esc }) {
  const corruptList = (preview.corruptSkipped || [])
    .map((item) => `<li><code>${esc(item.runId)}</code> · ${esc(item.error)}</li>`)
    .join("");
  return `<p>구버전(v1) 다중 파일 백업을 검증한 뒤 단일 패키지(<code>.pack</code>)와 월별 카탈로그로 전환하는 모의 계산 결과입니다.</p>
    <dl class="summary-list">
      <dt>발견된 구버전(v1) 백업</dt><dd>${Number(preview.legacyRunCount).toLocaleString("en-US")}건 (${esc(formatBytes(preview.legacyBytes || 0))})</dd>
      <dt>새로 패키징할 백업</dt><dd>${Number(preview.migratedCount).toLocaleString("en-US")}건 → 예상 ${esc(formatBytes(preview.estimatedV2Bytes || 0))}</dd>
      <dt>이미 v2 패키지가 존재하는 백업</dt><dd>${Number(preview.alreadyPackedCount || 0).toLocaleString("en-US")}건</dd>
      <dt>검증 후 정리할 구버전 Blob 수</dt><dd>${Number(preview.legacyBlobsRemoved || 0).toLocaleString("en-US")}개</dd>
      <dt>무결성 불일치로 보존(건너뜀)</dt><dd>${Number(preview.corruptSkippedCount || 0).toLocaleString("en-US")}건</dd>
    </dl>
    ${corruptList ? `<p class="small-text muted">원본 무결성 불일치 항목 (삭제하지 않고 보존합니다)</p><ul class="guide-list">${corruptList}</ul>` : ""}`;
}

function storageManagementHtml(admin, form, { esc, icon, date, timezone, busy, isLocal }) {
  const mgmt = admin.storageManagement;
  if (!mgmt) return "";
  const merged = { ...defaultRetentionFields(admin), ...form };
  const dirty = retentionDirty(admin, merged);
  const valid = validRetentionForm(merged);
  const internalSum = mgmt.internalSummary || { totalBlobs: 0, totalBytes: 0, reclaimableBlobs: 0, reclaimableBytes: 0 };
  const backupSum = mgmt.backupSummary || { totalRuns: 0, keptRuns: 0, expiredRuns: 0, expiredBytes: 0, coolTierCandidates: 0, pinnedRuns: 0 };
  const fmt = mgmt.format || { v2RunCount: 0, v2Bytes: 0, legacyV1RunCount: 0, legacyV1BlobCount: 0, legacyV1Bytes: 0, catalogHealthy: true, catalogMonthCount: 0, lastMigratedAt: "" };
  const hasLegacy = Number(fmt.legacyV1RunCount || 0) > 0;

  return `<section class="panel admin-panel" aria-labelledby="admin-retention-title">
      <div class="panel-header"><h2 class="panel-title" id="admin-retention-title">저장소 보존 관리</h2><span class="panel-header-note">내부 캐시 · 백업 GFS 보존</span></div>
      <div class="panel-body">
        <div class="admin-subsection">
          <h3 class="admin-subheading">내부 관리·화면 캐시 보존 (백업 제외)</h3>
          <div class="admin-grid">
            <label class="field"><span>화면 캐시 유예 (분, 5~1440)</span><input type="number" id="admin-view-grace" min="5" max="1440" step="1" value="${esc(merged.viewOrphanGraceMinutes)}" ${busy ? "disabled" : ""}></label>
            <label class="field"><span>복원 계획 보관 (시간, 1~720)</span><input type="number" id="admin-plan-hours" min="1" max="720" step="1" value="${esc(merged.planRetentionHours)}" ${busy ? "disabled" : ""}></label>
            <label class="field"><span>작업 이력 보관 (일, 1~730)</span><input type="number" id="admin-job-days" min="1" max="730" step="1" value="${esc(merged.jobRetentionDays)}" ${busy ? "disabled" : ""}></label>
            <label class="field"><span>작업 이력 상한 (건, 10~2000)</span><input type="number" id="admin-job-max" min="10" max="2000" step="1" value="${esc(merged.jobMaxCount)}" ${busy ? "disabled" : ""}></label>
            <label class="field"><span>설정 개정본 유지 (개, 1~100)</span><input type="number" id="admin-config-revs" min="1" max="100" step="1" value="${esc(merged.configHistoryMaxRevisions)}" ${busy ? "disabled" : ""}></label>
          </div>
        </div>
        <div class="admin-subsection">
          <h3 class="admin-subheading">백업 파일 계층 보존 (GFS · 최소 정상본 가드레일)</h3>
          <div class="admin-grid">
            <label class="field"><span>일별 전체 보관 (일, 1~365)</span><input type="number" id="admin-daily-days" min="1" max="365" step="1" value="${esc(merged.dailyKeepDays)}" ${busy ? "disabled" : ""}></label>
            <label class="field"><span>주별 1본 보관 (일, 일별~730)</span><input type="number" id="admin-weekly-days" min="1" max="730" step="1" value="${esc(merged.weeklyKeepDays)}" ${busy ? "disabled" : ""}></label>
            <label class="field"><span>월별 1본 보관 (일, 주별~3650)</span><input type="number" id="admin-monthly-days" min="1" max="3650" step="1" value="${esc(merged.monthlyKeepDays)}" ${busy ? "disabled" : ""}></label>
            <label class="field"><span>안전 백업 보관 (일, 1~365)</span><input type="number" id="admin-safety-days" min="1" max="365" step="1" value="${esc(merged.safetyKeepDays)}" ${busy ? "disabled" : ""}></label>
            <label class="field"><span>최소 유지 정상 백업 (건, 1~100)</span><input type="number" id="admin-min-verified" min="1" max="100" step="1" value="${esc(merged.minVerifiedRuns)}" ${busy ? "disabled" : ""}></label>
            <label class="field"><span>${isLocal ? "Cool 티어 전환 (Blob 전용)" : "Cool 티어 전환 (일, 0 또는 ≥30)"}</span><input type="number" id="admin-cool-days" min="0" max="3650" step="1" value="${esc(merged.coolTierAfterDays)}" ${busy || isLocal ? "disabled" : ""}></label>
          </div>
          <div class="admin-checks">
            <label class="check-label"><input type="checkbox" id="admin-retention-enabled" ${merged.retentionEnabled ? "checked" : ""} ${busy ? "disabled" : ""}>일일 예약 백업 완료 후 자동 정리 실행</label>
            <label class="check-label"><input type="checkbox" id="admin-protect-latest" ${merged.protectLatestPerResource ? "checked" : ""} ${busy ? "disabled" : ""}>리소스별 마지막 정상 백업 자동 삭제 방지</label>
          </div>
          <div class="admin-actions">
            <button class="button primary" data-action="admin-save-retention" ${busy || !dirty || !valid ? "disabled" : ""}>${icon("check")}보존 정책 저장</button>
            <button class="button" data-action="admin-preview-retention" ${busy ? "disabled" : ""}>${icon("search")}정리 대상 미리보기</button>
            <button class="button" data-action="admin-run-internal-retention" ${busy ? "disabled" : ""}>${icon("refresh")}내부 캐시·이력만 정리</button>
            <button class="button" data-action="admin-run-retention" ${busy ? "disabled" : ""}>${icon("check")}전체 보존 정리 실행</button>
          </div>
        </div>
        <dl class="summary-list">
          <dt>화면 캐시·내부 운영 파일</dt><dd>전체 ${Number(internalSum.totalBlobs).toLocaleString("en-US")}개 (${esc(formatBytes(internalSum.totalBytes))}) · 즉시 정리 가능 ${Number(internalSum.reclaimableBlobs).toLocaleString("en-US")}개 (${esc(formatBytes(internalSum.reclaimableBytes))})</dd>
          <dt>보관 백업 평가</dt><dd>전체 ${Number(backupSum.totalRuns).toLocaleString("en-US")}건 · 유지 ${Number(backupSum.keptRuns).toLocaleString("en-US")}건 · 만료 대상 ${Number(backupSum.expiredRuns).toLocaleString("en-US")}건 (${esc(formatBytes(backupSum.expiredBytes))})</dd>
          <dt>마지막 보존 정리</dt><dd>${lastMaintenanceText(mgmt.lastMaintenance, date, timezone, esc)}</dd>
        </dl>
        <p class="small-text muted">화면 상태 캐시는 새 스냅샷 발행 시 이전 파일을 즉시 교체·삭제하여 누적되지 않습니다. 백업 만료 삭제는 카탈로그 색인을 먼저 갱신한 뒤 패키지 파일을 제거하여 달력과 원본 간 불일치를 막습니다.</p>
      </div>
    </section>
    <section class="panel admin-panel" aria-labelledby="admin-migration-title">
      <div class="panel-header"><h2 class="panel-title" id="admin-migration-title">백업 포맷 마이그레이션</h2><span class="panel-header-note">v1 다중 JSON → v2 단일 패키지(.pack)</span></div>
      <div class="panel-body">
        <dl class="summary-list">
          <dt>활성 저장 포맷</dt><dd>v${esc(String(fmt.currentFormatVersion || 2))} Indexed Pack (.pack) + 월별 카탈로그 (${fmt.catalogHealthy ? `정상 · ${Number(fmt.catalogMonthCount || 0)}개월 세그먼트` : "다음 조회 시 자동 동기화"})</dd>
          <dt>v2 패키지 백업</dt><dd>${Number(fmt.v2RunCount || 0).toLocaleString("en-US")}건 (${esc(formatBytes(fmt.v2Bytes || 0))})</dd>
          <dt>구버전(v1) 백업</dt><dd>${hasLegacy ? `${Number(fmt.legacyV1RunCount).toLocaleString("en-US")}건 · 개별 파일 ${Number(fmt.legacyV1BlobCount).toLocaleString("en-US")}개 (${esc(formatBytes(fmt.legacyV1Bytes || 0))})` : "없음 · 모든 백업이 최신 v2 패키지 형식입니다"}</dd>
          ${fmt.lastMigratedAt ? `<dt>마지막 마이그레이션</dt><dd>${esc(date(fmt.lastMigratedAt))} ${esc(timezone)}</dd>` : ""}
        </dl>
        <div class="admin-checks">
          <label class="check-label"><input type="checkbox" id="admin-prune-legacy" ${merged.pruneLegacy ? "checked" : ""} ${busy || !hasLegacy ? "disabled" : ""}>재독출 해시 검증 완료 후 구버전(v1) 개별 파일 정리</label>
        </div>
        <div class="admin-actions">
          <button class="button" data-action="admin-preview-migration" ${busy || !hasLegacy ? "disabled" : ""}>${icon("search")}전환 미리보기</button>
          <button class="button primary" data-action="admin-run-migration" ${busy || !hasLegacy ? "disabled" : ""}>${icon("refresh")}v2 포맷으로 마이그레이션</button>
        </div>
        <p class="small-text muted">신규 백업은 실행당 1개의 <code>.pack</code> 파일로 저장하고 개별 리소스는 바이트 오프셋 Range 요청으로 읽습니다. 전환 전에도 구버전(v1) 백업을 함께 읽으며, 마이그레이션 시 모든 리소스의 SHA-256 일치 여부를 재검증한 뒤에만 구버전 파일을 정리합니다.</p>
      </div>
    </section>`;
}

export function adminHtml(admin, form, { esc, icon, date, timezone, busy, loading, error }) {
  if (!admin) {
    return `<section class="page-heading"><h1>관리</h1></section>
      <section class="panel"><div class="panel-body">${error
        ? `<div class="notice error" role="alert">${icon("alert")}${esc(error)}</div><button class="button" data-action="admin-reload">${icon("refresh")}다시 조회</button>`
        : `<div class="operation-strip" role="status"><span class="spinner"></span><span>${loading ? "관리 설정을 불러오고 있습니다…" : "관리 설정을 확인합니다…"}</span></div>`}</div></section>`;
  }
  const schedule = admin.schedule;
  const dirty = scheduleDirty(admin, form);
  const timeOk = validTime(form.time);
  const next = schedule.nextRunAt ? `${date(schedule.nextRunAt)} ${timezone}` : "예약 꺼짐";
  const isLocal = admin.storage.archive === "local" && Boolean(admin.storage.path);
  const storage = isLocal
    ? `로컬 저장소 (${esc(admin.storage.path)})`
    : `${esc(admin.storage.account)} / ${esc(admin.storage.container)}`;
  return `<section class="page-heading"><h1>관리</h1></section>
    <section class="panel admin-panel" aria-labelledby="admin-schedule-title">
      <div class="panel-header"><h2 class="panel-title" id="admin-schedule-title">일일 백업 시각</h2><span class="panel-header-note">하루 1회 · KST</span></div>
      <div class="panel-body">
        ${admin.runnerActive ? "" : `<div class="notice warning">${icon("alert")}이 서버에서는 예약 실행기가 꺼져 있습니다. 시각을 저장해도 자동으로 실행되지 않습니다.</div>`}
        <div class="admin-form">
          <label class="field"><span>백업 시각 (KST, 24시간)</span><input type="time" id="admin-time" step="60" required value="${esc(form.time)}" ${busy ? "disabled" : ""}></label>
          <label class="check-label"><input type="checkbox" id="admin-enabled" ${form.enabled ? "checked" : ""} ${busy ? "disabled" : ""}>일일 백업 사용</label>
          <button class="button primary" data-action="admin-save-schedule" ${busy || !dirty || !timeOk ? "disabled" : ""}>${icon("check")}시각 저장</button>
        </div>
        <dl class="summary-list">
          <dt>오늘 상태</dt><dd>${esc(TODAY_LABELS[schedule.today] || schedule.today)}</dd>
          <dt>다음 실행</dt><dd>${esc(next)}</dd>
          <dt>마지막 예약 실행</dt><dd>${lastResult(schedule.last, date, esc)}</dd>
        </dl>
        <p class="small-text muted">저장한 백업 대상 정책으로 백업합니다. 실패하면 ${schedule.retryMinutes}분 뒤 다시 시도하며 하루 최대 ${schedule.maxAttempts}회입니다. 앱이 꺼져 있다가 시각 이후 ${schedule.catchUpHours}시간 안에 켜지면 바로 실행하고, 그보다 늦으면 다음 날 실행합니다. 실행은 웹 앱 프로세스가 담당합니다.</p>
      </div>
    </section>
    ${renderProcedureAdminSection(admin.proceduresState, admin.proceduresSummary, { esc, icon, date, timezone, busy })}
    ${storageManagementHtml(admin, form, { esc, icon, date, timezone, busy, isLocal })}
    <section class="panel admin-panel danger-zone" aria-labelledby="admin-purge-title">
      <div class="panel-header"><h2 class="panel-title" id="admin-purge-title">백업 전체 삭제</h2><span class="panel-header-note">되돌릴 수 없음</span></div>
      <div class="panel-body">
        <div class="notice warning" data-persist>${icon("alert")}${storage} 에 저장된 모든 백업(실행 기록·화면 캐시·복원 계획)을 삭제합니다. 삭제 후에는 복원·복제할 수 없습니다.</div>
        <p class="small-text muted">${isLocal ? "백업 대상 정책, 일일 백업 시각, 작업 이력과 Log Analytics 로그는 유지합니다. 로컬 디스크의 백업 실행 기록·화면 캐시·복원 계획 파일은 즉시 삭제됩니다." : "백업 대상 정책, 일일 백업 시각, 작업 이력과 Log Analytics 로그는 유지합니다. Storage의 일시 삭제·버전 관리·불변 정책 설정에 따라 Azure에 사본이 남거나 삭제가 거부될 수 있습니다."}</p>
        <div class="admin-form">
          <label class="field"><span>확인 1: 범위 값 입력 · <code>${esc(admin.purge.confirmGroup)}</code></span><input type="text" id="admin-confirm-group" autocomplete="off" value="${esc(form.confirmGroup)}" ${busy ? "disabled" : ""}></label>
          <label class="field"><span>확인 2: “${esc(admin.purge.phrase)}” 입력</span><input type="text" id="admin-confirm-phrase" autocomplete="off" value="${esc(form.confirmPhrase)}" ${busy ? "disabled" : ""}></label>
          <button class="button danger" data-action="admin-purge" ${busy || !purgeReady(admin, form) ? "disabled" : ""}>${icon("alert")}모든 백업 삭제</button>
        </div>
      </div>
    </section>`;
}
