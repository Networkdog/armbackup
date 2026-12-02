import {
  WEEKDAYS, HISTORY_KINDS, CALENDAR_FILLS, backupOriginClass, backupOriginLabel,
  calendarWeeks, dateKey, dayCellInnerHtml, dayLabel, heatLevel,
  isManualRunKind, isMutation, navigateCalendar, summarizeHistory,
} from "./change-calendar.mjs";
import { renderDiffWorkbenchHtml } from "./diff-view.mjs";

const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
const errorMessage = (error) => error instanceof Error ? error.message : "변경 이력을 읽지 못했습니다.";
const find = (selector, root) => root.querySelector(selector);
const shortRunKindLabel = (runKind) => (runKind === "scheduled" ? "자동" : runKind === "safety" ? "안전" : "수동");

function diffSummaryText(record) {
  const comp = record?.currentComparison;
  const obs = record?.currentObservation;
  if (!comp) return record?.restoreAllowed ? "복원·복제 가능" : (record?.restoreReason || "상태 확인");
  if (obs?.status === "missing" && obs.confirmed) return "현재 리소스 부재";
  if (comp.status === "same") return "현재와 차이 없음";
  if (comp.status === "unknown") return "현재 비교 미확인";
  return `현재와 Diff ${comp.diffs.length}${comp.truncated ? "+" : ""}개`;
}

function shortDiffBadge(record) {
  const comp = record?.currentComparison;
  const obs = record?.currentObservation;
  if (!comp) return record?.restoreAllowed ? "선택 가능" : "제한";
  if (obs?.status === "missing" && obs.confirmed) return "현재 부재";
  if (comp.status === "same") return "차이 0";
  if (comp.status === "unknown") return "미확인";
  return `Diff ${comp.diffs.length}${comp.truncated ? "+" : ""}`;
}

function comparisonStatusLabel(comp, obs) {
  if (obs?.status === "missing" && obs.confirmed) return "현재 부재 확인";
  if (!comp || comp.status === "unknown") return "비교 미확인";
  if (comp.status === "same") return "현재와 형상 동일";
  return `변경 속성 ${comp.diffs.length}${comp.truncated ? "+" : ""}개`;
}

function formatElapsedSpan(fromIso, toIso) {
  const start = Date.parse(fromIso || "");
  const end = Date.parse(toIso || "");
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return "";
  const diffMins = Math.floor((end - start) / 60_000);
  if (diffMins < 1) return "직전 수집";
  if (diffMins < 60) return `${diffMins}분 경과`;
  const diffHours = Math.floor(diffMins / 60);
  const remMins = diffMins % 60;
  if (diffHours < 24) return remMins > 0 && diffHours < 12 ? `${diffHours}시간 ${remMins}분 경과` : `${diffHours}시간 경과`;
  const diffDays = Math.floor(diffHours / 24);
  const remHours = diffHours % 24;
  return remHours > 0 && diffDays < 7 ? `${diffDays}일 ${remHours}시간 경과` : `${diffDays}일 경과`;
}

export function renderTimepointBridgeHtml({
  steps = [],
  leftEyebrow = "선택한 백업 시점",
  leftBadgeText = "",
  leftBadgeClass = "verified",
  leftPrimary = "",
  leftSecondary = "",
  leftMeta = "",
  elapsedText = "",
  flowState = "same",
  rightEyebrow = "현재 시점",
  rightBadgeText = "",
  rightBadgeClass = "status-same",
  rightPrimary = "",
  rightSecondary = "",
  rightMeta = "",
  ariaLabel = "시점 흐름 비교",
}) {
  const isMulti = Array.isArray(steps) && steps.length >= 2;
  const fallbackPill = flowState === "same" ? "현재와 동일" : flowState === "missing" ? "리소스 삭제됨" : flowState === "changed" ? "이후 형상 변경됨" : "시점 흐름";
  const bridgePill = isMulti
    ? (elapsedText ? `선택 시점 이후 ${elapsedText}` : fallbackPill)
    : (elapsedText || fallbackPill);
  const selectedIdx = isMulti ? Math.max(0, steps.findIndex((step) => step.selected)) : 0;
  const originItemsHtml = isMulti
    ? steps.map((step, idx) => {
        const spanClass = step.selected
          ? "is-selected"
          : idx < selectedIdx
            ? "is-before-selected"
            : "is-after-selected";
        const unverifiedClass = step.unverified ? " is-unverified" : "";
        return `<li class="timepoint-stop is-backup ${spanClass}${unverifiedClass}">
      <button type="button" class="timepoint-step-hit" data-select-record="${esc(step.id)}" aria-pressed="${Boolean(step.selected)}" ${step.selected ? 'aria-current="step"' : ""}>
        <span class="timepoint-rail" aria-hidden="true">
          <span class="timepoint-node step-num">${idx + 1}</span>
          <span class="timepoint-line"></span>
        </span>
        <span class="timepoint-body">
          <span class="timepoint-head">
            <span class="side-eyebrow">${esc(step.eyebrow)}</span>
            ${step.badgeText ? `<span class="side-badge ${esc(step.badgeClass || "unverified")}">${esc(step.badgeText)}</span>` : ""}
          </span>
          <span class="timepoint-main">
            <strong>${esc(step.primary)}</strong>
            ${step.secondary ? `<span>${esc(step.secondary)}</span>` : ""}
          </span>
          ${step.meta ? `<small class="${step.monoMeta ? "mono" : ""}">${esc(step.meta)}</small>` : ""}
        </span>
      </button>
    </li>`;
      }).join("")
    : `<li class="timepoint-stop is-origin">
      <div class="timepoint-rail" aria-hidden="true">
        <span class="timepoint-node"><svg class="icon"><use href="#i-clock"/></svg></span>
        <span class="timepoint-line"></span>
      </div>
      <div class="timepoint-body">
        <div class="timepoint-head">
          <span class="side-eyebrow">${esc(leftEyebrow)}</span>
          ${leftBadgeText ? `<span class="side-badge ${esc(leftBadgeClass)}">${esc(leftBadgeText)}</span>` : ""}
        </div>
        <div class="timepoint-main">
          <strong>${esc(leftPrimary)}</strong>
          ${leftSecondary ? `<span>${esc(leftSecondary)}</span>` : ""}
        </div>
        ${leftMeta ? `<small class="mono">${esc(leftMeta)}</small>` : ""}
      </div>
    </li>`;
  return `<ol class="timepoint-bridge${isMulti ? " is-multi" : ""} state-${esc(flowState)}" aria-label="${esc(ariaLabel)}">
    ${originItemsHtml}
    <li class="timepoint-connector" aria-hidden="true">
      <div class="timepoint-rail">
        <span class="timepoint-line"></span>
        <span class="timepoint-delta-pill">${esc(bridgePill)}<svg class="icon"><use href="#i-arrow"/></svg></span>
        <span class="timepoint-line"></span>
      </div>
    </li>
    <li class="timepoint-stop is-current state-${esc(flowState)}">
      <div class="timepoint-rail" aria-hidden="true">
        <span class="timepoint-line"></span>
        <span class="timepoint-node"><svg class="icon"><use href="#i-${flowState === "same" ? "check" : flowState === "missing" ? "alert" : flowState === "unknown" ? "help" : "edit"}"/></svg></span>
      </div>
      <div class="timepoint-body">
        <div class="timepoint-head">
          <span class="side-eyebrow">${esc(rightEyebrow)}</span>
          ${rightBadgeText ? `<span class="side-badge ${esc(rightBadgeClass)}">${esc(rightBadgeText)}</span>` : ""}
        </div>
        <div class="timepoint-main">
          <strong>${esc(rightPrimary)}</strong>
          ${rightSecondary ? `<span>${esc(rightSecondary)}</span>` : ""}
        </div>
        ${rightMeta ? `<small>${esc(rightMeta)}</small>` : ""}
      </div>
    </li>
  </ol>`;
}

export class HistoryPanel {
  constructor(root, {
    load, detail, timezone = "Asia/Seoul", mode = "live-lab", onCurrent = null,
    initial = null, onRestore = null, onSelectBackup = null, fixedItem = false, busy = false,
  }) {
    this.root = root; this.load = load; this.detail = detail; this.timezone = timezone;
    this.mode = mode; this.onCurrent = onCurrent; this.fixedItem = fixedItem;
    this.onRestore = onRestore; this.onSelectBackup = onSelectBackup; this.busy = busy;
    this.weeks = 53; this.metric = "resources"; this.filters = { customer: "", type: "", query: "" };
    this.selectedDate = ""; this.selectedRecordId = ""; this.selectedRunId = "";
    this.activeAction = ""; this.hoverDate = ""; this.hoverRecordId = "";
    this.diffFilter = "all";
    this.selectedEvent = null; this.showAll = false; this.page = 0;
    if (initial) {
      if (initial.weeks) this.weeks = initial.weeks;
      if (initial.metric) this.metric = initial.metric;
      if (initial.filters) this.filters = { ...this.filters, ...initial.filters };
      if (initial.selectedDate) this.selectedDate = initial.selectedDate;
      if (initial.selectedRecordId) this.selectedRecordId = initial.selectedRecordId;
      if (initial.selectedRunId) this.selectedRunId = initial.selectedRunId;
      if (initial.activeAction) this.activeAction = initial.activeAction;
      if (initial.showAll !== undefined) this.showAll = initial.showAll;
    }
    if (this.onRestore) this.metric = "backups";
    this.generation = 0; this.detailGeneration = 0; this.controller = new AbortController();
    root.addEventListener("click", (event) => this.click(event), { signal: this.controller.signal });
    root.addEventListener("change", (event) => this.change(event), { signal: this.controller.signal });
    root.addEventListener("input", (event) => this.input(event), { signal: this.controller.signal });
    root.addEventListener("keydown", (event) => this.key(event), { signal: this.controller.signal });
    root.addEventListener("mouseover", (event) => this.preview(event), { signal: this.controller.signal });
    root.addEventListener("focusin", (event) => this.preview(event), { signal: this.controller.signal });
    root.addEventListener("mouseout", (event) => this.resetPreview(event), { signal: this.controller.signal });
    root.addEventListener("focusout", (event) => this.resetPreview(event), { signal: this.controller.signal });
    this.reload();
  }

  destroy() { this.generation++; this.detailGeneration++; this.controller.abort(); }
  snapshot() {
    return {
      weeks: this.weeks, metric: this.metric, filters: { ...this.filters },
      selectedDate: this.selectedDate, selectedRecordId: this.selectedRecordId,
      selectedRunId: this.selectedRecord()?.afterRunId || this.selectedRunId || "",
      activeAction: this.activeAction, showAll: this.showAll,
    };
  }

  tzLabel() { return this.timezone === "UTC" ? "UTC" : "KST"; }

  formatClock(value) {
    if (!value) return "미확인";
    return new Intl.DateTimeFormat("en-GB", {
      timeZone: this.timezone, hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
    }).format(new Date(value));
  }

  formatDateTime(value) {
    if (!value) return "미확인";
    const parts = Object.fromEntries(new Intl.DateTimeFormat("en-CA", {
      timeZone: this.timezone, year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
    }).formatToParts(new Date(value)).map((part) => [part.type, part.value]));
    return `${parts.year}.${parts.month}.${parts.day} ${parts.hour}:${parts.minute}:${parts.second}`;
  }

  selectedRecord() {
    if (!this.data || !this.selectedDate) return null;
    const records = this.summaries?.get(this.selectedDate)?.records || [];
    if (!records.length) return null;
    if (this.selectedRecordId) {
      const exact = records.find((item) => item.id === this.selectedRecordId);
      if (exact) return exact;
    }
    return records.find((item) => item.runKind !== "safety" && (item.restoreAllowed || item.cloneAllowed))
      || records.find((item) => item.restoreAllowed || item.cloneAllowed)
      || records[0];
  }

  setActiveAction(action) {
    this.activeAction = action || "";
    this.root?.querySelectorAll?.("[data-restore-intent]").forEach((btn) => {
      const active = btn.dataset.restoreIntent === this.activeAction;
      btn.setAttribute("aria-pressed", String(active));
      btn.classList.toggle("active-choice", active);
      if (btn.dataset.restoreIntent === "restore") {
        btn.classList.toggle("primary", active || !this.activeAction);
      } else {
        btn.classList.toggle("primary", active);
      }
    });
  }

  async reload(force = false) {
    const version = ++this.generation;
    this.detailGeneration++;
    this.root.innerHTML = `<div class="history-loading" role="status"><span class="spinner"></span>${this.onRestore ? "날짜별 백업 목록을 준비하고 있습니다…" : "검증된 일반 백업의 이전·이후 형상을 읽고 있습니다. 실제 Azure 현재값을 과거 날짜에 넣지 않습니다."}</div>`;
    try {
      const data = await this.load(force);
      if (version !== this.generation) return;
      if (!Array.isArray(data.records) || !Array.isArray(data.observations)) throw new Error("변경 이력 데이터 형식이 올바르지 않습니다.");
      this.data = data;
      this.selectedEvent = null;
      this.render();
    } catch (error) {
      if (version !== this.generation) return;
      this.root.innerHTML = `<div class="notice error" role="alert">${esc(errorMessage(error))}</div><button class="button" data-history="reload">이력 다시 읽기</button>`;
    }
  }

  resolveInitialSelection(visible) {
    if (!this.onRestore) {
      if (!visible.some((cell) => cell.date === this.selectedDate)) {
        const today = visible.at(-1)?.date || "";
        this.selectedDate = [...visible].reverse().find((cell) => cell.value > 0)?.date
          || [...visible].reverse().find((cell) => cell.summary?.records.length)?.date || today;
      }
      return;
    }
    if (this.selectedRecordId) {
      const record = this.data.records.find((item) => item.id === this.selectedRecordId);
      if (record) {
        const d = dateKey(record.at, this.timezone);
        if (visible.some((cell) => cell.date === d)) {
          this.selectedDate = d;
          return;
        }
      }
      this.selectedRecordId = "";
    }
    if (this.selectedRunId) {
      const record = this.data.records.find((item) => item.afterRunId === this.selectedRunId);
      if (record) {
        const d = dateKey(record.at, this.timezone);
        if (visible.some((cell) => cell.date === d)) {
          this.selectedDate = d;
          this.selectedRecordId = record.id;
          return;
        }
      }
      this.selectedRunId = "";
    }
    if (this.selectedDate && visible.some((cell) => cell.date === this.selectedDate)) {
      const rec = this.selectedRecord();
      this.selectedRecordId = rec?.id || "";
      return;
    }
    const latest = [...visible].reverse().find((cell) =>
      (cell.summary?.records || []).some((item) => item.restoreAllowed || item.cloneAllowed),
    ) || [...visible].reverse().find((cell) => cell.value > 0);
    if (latest) {
      this.selectedDate = latest.date;
      const rec = this.selectedRecord();
      this.selectedRecordId = rec?.id || "";
      this.selectedRunId = rec?.afterRunId || "";
      return;
    }
    this.selectedDate = "";
    this.selectedRecordId = "";
  }

  existenceOptions() {
    if (!this.fixedItem || !this.data?.resourcesMeta) return {};
    const explicit = this.data.targetResourceId ? this.data.targetResourceId.toLowerCase() : "";
    const uniqueIds = [...new Set((this.data.records || []).map((item) => item.resourceId?.toLowerCase()).filter(Boolean))];
    const rid = explicit || (uniqueIds.length === 1 ? uniqueIds[0] : "");
    const meta = rid ? this.data.resourcesMeta[rid] : null;
    if (!meta) return {};
    const existedFromDate = meta.createdAt && Number.isFinite(Date.parse(meta.createdAt))
      ? dateKey(meta.createdAt, this.timezone) : "";
    const absentDates = new Set(
      (meta.absentTimestamps || []).filter((at) => Number.isFinite(Date.parse(at))).map((at) => dateKey(at, this.timezone)),
    );
    return { existedFromDate, missingNow: Boolean(meta.missingNow), absentDates };
  }

  matrixCellView(cell) {
    if (cell.future) return { classes: "future", inner: "", label: dayLabel(cell, this.metric) };
    if (cell.state === "absent") return { classes: "absent", inner: "", label: dayLabel(cell, this.metric) };
    if (cell.state === "removed" && !(cell.summary?.records?.length)) {
      return { classes: "removed", inner: dayCellInnerHtml(0, { deleted: true }), label: dayLabel(cell, this.metric) };
    }
    const origin = backupOriginClass(cell.summary?.backupOrigin || "");
    const records = cell.summary?.records || [];
    const multi = records.length >= 2 ? "multi-day" : "";
    const hasBaseline = (cell.summary?.firstResources || 0) > 0;
    if (!this.onRestore) {
      if (cell.state === "unobserved") return { classes: "unobserved", inner: "", label: dayLabel(cell, this.metric) };
      if (cell.state === "baseline") {
        return { classes: ["baseline", origin, multi].filter(Boolean).join(" "), inner: "", label: dayLabel(cell, this.metric) };
      }
      return {
        classes: [
          `heat-${cell.level}`,
          cell.state === "partial" ? "partial" : "",
          hasBaseline ? "baseline-ring" : "",
          origin,
          multi,
        ].filter(Boolean).join(" "),
        inner: dayCellInnerHtml(cell.value),
        label: dayLabel(cell, this.metric),
      };
    }
    if (!records.length) {
      const failedNote = cell.summary?.failedRuns ? ` · 미검증 백업 ${cell.summary.failedRuns}개` : "";
      return { classes: "unobserved", inner: "", label: `${cell.date} ${WEEKDAYS[cell.row]}요일 · 백업 없음${failedNote}` };
    }
    const changes = cell.summary?.occurrences || 0;
    const originText = backupOriginLabel(cell.summary?.backupOrigin || "");
    const partial = cell.state === "partial" ? "partial" : "";
    const onlyUnverified = cell.state === "partial" && !cell.summary?.comparedResources && !hasBaseline && changes === 0;
    const base = changes > 0 ? `heat-${Math.max(1, heatLevel(changes))}`
      : onlyUnverified ? "partial backed-partial"
        : cell.state === "baseline" ? "baseline" : "heat-0";
    const baselineRing = hasBaseline && base !== "baseline" ? "baseline-ring" : "";
    const eventParts = [`백업 ${records.length}회`];
    if (originText) eventParts.push(originText);
    if (hasBaseline) eventParts.push("첫 백업");
    if (changes > 0) eventParts.push(`변경 ${changes}회`);
    else if (!hasBaseline && !onlyUnverified) eventParts.push("변경 없음");
    if (cell.state === "partial") eventParts.push("일부 미확인");
    const label = `${cell.date} ${WEEKDAYS[cell.row]}요일 · ${eventParts.join(" · ")} (${records.map((r) => this.formatClock(r.capturedAt || r.at)).join(", ")})`;
    return {
      classes: [base, !base.includes("partial") ? partial : "", baselineRing, origin, multi].filter(Boolean).join(" "),
      inner: dayCellInnerHtml(changes),
      label,
    };
  }

  previewDetailText(record) {
    if (!record) return "";
    const status = record.restoreAllowed ? "복원·복제 가능" : (record.restoreReason || "실행 제한");
    const stepText = record.kind === "changed" ? `직전 백업 대비 변경(${record.propertyCount}${record.truncated ? "+" : ""}개)`
      : record.kind === "baseline" ? "첫 백업"
        : record.kind === "unknown" ? "직전 비교 미확인" : "직전과 동일";
    return `${this.formatClock(record.capturedAt || record.at)} ${this.tzLabel()} · ${record.label} · ${stepText} · ${diffSummaryText(record)} · ${status}`;
  }

  previewHtml(cell) {
    if (!this.onRestore) {
      return esc(cell ? dayLabel(cell, this.metric) : "");
    }
    if (!cell) {
      return `<div class="calendar-preview-row"><span class="calendar-preview-hint">네모칸에 마우스를 올리면 해당 날짜의 백업 시점 정보가 여기에 표시됩니다. 네모칸을 클릭해 백업 시점을 선택하세요.</span><span class="calendar-preview-tz">${this.tzLabel()}</span></div>`;
    }
    const weekday = `${WEEKDAYS[cell.row]}요일`;
    if (cell.future) {
      return `<div class="calendar-preview-row"><span class="preview-day-title"><strong>${esc(cell.date)} ${weekday}</strong></span><span class="preview-record-detail muted">아직 관측할 수 없는 미래 날짜</span><span class="calendar-preview-tz">${this.tzLabel()}</span></div>`;
    }
    if (cell.state === "absent") {
      const reasonText = cell.existedFromDate
        ? `리소스 생성 이전 시점 (생성일 ${cell.existedFromDate})`
        : "리소스 부재 확인 시점";
      return `<div class="calendar-preview-row"><span class="preview-day-title"><strong>${esc(cell.date)} ${weekday}</strong><span class="preview-state-pill absent">리소스 없음</span></span><span class="preview-record-detail muted">${esc(reasonText)}</span><span class="calendar-preview-tz">${this.tzLabel()}</span></div>`;
    }
    const records = cell.summary?.records || [];
    const failedNote = cell.summary?.failedRuns ? ` · 미검증 백업 ${cell.summary.failedRuns}개` : "";
    if (!records.length && cell.state === "removed") {
      return `<div class="calendar-preview-row"><span class="preview-day-title"><strong>${esc(cell.date)} ${weekday}</strong><span class="preview-state-pill removed">현재 부재</span></span><span class="preview-record-detail muted">현재 리소스 부재(삭제) 확인됨 · 보관된 백업 없음${esc(failedNote)}</span><span class="calendar-preview-tz">${this.tzLabel()}</span></div>`;
    }
    if (!records.length) {
      return `<div class="calendar-preview-row"><span class="preview-day-title"><strong>${esc(cell.date)} ${weekday}</strong><span class="preview-state-pill unobserved">백업 없음</span></span><span class="preview-record-detail muted">리소스가 존재했으나 보관된 백업이 없습니다${esc(failedNote)}</span><span class="calendar-preview-tz">${this.tzLabel()}</span></div>`;
    }
    const activeRecord = (this.hoverRecordId && records.find((item) => item.id === this.hoverRecordId))
      || (cell.date === this.selectedDate ? this.selectedRecord() : null)
      || records.find((item) => item.restoreAllowed || item.cloneAllowed)
      || records[0];
    const dayChanges = cell.summary?.occurrences || 0;
    if (records.length === 1) {
      const rec = records[0];
      const chosen = cell.date === this.selectedDate && this.selectedRecord()?.id === rec.id;
      const pillKind = isManualRunKind(rec.runKind) ? "manual" : "auto";
      const detail = `${this.previewDetailText(rec)}${failedNote}`;
      return `<div class="calendar-preview-row"><span class="preview-day-title"><strong>${esc(cell.date)} ${weekday}</strong><span class="preview-state-pill ${pillKind}">${esc(shortRunKindLabel(rec.runKind))} 백업</span></span><span class="preview-record-detail" title="${esc(detail)}">${esc(detail)}</span>${chosen ? '<span class="preview-selected-pill">선택됨</span>' : ""}<span class="calendar-preview-tz">${this.tzLabel()}</span></div>`;
    }
    const activeDetail = `${this.previewDetailText(activeRecord)}${failedNote}`;
    return `<div class="calendar-preview-row multi-run"><span class="preview-day-title"><strong>${esc(cell.date)} ${weekday}</strong><span class="multi-backup-badge">하루 ${records.length}회 백업${dayChanges ? ` · 변경 ${dayChanges}회` : ""}</span></span><div class="day-run-chips" role="group" aria-label="${esc(cell.date)} 백업 시점 선택">${records.map((rec) => {
      const isSelected = cell.date === this.selectedDate && this.selectedRecord()?.id === rec.id;
      return `<button type="button" class="day-run-chip ${isSelected ? "active" : ""}" data-select-record="${esc(rec.id)}" aria-pressed="${isSelected}" title="${esc(this.previewDetailText(rec))}"><time>${esc(this.formatClock(rec.capturedAt || rec.at))}</time><span>${esc(shortRunKindLabel(rec.runKind))}</span><em>${esc(shortDiffBadge(rec))}</em></button>`;
    }).join("")}</div><span class="preview-record-detail" title="${esc(activeDetail)}">${esc(activeDetail)}</span><span class="calendar-preview-tz">${this.tzLabel()}</span></div>`;
  }

  render() {
    this.summaries = summarizeHistory(this.data, this.timezone, this.filters);
    const today = dateKey(this.data.generatedAt, this.timezone);
    this.columns = calendarWeeks(today, this.weeks, this.summaries, this.metric, this.existenceOptions());
    this.cells = this.columns.flatMap((column) => column.days);
    const visible = this.cells.filter((cell) => !cell.future);
    this.resolveInitialSelection(visible);
    const chosen = this.selectedDate ? this.cells.find((cell) => cell.date === this.selectedDate) : null;
    const defaultFocusCell = chosen
      || [...visible].reverse().find((cell) => cell.value > 0)
      || visible.at(-1);
    this.focusIndex = defaultFocusCell.index;
    const values = visible.filter((cell) => cell.value > 0);
    const changed = new Set(values.flatMap((cell) => cell.summary.records.filter(isMutation).map((record) => record.resourceId.toLowerCase())));
    const customers = [...new Set(this.data.records.flatMap((record) => record.customers))].sort();
    const types = [...new Map(this.data.records.map((record) => [record.resourceType, record.typeLabel])).entries()];
    const monthly = [];
    for (const column of this.columns) {
      const monthCell = column.days.find((cell) => !cell.future && cell.date.endsWith("-01")) || column.days[0];
      const month = monthCell.date.slice(0, 7);
      const previous = monthly.at(-1);
      if (!previous || previous.month !== month) monthly.push({ month, text: `${Number(month.slice(5))}월`, span: 1 });
      else previous.span++;
    }
    const compact = this.onRestore && this.fixedItem;
    const pipSamples = [[1, 1], [2, 2], [2, 3], [3, 4], [4, 6]];
    this.root.innerHTML = `
      ${this.onRestore ? "" : '<div class="history-title"><h2>변경 달력</h2><button class="button" data-history="reload">이력 새로고침</button></div>'}
      ${compact ? "" : `<div class="history-toolbar"><label>기간<select data-history-field="weeks" aria-label="달력 기간"><option value="53" ${this.weeks === 53 ? "selected" : ""}>최근 1년 · 53주</option><option value="26" ${this.weeks === 26 ? "selected" : ""}>최근 6개월 · 26주</option><option value="13" ${this.weeks === 13 ? "selected" : ""}>최근 3개월 · 13주</option></select></label>${this.onRestore ? "" : `<label>색상 기준<select data-history-field="metric" aria-label="변경 달력 색상 기준"><option value="resources" ${this.metric === "resources" ? "selected" : ""}>변경 자원 수</option><option value="properties" ${this.metric === "properties" ? "selected" : ""}>속성 변경 발생 수</option></select></label>`}
      ${this.fixedItem ? "" : `<select data-history-field="customer" aria-label="변경 이력 고객 필터"><option value="">모든 고객 태그</option>${customers.map((customer) => `<option ${this.filters.customer === customer ? "selected" : ""}>${esc(customer)}</option>`).join("")}</select><select data-history-field="type" aria-label="변경 이력 종류 필터"><option value="">모든 리소스 종류</option>${types.map(([type, label]) => `<option value="${esc(type)}" ${this.filters.type === type ? "selected" : ""}>${esc(label)}</option>`).join("")}</select><input type="search" data-history-field="query" aria-label="변경 이력 검색" placeholder="자원·고객 이름 검색" value="${esc(this.filters.query)}">`}${this.onRestore ? '<button class="button history-reload" data-history="reload">목록 새로고침</button>' : ""}</div>`}
      ${compact ? "" : `<div class="history-overview"><span><strong>${values.length}</strong> ${this.onRestore ? "백업이 있는 날" : "변화가 감지된 날"}</span>${this.fixedItem ? "" : `<span><strong>${this.onRestore ? new Set(visible.flatMap((cell) => (cell.summary?.records || []).map((record) => record.resourceId.toLowerCase()))).size : changed.size}</strong> ${this.onRestore ? "백업 자원" : "서로 다른 변경 자원"}</span>`}<span class="history-source">${esc(this.mode === "design-preview" ? "명시적 예시 데이터" : this.data.source)} · ${this.tzLabel()}</span></div>`}
      <div class="calendar-zone">
        <div class="calendar-preview" aria-live="polite">${this.previewHtml(chosen)}</div>
        <div class="calendar-scroll" tabindex="-1"><table class="activity-matrix" role="grid" aria-label="${this.onRestore ? "복원할 백업 날짜 선택 격자" : "일별 형상 변경 달력"}" aria-rowcount="7" aria-colcount="${this.weeks + 1}"><thead><tr aria-hidden="true"><th></th>${monthly.map((month) => `<th colspan="${month.span}">${esc(month.text)}</th>`).join("")}</tr></thead><tbody>${WEEKDAYS.map((weekday, row) => `<tr role="row" aria-rowindex="${row + 1}"><th scope="row" role="rowheader" aria-colindex="1" class="weekday-label">${weekday}</th>${this.columns.map((column) => {
        const cell = column.days[row];
        const view = this.matrixCellView(cell);
        return `<td role="gridcell" aria-colindex="${column.column + 2}"><button type="button" class="day-cell ${view.classes} ${cell.date === this.selectedDate ? "selected" : ""}" data-calendar-index="${cell.index}" data-date="${cell.date}" ${this.onRestore && cell.value >= 2 ? `data-backup-count="${cell.value}"` : ""} tabindex="${cell.index === this.focusIndex ? 0 : -1}" aria-label="${esc(view.label)}" aria-pressed="${cell.date === this.selectedDate}" ${cell.future ? "disabled" : ""}>${view.inner}</button></td>`;
      }).join("")}</tr>`).join("")}</tbody></table></div>
      </div>
      <div class="calendar-legend"><span><i class="day-cell absent" aria-hidden="true"></i>리소스 없음(생성 전)</span><span><i class="day-cell unobserved" aria-hidden="true"></i>${this.onRestore ? "백업 없음" : "미관측(백업 없음)"}</span><span><i class="day-cell baseline" aria-hidden="true"></i>첫 백업</span><span><i class="day-cell heat-0" aria-hidden="true"></i>백업됨</span><span class="heat-scale">변경 횟수 ${pipSamples.map(([level, num]) => `<i class="day-cell heat-${level}" aria-hidden="true">${dayCellInnerHtml(num)}</i>`).join("")} <small>(점 1~6+=횟수)</small></span><span><i class="day-cell heat-0 backup-manual" aria-hidden="true"></i>수동 백업(상단선)</span><span><i class="day-cell heat-0 multi-day" aria-hidden="true"></i>다회 백업(하단선)</span><span><i class="day-cell heat-2 backup-manual multi-day" aria-hidden="true">${dayCellInnerHtml(2)}</i>복합 중첩</span><span><i class="day-cell partial" aria-hidden="true"></i>비교 미확인</span></div>
      ${this.onRestore ? "" : '<div class="history-method"><strong>백업 관측 기준</strong> 변경은 이전·이후 백업 사이에 일어난 사실만 확인합니다. 셀의 날짜는 이후 백업의 관측일이며 실제 변경 시각을 확정하지 않습니다. 같은 자원이 하루 여러 번 바뀌어도 ‘자원 수’에서는 1개입니다.</div>'}
      ${this.data.historyLimited ? `<div class="notice warning" data-persist>최근 ${this.data.runLimit}개 백업만 읽었습니다. ${this.onRestore ? "더 오래된 백업은 이 탐색 목록에 포함되지 않습니다." : "더 오래된 날짜의 미관측 칸을 변화 없음으로 해석하지 마세요."}</div>` : ""}
      ${this.data.warnings.length ? `<details class="history-warnings"><summary>미검증 백업 ${this.data.warnings.length}개 · 수집/비교 누락 확인</summary><ul>${this.data.warnings.map((warning) => `<li>${esc(warning)}</li>`).join("")}</ul></details>` : ""}
      <div class="history-day-root"></div><div class="history-detail-root"></div>`;
    this.renderDay();
    const scroller = find(".calendar-scroll", this.root);
    scroller.scrollLeft = scroller.scrollWidth;
  }

  renderDay() {
    if (this.onRestore) { this.renderBackups(); return; }
    const summary = this.summaries.get(this.selectedDate);
    const root = find(".history-day-root", this.root);
    const records = (summary?.records || []).filter((record) => this.showAll || isMutation(record) || record.kind === "unknown");
    const pages = Math.max(1, Math.ceil(records.length / 12));
    this.page = Math.min(this.page, pages - 1);
    const rows = records.slice(this.page * 12, (this.page + 1) * 12);
    root.innerHTML = `<section class="history-day"><div class="history-day-heading"><div><p class="heading-eyebrow">DAY EXPLORER</p><h3>${esc(this.selectedDate)} <span>${WEEKDAYS[(new Date(`${this.selectedDate}T00:00:00Z`).getUTCDay() + 6) % 7]}요일</span></h3></div><div class="history-day-nav"><button class="button small" data-history="previous-change">이전 변화일</button><button class="button small" data-history="next-change">다음 변화일</button></div></div>
      <div class="day-metrics"><div><strong>${summary?.changedResources || 0}</strong><span title="변경 자원 · 중복 제외">변경 자원 · 중복 제외</span></div><div><strong>${summary?.properties || 0}${summary?.truncated ? "+" : ""}</strong><span title="속성 변경 발생 수">속성 변경 발생 수</span></div><div><strong>${summary?.occurrences || 0}</strong><span title="형상/목록 변동 기록">형상/목록 변동 기록</span></div><div><strong>${summary?.comparedResources || 0}</strong><span title="이전 형상과 비교한 자원">이전 형상과 비교한 자원</span></div></div>
      ${summary?.failedRuns || summary?.unknownResources ? `<div class="notice warning">미검증 백업 ${summary.failedRuns}개 · 비교 미확인 자원 ${summary.unknownResources}개가 있습니다. 빈 값이나 0건을 전체 변화 없음으로 단정하지 마세요.</div>` : ""}
      ${summary?.observations.some((observation) => observation.scopeChanged) ? '<div class="notice warning">이날 수집 대상/정책 범위가 바뀌었습니다. 목록에서 빠진 자원을 자동 삭제로 판정하지 않았습니다.</div>' : ""}
      <div class="history-list-toolbar"><span>${records.length}개 기록 · 시간순 탐색</span><label class="check-label"><input type="checkbox" data-history-field="showAll" ${this.showAll ? "checked" : ""}>변화 없는 관측·첫 기록도 보기</label></div>
      ${rows.length ? `<div class="history-events">${rows.map((record) => `<button class="history-event ${record.id === this.selectedEvent?.id ? "active" : ""}" data-history-event="${esc(record.id)}"><span class="event-kind ${record.kind}">${HISTORY_KINDS[record.kind]}</span><span class="history-event-name"><strong>${esc(record.name)}</strong><small>${esc(record.typeLabel)} · ${esc(record.customers.join(" / ") || "고객 태그 없음")}</small></span><span class="history-event-count">${record.propertyCount}${record.truncated ? "+" : ""}<small>속성</small></span><time>${new Intl.DateTimeFormat("en-GB", { timeZone: this.timezone, hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" }).format(new Date(record.at))}</time><span class="event-arrow" aria-hidden="true">→</span></button>`).join("")}</div>` : `<div class="history-empty">${!summary?.records.length ? "이 날짜에는 필터 대상의 백업 관측 기록이 없습니다." : summary.state === "baseline" ? "첫 관측만 있어 이전 형상과 비교할 수 없습니다. ‘모든 관측’에서 기준 기록을 확인하세요." : "표시한 백업 비교에서 변화가 감지되지 않았습니다. 기록되지 않은 시점의 변화까지 없었다는 뜻은 아닙니다."}</div>`}
      <div class="history-pagination"><button class="button ghost small" data-history="previous-page" ${this.page === 0 ? "disabled" : ""}>이전</button><span>${this.page + 1} / ${pages}</span><button class="button ghost small" data-history="next-page" ${this.page + 1 >= pages ? "disabled" : ""}>다음</button></div></section>`;
  }

  renderBackups() {
    const dayRoot = find(".history-day-root", this.root);
    if (!dayRoot) return;
    if (!this.selectedDate) {
      dayRoot.innerHTML = "";
      return;
    }
    const dayRecords = this.summaries.get(this.selectedDate)?.records || [];
    const rec = this.selectedRecord();
    if (!rec) {
      const selectedCell = this.cells.find((item) => item.date === this.selectedDate);
      const emptyMessage = selectedCell?.state === "absent"
        ? `<strong>${esc(this.selectedDate)}</strong>은 리소스 생성 이전(리소스 없음) 시점이어서 백업이 없습니다. 초록(백업 있음) 또는 파랑(변경 있음) 네모칸을 선택하세요.`
        : selectedCell?.state === "removed"
          ? `<strong>${esc(this.selectedDate)}</strong>은 현재 리소스 부재(삭제) 확인 시점이며 해당일 백업이 없습니다. 이전 백업 시점 네모칸을 선택해 복원·복제할 수 있습니다.`
          : `<strong>${esc(this.selectedDate)}</strong>에는 리소스가 존재했으나 보관된 백업이 없습니다. 초록(백업 있음) 또는 파랑(변경 있음) 네모칸을 선택하세요.`;
      dayRoot.innerHTML = `<div class="restore-selection-prompt">${emptyMessage}</div>`;
      return;
    }
    const comp = rec.currentComparison || { status: "unknown", reason: "비교 데이터 없음", diffs: [], truncated: false };
    const obs = rec.currentObservation;
    const tz = this.tzLabel();
    const restoreAllowed = Boolean(rec.restoreAllowed);
    const cloneAllowed = Boolean(rec.cloneAllowed ?? rec.restoreAllowed);
    const currentStateText = obs?.status === "present" ? "현재 있음"
      : obs?.status === "missing" && obs.confirmed ? "현재 부재 확인 (삭제됨)"
        : "현재 상태 미확인";
    const actorText = obs?.actor
      ? `최근 변경: ${obs.actor.caller} (${this.formatDateTime(obs.actor.at)})`
      : obs?.code ? `조회 상태: ${obs.code}` : "최근 변경 주체 미확인";
    const diffHtml = comp.diffs.length
      ? renderDiffWorkbenchHtml(comp.diffs, {
          truncated: comp.truncated,
          leftTitle: "선택한 백업 값",
          rightTitle: "현재 시점 값",
          ariaLabel: "선택한 백업 시점과 현재 시점의 Diff 속성",
          filterKind: this.diffFilter || "all",
          enableFilter: true,
        })
      : comp.status === "same"
        ? '<div class="diff-empty-state"><svg class="icon" aria-hidden="true"><use href="#i-check"/></svg><span>선택한 백업 시점과 현재 시점의 검토 범위 속성이 동일합니다 (Diff 없음).</span></div>'
        : `<div class="diff-empty-state unconfirmed"><svg class="icon" aria-hidden="true"><use href="#i-info"/></svg><span>비교 미확인 · ${esc(comp.reason || "백업 무결성 또는 현재 조회 상태를 확인해 주세요.")}</span></div>`;
    const actionHint = !restoreAllowed && !cloneAllowed
      ? esc(rec.restoreReason || "이 백업 시점은 복원·복제를 실행할 수 없습니다.")
      : "선택한 시점으로 설정을 되돌리거나 새 리소스로 복제합니다.";
    const flowState = obs?.status === "missing" && obs.confirmed
      ? "missing"
      : !comp || comp.status === "unknown"
        ? "unknown"
        : comp.status === "same"
          ? "same"
          : "changed";
    const elapsedText = formatElapsedSpan(rec.capturedAt || rec.at, obs?.observedAt || this.data?.generatedAt || "");
    const chronologicalRecords = dayRecords.length >= 2
      ? [...dayRecords].sort(
          (a, b) => (a.capturedAt || a.at || "").localeCompare(b.capturedAt || b.at || "") || a.id.localeCompare(b.id),
        )
      : [];
    const multiSteps = chronologicalRecords.map((item, idx) => {
      const selected = item.id === rec.id;
      const itemComp = item.currentComparison;
      const itemObs = item.currentObservation;
      const siblingBadgeClass = !item.complete ? "unverified"
        : itemObs?.status === "missing" && itemObs.confirmed ? "status-critical"
          : !itemComp || itemComp.status === "unknown" ? "status-unknown"
            : itemComp.status === "same" ? "status-same" : "status-warning";
      const siblingBadgeText = !item.complete ? "미검증" : shortDiffBadge(item);
      const siblingMeta = item.kind === "changed"
        ? `직전 백업 대비 변경 ${item.propertyCount}${item.truncated ? "+" : ""}개`
        : item.kind === "baseline"
          ? "첫 백업 기록"
          : item.kind === "unknown"
            ? `Run ${item.afterRunId}`
            : "직전 백업과 동일";
      return {
        id: item.id,
        selected,
        unverified: !item.complete,
        eyebrow: selected ? `${idx + 1}회차 · 선택한 백업 시점` : `${idx + 1}회차 · ${shortRunKindLabel(item.runKind)} 백업`,
        badgeText: selected ? (item.complete ? "무결성 검증됨" : "미검증") : siblingBadgeText,
        badgeClass: selected ? (item.complete ? "verified" : "unverified") : siblingBadgeClass,
        primary: selected
          ? `${this.formatDateTime(item.capturedAt || item.at)} ${tz}`
          : `${this.formatClock(item.capturedAt || item.at)} ${tz}`,
        secondary: item.label,
        meta: selected
          ? `Run ${item.afterRunId}${item.apiVersion ? ` · API ${item.apiVersion}` : ""}`
          : siblingMeta,
        monoMeta: selected,
      };
    });
    const bridgeHtml = renderTimepointBridgeHtml({
      steps: multiSteps,
      leftEyebrow: "선택한 백업 시점",
      leftBadgeText: rec.complete ? "무결성 검증됨" : "미검증",
      leftBadgeClass: rec.complete ? "verified" : "unverified",
      leftPrimary: `${this.formatDateTime(rec.capturedAt || rec.at)} ${tz}`,
      leftSecondary: rec.label,
      leftMeta: `Run ${rec.afterRunId}${rec.apiVersion ? ` · API ${rec.apiVersion}` : ""}`,
      elapsedText,
      flowState,
      rightEyebrow: "현재 시점",
      rightBadgeText: comparisonStatusLabel(comp, obs),
      rightBadgeClass: `status-${comp.status}`,
      rightPrimary: currentStateText,
      rightSecondary: obs?.observedAt ? `${this.formatDateTime(obs.observedAt)} ${tz} 관측` : "",
      rightMeta: `${actorText}${obs?.apiVersion ? ` · API ${obs.apiVersion}` : ""}`,
      ariaLabel: multiSteps.length >= 2
        ? `${this.selectedDate} 백업 ${multiSteps.length}개 시점과 현재 시점 흐름`
        : "선택한 백업 시점에서 현재 시점으로의 형상 흐름",
    });
    dayRoot.innerHTML = `<section class="restore-comparison" aria-label="선택한 백업과 현재 시점 비교">
      ${bridgeHtml}
      ${diffHtml}
      <div class="comparison-actions">
        <span class="comparison-action-hint ${!restoreAllowed && !cloneAllowed ? "blocked" : ""}">${actionHint}</span>
        <div class="comparison-action-buttons">
          <button type="button" class="button ${this.activeAction === "restore" ? "primary active-choice" : this.activeAction === "clone" ? "" : "primary"}" data-restore-backup="${esc(rec.id)}" data-restore-intent="restore" aria-pressed="${this.activeAction === "restore"}" ${restoreAllowed && !this.busy ? "" : "disabled"} title="${esc(rec.restoreReason || "")}">복원</button>
          <button type="button" class="button ${this.activeAction === "clone" ? "primary active-choice" : ""}" data-restore-backup="${esc(rec.id)}" data-restore-intent="clone" aria-pressed="${this.activeAction === "clone"}" ${cloneAllowed && !this.busy ? "" : "disabled"} title="${esc(rec.cloneReason || rec.restoreReason || "")}">복제</button>
        </div>
      </div>
    </section>`;
  }

  async selectEvent(record) {
    this.selectedEvent = record;
    const version = ++this.detailGeneration;
    this.renderDay();
    const root = find(".history-detail-root", this.root);
    root.innerHTML = `<div class="history-loading" role="status"><span class="spinner"></span>${this.mode === "design-preview" ? "선택한 예시 변경을 읽습니다…" : "선택한 이전·이후 원본의 완료 표식과 hash를 다시 확인합니다…"}</div>`;
    try {
      const data = await this.detail(record);
      if (version !== this.detailGeneration || this.controller.signal.aborted) return;
      const comparison = data.comparison;
      const detailFlow = comparison.diffs.length ? "changed" : comparison.status === "same" ? "same" : "unknown";
      const provenanceBridge = renderTimepointBridgeHtml({
        leftEyebrow: "이전 백업",
        leftBadgeText: data.beforeRunId ? "기준 스냅샷" : "이전 기록 없음",
        leftBadgeClass: data.beforeRunId ? "verified" : "unverified",
        leftPrimary: data.beforeAt ? `${this.formatDateTime(data.beforeAt)} ${this.tzLabel()}` : "이전 기록 없음",
        leftMeta: `${data.beforeRunId || "—"} · API ${data.beforeApiVersion || "미확인"}`,
        elapsedText: formatElapsedSpan(data.beforeAt, data.afterAt),
        flowState: detailFlow,
        rightEyebrow: "이후 관측",
        rightBadgeText: comparison.diffs.length ? `변경 속성 ${comparison.diffs.length}${comparison.truncated ? "+" : ""}개` : "변화 없음",
        rightBadgeClass: comparison.diffs.length ? "status-warning" : "status-same",
        rightPrimary: data.afterAt ? `${this.formatDateTime(data.afterAt)} ${this.tzLabel()}` : "미확인",
        rightMeta: `${data.afterRunId} · API ${data.afterApiVersion || "미확인"}`,
        ariaLabel: "이전 백업에서 이후 관측으로의 형상 변화 흐름",
      });
      root.innerHTML = `<section class="history-inspector"><div class="history-inspector-heading"><h3>${esc(data.name)} · ${this.onRestore ? "백업 원본 비교" : HISTORY_KINDS[record.kind]}</h3><button class="icon-button" data-history="close-detail" aria-label="날짜 변경 상세 닫기"><svg class="icon" aria-hidden="true"><use href="#i-close"/></svg></button></div><p class="small-text muted">현재값이 아닌 두 백업 원본의 비교입니다. 색상 위험도와 복원 승인을 뜻하지 않습니다.</p><code class="resource-id">${esc(data.resourceId)}</code>${provenanceBridge}
        ${comparison.diffs.length ? renderDiffWorkbenchHtml(comparison.diffs, {
          truncated: comparison.truncated,
          leftTitle: "이전 백업 값",
          rightTitle: "이후 백업 값",
          ariaLabel: "이전 백업과 이후 백업의 변경 속성 비교",
        }) : `<div class="notice">${esc(comparison.reason)}</div>`}
        ${record.observationGap ? '<p class="small-text muted">이전 관측과의 간격이 있습니다. 중간에 변경·원복됐던 횟수나 정확한 변경 시각은 확인하지 못합니다.</p>' : ""}
        ${this.onCurrent ? '<button class="button" data-history="current-resource">백업 현황에서 현재 형상 보기</button>' : ""}</section>`;
    } catch (error) {
      if (version !== this.detailGeneration || this.controller.signal.aborted) return;
      root.innerHTML = `<div class="notice error" role="alert">${esc(errorMessage(error))}</div><button class="button" data-history="retry-detail">선택 원본 다시 확인</button>`;
    }
  }

  syncSelectedMatrixCells(date, index) {
    this.root.querySelectorAll("[data-calendar-index]").forEach((button) => {
      const selected = Boolean(date) && button.dataset.date === date;
      button.classList.toggle("selected", selected);
      button.setAttribute("aria-pressed", String(selected));
      button.tabIndex = Number(button.dataset.calendarIndex) === index ? 0 : -1;
    });
  }

  selectRecord(record) {
    if (!record) return;
    const targetDate = dateKey(record.at, this.timezone);
    const cell = this.cells.find((item) => item.date === targetDate);
    this.selectedDate = targetDate;
    this.selectedRecordId = record.id;
    this.selectedRunId = record.afterRunId;
    this.diffFilter = "all";
    if (cell) {
      this.focusIndex = cell.index;
      this.syncSelectedMatrixCells(targetDate, cell.index);
    }
    const previewCell = this.hoverDate ? this.cells.find((item) => item.date === this.hoverDate) : cell;
    const previewEl = find(".calendar-preview", this.root);
    if (previewEl) previewEl.innerHTML = this.previewHtml(previewCell || cell);
    this.renderDay();
    this.onSelectBackup?.(record);
  }

  selectDate(cell) {
    this.selectedDate = cell.date; this.focusIndex = cell.index; this.selectedEvent = null; this.page = 0;
    this.diffFilter = "all";
    this.detailGeneration++;
    const records = cell.summary?.records || [];
    const defaultRec = records.find((item) => item.restoreAllowed || item.cloneAllowed) || records[0] || null;
    this.selectedRecordId = defaultRec?.id || "";
    this.selectedRunId = defaultRec?.afterRunId || "";
    this.syncSelectedMatrixCells(cell.date, cell.index);
    const previewEl = find(".calendar-preview", this.root);
    if (previewEl) {
      if (this.onRestore) previewEl.innerHTML = this.previewHtml(cell);
      else previewEl.textContent = dayLabel(cell, this.metric);
    }
    find(".history-detail-root", this.root)?.replaceChildren();
    this.renderDay();
    if (this.onRestore) this.onSelectBackup?.(defaultRec);
  }

  click(event) {
    const filterBtn = event.target.closest?.("[data-diff-filter]");
    if (filterBtn?.dataset?.diffFilter) {
      this.diffFilter = filterBtn.dataset.diffFilter;
      this.renderDay();
      find(`[data-diff-filter="${this.diffFilter}"]`, this.root)?.focus?.({ preventScroll: true });
      return;
    }
    const chip = event.target.closest("[data-select-record]");
    if (chip && !chip.disabled && chip.dataset?.selectRecord) {
      const fromBridge = Boolean(chip.closest?.(".timepoint-bridge"));
      const record = this.data?.records.find((item) => item.id === chip.dataset.selectRecord);
      if (record) {
        this.selectRecord(record);
        if (fromBridge) {
          this.root.querySelectorAll?.(".timepoint-bridge [data-select-record]")?.forEach?.((btn) => {
            if (btn.dataset?.selectRecord === record.id) btn.focus?.({ preventScroll: true });
          });
        }
      }
      return;
    }
    const backup = event.target.closest("[data-restore-backup]");
    if (backup && backup.dataset?.restoreBackup) {
      if (!backup.disabled) {
        const record = this.data.records.find((item) => item.id === backup.dataset.restoreBackup);
        const intent = backup.dataset.restoreIntent || "restore";
        const allowed = intent === "clone" ? (record?.cloneAllowed ?? record?.restoreAllowed) : record?.restoreAllowed;
        if (record && allowed) {
          this.setActiveAction(intent);
          this.onRestore(record, intent);
        }
      }
      return;
    }
    const day = event.target.closest("[data-calendar-index]");
    if (day && !day.disabled) { this.selectDate(this.cells[Number(day.dataset.calendarIndex)]); return; }
    const row = event.target.closest("[data-history-event]");
    if (row) { this.selectEvent(this.data.records.find((record) => record.id === row.dataset.historyEvent)); return; }
    const control = event.target.closest("[data-history]");
    if (!control || control.disabled) return;
    const action = control.dataset.history;
    if (action === "reload") this.reload(true);
    if (action === "previous-page" || action === "next-page") { this.page += action === "previous-page" ? -1 : 1; this.renderDay(); }
    if (action === "close-detail") { this.selectedEvent = null; this.detailGeneration++; find(".history-detail-root", this.root).replaceChildren(); this.renderDay(); }
    if (action === "retry-detail") this.selectEvent(this.selectedEvent);
    if (action === "current-resource") this.onCurrent(this.selectedEvent.resourceId);
    if (action === "previous-change" || action === "next-change") {
      const candidates = this.cells.filter((cell) => !cell.future && cell.value > 0
        && (!this.selectedDate || (action === "previous-change" ? cell.date < this.selectedDate : cell.date > this.selectedDate)));
      const target = action === "previous-change" ? candidates.at(-1) : candidates[0];
      if (target) this.selectDate(target);
      else {
        const previewEl = find(".calendar-preview", this.root);
        if (previewEl) {
          const msg = this.onRestore ? "선택한 기간에 더 이상 백업이 있는 날짜가 없습니다." : "선택한 기간에 더 이상 변화가 감지된 날짜가 없습니다.";
          if (this.onRestore) previewEl.innerHTML = `<div class="calendar-preview-row"><span class="calendar-preview-hint">${esc(msg)}</span><span class="calendar-preview-tz">${this.tzLabel()}</span></div>`;
          else previewEl.textContent = msg;
        }
      }
    }
  }

  change(event) {
    const field = event.target.dataset.historyField;
    if (!field) return;
    if (field === "showAll") { this.showAll = event.target.checked; this.page = 0; this.renderDay(); return; }
    if (field === "weeks") this.weeks = Number(event.target.value);
    else if (field === "metric") this.metric = event.target.value;
    else if (field !== "query") this.filters[field] = event.target.value;
    this.page = 0; this.selectedEvent = null; this.detailGeneration++;
    this.render();
    find(`[data-history-field="${field}"]`, this.root)?.focus();
  }

  input(event) {
    if (event.target.dataset.historyField !== "query") return;
    this.filters.query = event.target.value;
    const caret = event.target.selectionStart;
    this.page = 0; this.selectedEvent = null; this.detailGeneration++;
    this.render();
    const field = find("[data-history-field='query']", this.root);
    field.focus(); field.setSelectionRange(caret, caret);
  }

  preview(event) {
    const chip = event.target.closest?.("[data-select-record]");
    if (chip && this.onRestore) {
      const record = this.data?.records.find((item) => item.id === chip.dataset.selectRecord);
      if (record) {
        this.hoverRecordId = record.id;
        const detailEl = find(".calendar-preview .preview-record-detail", this.root);
        if (detailEl) detailEl.textContent = this.previewDetailText(record);
      }
      return;
    }
    const button = event.target.closest?.("[data-calendar-index]");
    if (!button) return;
    const cell = this.cells[Number(button.dataset.calendarIndex)];
    if (!cell) return;
    this.hoverDate = cell.date;
    this.hoverRecordId = "";
    const previewEl = find(".calendar-preview", this.root);
    if (!previewEl) return;
    if (this.onRestore) previewEl.innerHTML = this.previewHtml(cell);
    else previewEl.textContent = dayLabel(cell, this.metric);
  }

  resetPreview(event) {
    if (!event.target.closest?.(".calendar-zone, [data-calendar-index]")) return;
    if (event.relatedTarget?.closest?.(".calendar-zone")) return;
    this.hoverDate = "";
    this.hoverRecordId = "";
    const chosen = this.selectedDate ? this.cells.find((cell) => cell.date === this.selectedDate) : null;
    const previewEl = find(".calendar-preview", this.root);
    if (!previewEl) return;
    if (this.onRestore) previewEl.innerHTML = this.previewHtml(chosen);
    else if (chosen) previewEl.textContent = dayLabel(chosen, this.metric);
  }

  key(event) {
    const button = event.target.closest("[data-calendar-index]");
    if (!button) return;
    const target = navigateCalendar(Number(button.dataset.calendarIndex), event.key, this.columns, event.ctrlKey || event.metaKey);
    if (target === null) return;
    event.preventDefault();
    this.root.querySelectorAll("[data-calendar-index]").forEach((control) => { control.tabIndex = Number(control.dataset.calendarIndex) === target ? 0 : -1; });
    find(`[data-calendar-index="${target}"]`, this.root).focus();
  }
}
