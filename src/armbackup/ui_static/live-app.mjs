import {
  visibleTree, visibleTypeTree, resourceNodes, nestDependents, ancestors, policySelection, policyMatchesScope, togglePolicyScope,
} from "./view-model.mjs";
import {
  createPaneState, buildPaneNodes, rowsInScope, renderTreePane, scopeBarHtml, bindTreePane, mountTreeArea,
} from "./tree-pane.mjs";
import { HistoryPanel } from "./history-panel.mjs";
import { backupCalendarData } from "./backup-calendar.mjs";
import { BundlePanel, portalTargetLinks } from "./bundle-panel.mjs";
import { RecoveryPanel } from "./recovery-panel.mjs";
import { BACKUP_STATUS, backupHealth, recentDaysHtml, recentLegendHtml, recentResourceDays, relativeTime } from "./backup-view.mjs";
import { renderDiffWorkbenchHtml } from "./diff-view.mjs";
import {
  adminHtml, buildRetentionPayload, defaultRetentionFields,
  maintenancePreviewDialogHtml, migrationPreviewDialogHtml,
  purgeReady, retentionDirty, validRetentionForm,
} from "./admin-panel.mjs";
import {
  createProcedureAdminState,
  renderFeedbackDetailDialogHtml,
} from "./procedure-admin.mjs";
import {
  createStorageState, buildStorageIndex, defaultCollapsedDirs, defaultExpandedTableDirs, defaultInitialScope,
  buildStoragePaneNodes, storageTopbarHtml, storageBreadcrumbHtml, storageTableHtml,
  storageShellHtml, storageFooterText, blobDetailDialogHtml, selectStorageDirectory,
  toggleStorageTableDir, focusStorageRow, handleStorageTableKey, formatBytes, exactBytes,
} from "./storage-explorer.mjs";
import { SUPPORTED_RESOURCES, officialPolicyTypes, legacyPolicyTypes, relatedPolicyResources, resourceTypeOptionHtml } from "./support-catalog.mjs";
import { HISTORY_KINDS } from "./change-calendar.mjs";
import { createNotifications } from "./notifications.mjs";
import { analyzeIssue, copyDiagnosticText, renderIssueDialogHtml } from "./issue-diagnostics.mjs";
import { helpTipHtml, initActionTooltips, syncTooltipTarget } from "./action-tooltip.mjs";
import { initSidebarCollapse } from "./sidebar-collapse.mjs";
import {
  backupItems, formatRestoreBackupSummary, formatRestoreTargetSummary,
  restoreBackupStepHtml, restoreItem, restorePickerMetaHtml,
  restoreTargetStepHtml, restoreUpcomingStepsHtml, scrollRestoreSectionIntoView,
} from "./restore-target.mjs";
import { openPolicyScopePicker, openResourcePicker, pickerTriggerHtml } from "./resource-picker.mjs";
import {
  LiveClient, ConsoleError, rowsFor, initialRun, restoreAvailability, immediateBackupAvailability,
  currentOnly, readableJob, jobFailureError,
  stateContentChanged, snapshotHealth,
} from "./live-client.mjs";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
const icon = (name) => `<svg class="icon" aria-hidden="true"><use href="#i-${name}"/></svg>`;
const indent = (depth) => depth ? `<span class="scope-indent" aria-hidden="true">${"<span></span>".repeat(depth)}</span>` : "";
const clone = (value) => structuredClone(value);
const notifier = createNotifications(document);
const errors = notifier;
let currentIssueCopyText = "";
notifier.setDetailHandler((item) => showNotificationDetail(item));
notifier.watch($("#main"));
const api = new LiveClient();
const narrowScreen = window.matchMedia("(max-width: 59.375em)");
initSidebarCollapse();
initActionTooltips(document);
const pages = { settings: "백업 대상", status: "백업 현황", restore: "복원·복제", logs: "로그", storage: "저장소", admin: "관리" };
const kinds = { manual: "수동 백업", safety: "복원 전 안전 백업", scheduled: "일일 백업", bundle: "개별·묶음 백업" };
const DECISIONS = { pending: "처리 방법 미정", continue: "이어서 진행 선택", undo: "되돌리기 선택", keep: "그대로 두기 선택" };
const JOB_STATES = { Queued: "대기", Running: "진행 중", Succeeded: "완료", Failed: "실패" };
let state;
let session;
let dialogTrigger = null;
let historyPanel = null;
let historyCache = null;
let historyPreferences = null;
let bundlePanel = null;
let bundlePreferences = null;
let recentHistoryPromise = null;
let viewNeedsRender = false;
let viewError = null;
let unmountTreeArea = null;
let activeJobTrackerId = "";
const ACTIVE_JOB_STORAGE_KEY = "armbackup.activeJobId";
function readTrackedJobId() {
  try { return window.sessionStorage?.getItem(ACTIVE_JOB_STORAGE_KEY) || ""; } catch { return ""; }
}
function writeTrackedJobId(id) {
  try {
    if (id) window.sessionStorage?.setItem(ACTIVE_JOB_STORAGE_KEY, id);
    else window.sessionStorage?.removeItem(ACTIVE_JOB_STORAGE_KEY);
  } catch { /* sessionStorage unavailable */ }
}
const ui = {
  runId: "", selected: null, focus: null, expanded: new Set(), tree: [], page: "status", pane: createPaneState(),
  filters: { query: "", status: "all", backupStatus: "all", type: "", customer: "", priority: true },
  recentHistoryError: "", recentRecords: [], recentGeneration: 0,
  grouping: "hierarchy", typeGroupsInitialized: false,
  loading: false, viewRefreshing: false, busy: false, stale: false, job: null, policy: null,
  scopesInitialized: false,
  restore: null, restoreTarget: "", restoreQuery: "", restoreStepOverrides: {}, logs: null, logFilters: { days: 7, level: "", search: "" },
  logTab: "analytics", timezone: "Asia/Seoul",
  admin: {
    data: null, loading: false, loadedAt: 0, error: "",
    form: { time: "02:00", enabled: true, confirmGroup: "", confirmPhrase: "" },
    procedures: createProcedureAdminState(),
  },
  storage: createStorageState(),
  activePane() { return this.page === "storage" ? this.storage.pane : this.pane; },
};
// Options of the last stopped restore or clone, so that its plan can be made again in this browser.
let replanInputs = null;
const recovery = new RecoveryPanel({
  api,
  start: (plan, link) => startBackgroundOperation("bundle-restore", {
    planId: plan.id, approvalSha256: plan.approvalSha256, confirmGroup: plan.confirmation,
  }, { mode: plan.mode, recovery: link }),
  replan: (record) => replanStopped(record),
  canReplan: (record) => record.mode !== "clone" || replanInputs?.jobId === record.jobId,
  replanning: (record) => Boolean(ui.restore?.bundle) && bundlePreferences?.failureContext?.failedJobId === record.jobId,
  closeReplan: () => closeRestorePlan(),
  onKept: () => toast("현재 상태를 그대로 두고 작업을 닫았습니다."),
  onDetail: (record) => showStoppedDetail(record).catch(showError),
  onLogs: (result) => openLogs(result?.ticket || ""),
  onError: (error) => showError(error),
  busy: () => ui.busy,
  tenantId: () => state?.workspace?.tenantId || "",
  time: (value) => date(value, true),
});
const failure = (error) => error instanceof Error ? error.message : "알 수 없는 오류입니다. 작업 성공을 가정하지 않습니다.";
const LOADING_HTML = '<div class="initial-loading"><span class="spinner" aria-hidden="true"></span></div>';
const UI_DATE_FORMATTERS = new Map();
const MINI_CALENDAR_INDEX = new WeakMap();

function date(value, short = false) {
  if (!value) return "미확인";
  let fmt = UI_DATE_FORMATTERS.get(ui.timezone);
  if (!fmt) {
    fmt = new Intl.DateTimeFormat("en-CA", {
      timeZone: ui.timezone, year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
    });
    UI_DATE_FORMATTERS.set(ui.timezone, fmt);
  }
  let year = "", month = "", day = "", hour = "", minute = "", second = "";
  for (const part of fmt.formatToParts(new Date(value))) {
    if (part.type === "year") year = part.value;
    else if (part.type === "month") month = part.value;
    else if (part.type === "day") day = part.value;
    else if (part.type === "hour") hour = part.value;
    else if (part.type === "minute") minute = part.value;
    else if (part.type === "second") second = part.value;
  }
  return `${short ? "" : `${year}.`}${month}.${day} ${hour}:${minute}:${second}`;
}
const timezone = () => ui.timezone === "UTC" ? "UTC" : "KST";
const archiveLabel = () => state?.workspace.archiveLabel || session?.workspace.archiveLabel || "서버 백업 저장소";
function resourceSymbol(resource) {
  const icons = { "microsoft.network/applicationgateways": "gateway", "microsoft.network/loadbalancers": "balance",
    "microsoft.network/publicipaddresses": "globe" };
  const name = icons[resource.type] || (resource.type.includes("security") || resource.type.includes("firewall") ? "shield" : resource.type.startsWith("microsoft.cdn/") ? "globe" : "network");
  return `<span class="resource-symbol ${name === "shield" ? "security" : "network"}">${icon(name)}</span>`;
}
function button(action, label, name = "", primary = false, disabled = false) {
  return `<button class="button ${primary ? "primary" : ""}" data-action="${action}" ${disabled ? "disabled" : ""}>${name ? icon(name) : ""}${label}</button>`;
}
function heading(title, actions = "") {
  return `<section class="page-heading"><h1>${title}</h1>${actions ? `<div class="heading-actions">${actions}</div>` : ""}</section>`;
}
function restoreHeading() {
  return '<h1 class="sr-only">복원·복제</h1>';
}
function toast(message, level = "success", details = null) {
  notifier.notify({ level, message, details });
}
function showError(error, options = {}) {
  if (error !== viewError) viewError = null;
  const failedJob = error?.details?.job;
  const authorization = error instanceof ConsoleError && [401, 403].includes(error.status);
  const loginHref = error instanceof ConsoleError && error.loginUrl
    ? error.loginUrl
    : location.hostname.endsWith(".azurewebsites.net") ? "/.auth/login/aad?post_login_redirect_uri=%2F" : "";
  const nextSteps = authorization
    ? [...(loginHref ? [{ label: "다시 로그인", href: loginHref }] : []),
    { label: "페이지 새로고침", run: () => location.reload() }]
    : [
      ...(failedJob?.recoveryPending ? [{ label: "처리 방법 선택", run: openRecovery }] : []),
      { label: "상태 다시 확인", run: () => (session ? refresh() : bootstrap()).catch(showError) },
    ];
  const baseDetails = error?.details && typeof error.details === "object"
    ? error.details
    : {
      kind: error instanceof ConsoleError ? "console-error" : "client-error",
      httpStatus: error instanceof ConsoleError ? error.status : 0,
      errorCode: error instanceof Error ? error.name : "Error",
    };
  const useJobKey = Boolean(failedJob?.id && ui.job?.id === failedJob.id);
  errors.show(failure(error), nextSteps, {
    ...options,
    ...(useJobKey ? { key: "job" } : {}),
    details: {
      ...baseDetails,
      workspace: baseDetails.workspace || state?.workspace || session?.workspace || null,
      timezone: ui.timezone,
    },
  });
}
function showNotificationDetail(item) {
  const report = analyzeIssue({
    ...item,
    workspace: item.details?.workspace || state?.workspace || session?.workspace || null,
    timezone: ui.timezone,
  });
  currentIssueCopyText = report.copyText;
  const preferredTrigger = item.trigger instanceof HTMLElement ? item.trigger
    : (document.activeElement instanceof HTMLElement ? document.activeElement : null);
  const modal = $("#app-dialog");
  if (modal.open) modal.close();
  dialogTrigger = preferredTrigger;
  const shortcut = report.quickAction?.hash && location.hash !== report.quickAction.hash
    ? `<a class="button" href="${esc(report.quickAction.hash)}">${esc(report.quickAction.label)}</a>`
    : "";
  dialog(
    report.dialogTitle,
    renderIssueDialogHtml(report, { esc, icon }),
    `<button type="button" class="button" data-action="copy-issue-detail">${icon("logs")}진단 정보 복사</button>${shortcut}<button type="button" class="button primary" data-action="close-dialog">확인</button>`,
  );
  if (modal.dataset) modal.dataset.modalKind = "issue-detail";
  $("#dialog-actions [data-action='close-dialog']")?.focus({ preventScroll: true });
}
function dialog(title, body, actions = '<button class="button primary" data-action="close-dialog">확인</button>') {
  ui.recentGeneration++;
  if (!$("#app-dialog").open && !dialogTrigger) {
    dialogTrigger = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  }
  if ($("#app-dialog").dataset) delete $("#app-dialog").dataset.modalKind;
  $("#sidebar").classList.remove("mobile-open");
  syncNavigation();
  $("#dialog-title").textContent = title;
  $("#dialog-body").innerHTML = body;
  $("#dialog-actions").innerHTML = actions;
  if (!$("#app-dialog").open) $("#app-dialog").showModal();
}
function showScopeGuide() {
  const workspace = session.workspace;
  const storage = workspace.archiveMode === "local"
    ? "명시적 로컬 디스크 검증 모드 · Blob 접속 검증이 아닙니다."
    : "Azure Blob · 완료 표식·SHA 검증";
  dialog("범위 및 화면 안내",
    `<p>테스트 범위: <strong>${esc(workspace.inventoryScope === "subscription" ? workspace.subscriptionName : workspace.resourceGroup)}</strong>${workspace.inventoryScope === "subscription" ? " 구독 전체 RG. 별도 LAB 표식은 필요하지 않습니다." : ""}</p>
    <dl class="summary-list"><dt>조회·백업</dt><dd>${esc(workspace.readScope || workspace.scope)}</dd><dt>복원·복제</dt><dd>${workspace.restoreEnabled ? esc(workspace.restoreScope || workspace.scope) : "비활성"}</dd><dt>저장 원천</dt><dd>${esc(storage)}</dd><dt>복구 제외</dt><dd>업무 데이터 · 인증서 · 권한 · 공유·주소 대상</dd></dl>
    <p>검토된 형상만 복구합니다. 실패는 자동 롤백이 아니며, 다른 실행자·Portal의 동시 변경은 별도 통제가 필요합니다.</p>
    <p><strong>백업 현황 표 보는 법</strong></p>
    <ul class="guide-list"><li>행 음영: 머리글과 계층 제목 행은 상위 계층일수록 진하게 표시하고 일반 리소스 행은 흰색 · 백업 상태(실패/없음/24시간 이상 미백업, 안전 백업 제외)는 백업 형상 열에 표시</li><li>변경 달력: 왼쪽 과거 → 오른쪽 오늘 (10일)</li>${state?.historyLimited ? `<li>최근 30개 백업만 읽음 · 전체 ${state.totalRuns}개</li>` : ""}</ul>
    ${recentLegendHtml(esc)}`);
}
function showCurrentOnly() {
  dialog("선택한 기준 백업에 없는 현재 자원", `<p>백업 이후 생성인지 수집 범위 차이인지는 별도로 확인해야 합니다. 자동 삭제하지 않습니다.</p>${currentOnly(state, ui.runId).map((resource) => `<p><strong>${esc(resource.name)}</strong><br>${esc(resource.typeLabel)}<code class="resource-id">${esc(resource.id)}</code></p>`).join("")}`);
}
function closeDialog() {
  $("#app-dialog").close();
}
function syncNavigation() {
  if (!narrowScreen.matches) $("#sidebar").classList.remove("mobile-open");
  const open = narrowScreen.matches && $("#sidebar").classList.contains("mobile-open");
  $("#sidebar").inert = narrowScreen.matches && !open;
  $("#menu-toggle").setAttribute("aria-expanded", open);
  $("#menu-toggle").setAttribute("aria-label", open ? "메뉴 닫기" : "메뉴 열기");
}
function empty(title, message, action = "", name = "info") {
  return `<div class="empty-state">${icon(name)}<strong>${title}</strong>${message}${action ? `<p>${action}</p>` : ""}</div>`;
}
function selectionRows() {
  const rank = { failed: 0, never: 1, overdue: 2, unknown: 3, healthy: 4, excluded: 5 };
  const statusFilter = ui.filters.backupStatus;
  const matched = [];
  for (const row of rowsFor(state, ui.runId, { ...ui.filters, priority: false })) {
    const health = backupHealth(state, row.resource.id);
    if (statusFilter === "all" || (statusFilter === "problem" ? health.red : health.status === statusFilter)) {
      matched.push({ row, rank: rank[health.status] });
    }
  }
  matched.sort((a, b) => a.rank - b.rank || a.row.resource.name.localeCompare(b.row.resource.name));
  return matched.map((entry) => entry.row);
}
function selectedRow() { return rowsFor(state, ui.runId).find((row) => row.resource.id === ui.selected); }
function selectedRun() { return ui.runId === "latest" ? state.latestView : state.runs.find((run) => run.id === ui.runId); }

function render() {
  if (!state) return;
  viewNeedsRender = false;
  unmountTreeArea?.();
  unmountTreeArea = null;
  if (historyPanel) { historyPreferences = historyPanel.snapshot(); historyPanel.destroy(); historyPanel = null; }
  if (bundlePanel) { bundlePreferences = bundlePanel.snapshot(); bundlePanel.destroy(); bundlePanel = null; }
  const hash = location.hash.slice(1);
  if (hash === "history") {
    ui.restore = null;
    window.history.replaceState(null, "", "#restore");
  }
  ui.page = hash === "history" ? "restore" : Object.hasOwn(pages, hash) ? hash : "status";
  document.title = `${pages[ui.page]} · armbackup LIVE`;
  $("#breadcrumb-current").textContent = pages[ui.page];
  document.body.classList.toggle("fit-page", ui.page === "status");
  $("#topbar-slot").replaceChildren();
  $$(".navigation a").forEach((link) => {
    const active = link.dataset.page === ui.page;
    link.classList.toggle("active", active);
    if (active) link.setAttribute("aria-current", "page"); else link.removeAttribute("aria-current");
    if (link.dataset.page === "logs") link.querySelector("span").textContent = pages.logs;
  });
  $("#nav-count").innerHTML = `<span class="sr-only">변경 리소스 </span>${rowsFor(state, ui.runId, { status: "changed" }).length}<span class="sr-only">개</span>`;
  const main = $("#main");
  main.innerHTML = '<div id="page-content"></div>';
  renderOperation();
  ({ status: renderStatus, settings: renderSettings, restore: renderRestore, logs: renderLogs, storage: renderStorage, admin: renderAdmin })[ui.page]();
  syncViewStatus();
}

function syncViewStatus() {
  const badge = $(".environment-pill");
  const scheduled = (state?.workspace || session?.workspace)?.collectionMode === "scheduled-collector";
  const health = scheduled && state ? snapshotHealth(state) : null;
  if (health) ui.stale = health.stale || viewError !== null;
  const status = viewNeedsRender ? "새 데이터" : ui.stale ? "저장본" : "";
  const staleSuffix = health?.stale ? (state.collection?.status === "Failed" ? " · 실패" : " · 지연") : "";
  badge.textContent = scheduled && !state ? "미수집" : scheduled
    ? `${relativeTime(state.startedAt || state.observedAt)} 수집${staleSuffix}`
    : status ? `LIVE · ${status}` : "LIVE";
  badge.classList?.toggle("stale", Boolean(ui.stale));
  badge.title = state
    ? `${date(state.observedAt)} ${timezone()} 관측${ui.viewRefreshing ? " · 백그라운드 갱신 중" : ""}${viewNeedsRender ? " · 편집/상세 종료 후 화면 반영" : ""}${ui.stale ? " · 최신 ARM 상태 미확인 · 쓰기 잠금" : ""}`
    : "검증된 저장본을 읽고 있습니다.";
  if (health?.message) {
    notifier.notify({
      key: "collection",
      level: health.stale ? "warning" : "info",
      message: health.message,
      dedupe: true,
      details: health.stale ? {
        kind: "collection",
        collection: state.collection || null,
        diagnostics: state.collection?.diagnostics || null,
        observedAt: state.observedAt,
        startedAt: state.startedAt,
        workspace: state.workspace || null,
      } : null,
    });
  } else notifier.dismiss("collection");
  $$("[data-action='save-policy'], [data-action='save-backup'], [data-action='backup-now']").forEach((control) => {
    const policy = control.dataset.action === "backup-now" ? state?.policy : ui.policy;
    control.disabled = ui.busy || ui.stale || !!policy && legacyPolicyTypes(policy.types).length > 0;
  });
  $$("[data-action='refresh']").forEach((control) => { control.disabled = ui.busy || ui.loading || ui.viewRefreshing; });
  const restore = $("[data-action='start-restore']");
  const backupBtn = $("[data-action='backup-selected']");
  if ((restore || backupBtn) && state) {
    const row = selectedRow();
    const availability = row ? restoreAvailability(state, row) : { allowed: false, cloneAllowed: false };
    const canStart = Boolean(availability.allowed || availability.cloneAllowed) && !ui.busy;
    const backupAvail = typeof immediateBackupAvailability === "function"
      ? immediateBackupAvailability(state, row, { busy: ui.busy, stale: ui.stale })
      : { allowed: Boolean(row && row.observation?.status === "present" && !ui.busy && !ui.stale), reason: !row ? "즉시 백업할 항목을 먼저 선택해 주세요." : "" };
    const hintText = !row ? ""
      : ui.busy ? "진행 중인 작업이 끝난 뒤 즉시 백업 또는 복원·복제를 시작할 수 있습니다."
        : row.snapshot?.viewOnly && backupAvail.allowed ? "보관된 검증 백업이 없습니다. ‘선택 리소스 백업’으로 지금 백업할 수 있습니다."
          : !availability.allowed && availability.cloneAllowed ? `${availability.reason} 복원·복제 화면에서 백업 확인 및 복제를 진행할 수 있습니다.`
            : ui.stale && availability.allowed ? "최신 ARM 상태 확인 전입니다. 복원·복제 화면에서 최신 상태를 재확인한 뒤 적용합니다."
              : availability.reason;
    if (backupBtn) {
      backupBtn.disabled = false;
      if (backupAvail.allowed) {
        backupBtn.removeAttribute?.("aria-disabled");
        delete backupBtn.ariaDisabled;
      } else {
        backupBtn.setAttribute?.("aria-disabled", "true");
        backupBtn.ariaDisabled = "true";
      }
      if (backupAvail.reason) {
        backupBtn.setAttribute?.("data-tooltip", backupAvail.reason);
        if (backupBtn.dataset) backupBtn.dataset.tooltip = backupAvail.reason;
      } else {
        backupBtn.removeAttribute?.("data-tooltip");
        if (backupBtn.dataset) delete backupBtn.dataset.tooltip;
      }
      if (backupBtn.removeAttribute) backupBtn.removeAttribute("title");
      else backupBtn.title = "";
      if (typeof syncTooltipTarget === "function") syncTooltipTarget(backupBtn);
    }
    if (restore) {
      restore.disabled = false;
      const restoreReason = !row ? "복원할 백업 항목을 먼저 선택해 주세요."
        : ui.busy ? "진행 중인 작업이 끝난 뒤 복원·복제를 시작할 수 있습니다."
          : !availability.allowed && availability.cloneAllowed ? `${availability.reason} 복원·복제 화면에서 백업 확인 및 복제를 진행할 수 있습니다.`
            : ui.stale && availability.allowed ? "최신 ARM 상태 확인 전입니다. 복원·복제 화면에서 최신 상태를 재확인한 뒤 적용합니다."
              : availability.reason;
      const tooltipText = !canStart ? restoreReason
        : (!availability.allowed || ui.stale) ? restoreReason : "";
      if (canStart) {
        restore.removeAttribute?.("aria-disabled");
        delete restore.ariaDisabled;
      } else {
        restore.setAttribute?.("aria-disabled", "true");
        restore.ariaDisabled = "true";
      }
      if (tooltipText) {
        restore.setAttribute?.("data-tooltip", tooltipText);
        if (restore.dataset) restore.dataset.tooltip = tooltipText;
      } else {
        restore.removeAttribute?.("data-tooltip");
        if (restore.dataset) delete restore.dataset.tooltip;
      }
      if (restore.removeAttribute) restore.removeAttribute("title");
      else restore.title = "";
      if (typeof syncTooltipTarget === "function") syncTooltipTarget(restore);
    }
    const hintEl = $("#selection-hint");
    if (hintEl) hintEl.innerHTML = row ? `<strong>${esc(row.resource.name)}</strong> 선택 · ${esc(hintText)}` : "리소스를 선택해 즉시 백업하거나 복원·복제를 시작하세요.";
  }
  if (ui.restore) updateRestoreGate();
  if (bundlePanel && state) {
    bundlePanel.state = state;
    bundlePanel.updateGates();
  }
}

function renderRefreshedView() {
  const active = document.activeElement;
  const id = active?.id;
  const treeNode = active?.dataset.node;
  const scroll = $$("main .table-scroll, main .scope-choices").map((element, index) => ({
    index,
    id: element.id, scope: element.classList.contains("scope-choices"),
    top: element.scrollTop, left: element.scrollLeft,
  }));
  const top = window.scrollY;
  render();
  const containers = $$("main .table-scroll, main .scope-choices");
  for (const position of scroll) {
    const element = position.id ? document.getElementById(position.id) : position.scope ? $(".scope-choices") : containers[position.index];
    if (element) { element.scrollTop = position.top; element.scrollLeft = position.left; }
  }
  const focus = id ? document.getElementById(id) : treeNode ? $$("[data-node]").find((element) => element.dataset.node === treeNode) : null;
  focus?.focus({ preventScroll: true });
  window.scrollTo({ top, behavior: "instant" });
}

function flushRefreshedView() {
  if (!viewNeedsRender || ui.busy || ui.loading || $("#app-dialog").open
      || document.activeElement?.closest("input, textarea, select")) return;
  renderRefreshedView();
}
function restoreTargetPanel() {
  const step1Open = Boolean(ui.restoreStepOverrides?.[1]);
  return restoreTargetStepHtml(state, ui.restoreTarget, {
    expanded: step1Open, esc, icon, relativeTime, symbol: resourceSymbol, busy: ui.busy,
  });
}
function renderBundleWorkbench(intent = ui.restore?.intent || "restore") {
  const slot = $("#restore-plan-section");
  if (!slot) return;
  if (bundlePanel) { bundlePreferences = bundlePanel.snapshot(); bundlePanel.destroy(); bundlePanel = null; }
  const currentBundleJob = !ui.job?.recovery && ["Queued", "Running"].includes(ui.job?.status)
    && (ui.job?.action === "bundle-restore" || (ui.job?.action === "bundle-backup" && ui.job?.origin !== "status"))
    ? ui.job
    : null;
  bundlePanel = new BundlePanel(slot, {
    api, state, model: bundlePreferences, timezone: ui.timezone, embedded: true, intent,
    activeJob: currentBundleJob,
    startBackground: (actionName, payload, meta = {}) => {
      const stopped = bundlePanel.model.failureContext?.failedJobId;
      if (actionName !== "bundle-restore" || !recovery.pending.some((record) => record.jobId === stopped)) {
        return startBackgroundOperation(actionName, payload, meta);
      }
      replanInputs = { jobId: stopped, model: bundlePanel.model };
      return startBackgroundOperation(actionName, payload, { ...meta, recovery: { choice: "continue", jobId: stopped } });
    },
    dialogElement: $("#app-dialog"), openDialog: dialog, closeDialog,
    notify: (notice) => notifier.notify(notice),
    writeLocked: () => Boolean(ui.stale),
    run: async (actionName, payload) => {
      if (ui.busy || ui.stale) throw new ConsoleError("상태를 다시 조회하고 진행 중인 작업이 끝난 뒤 실행하세요.");
      ui.busy = true;
      try {
        const job = await api.operation(actionName, payload, (progress) => { ui.job = progress; renderOperation(); });
        ui.job = job;
        return job;
      } finally { ui.busy = false; }
    },
    refresh: async () => { historyCache = null; await refresh("latest"); },
    onLogs: (search) => openLogs(search),
  });
  bundlePreferences = bundlePanel.model;
}
function openLogs(search) {
  ui.logFilters.search = search;
  ui.logTab = "analytics";
  location.hash = "logs";
  loadLogs().catch(showError);
}
function openRecovery() {
  if (location.hash === "#restore") { recovery.focus(); return; }
  window.addEventListener("hashchange", () => recovery.focus(), { once: true });
  location.hash = "restore";
}
function announceRecoveries() {
  if (!recovery.pending.length || ui.page === "restore") { notifier.dismiss("recovery"); return; }
  notifier.notify({
    key: "recovery", level: "warning", dedupe: true, details: false,
    message: `중간에 멈춘 복원·복제 작업 ${recovery.pending.length}건의 처리 방법을 정하지 않았습니다.`,
    actions: [{ label: "처리 방법 선택", run: openRecovery }],
  });
}
async function settleRecovery(job) {
  await recovery.finish(job);
  if (ui.page === "restore") recovery.focus(); else announceRecoveries();
}
async function showStoppedDetail(record) {
  const job = await api.job(record.jobId);
  showNotificationDetail({ level: "error", message: jobFailureError(job).message, at: record.stoppedAt,
    details: { kind: "job-failed", job, diagnostics: job.diagnostics || null } });
}
// Continue a stopped job with a changed plan. Restore plans need only the backup and the resources;
// clone options exist only in the browser that made them.
function replanStopped(record) {
  const inputs = replanInputs?.jobId === record.jobId ? replanInputs.model : {
    runId: record.sourceRunId, selected: record.rootResourceIds, primaryResourceIds: record.rootResourceIds, mode: record.mode,
  };
  bundlePreferences = {
    ...inputs, plan: null, result: null, error: "", busy: false, failedExecution: null,
    failureContext: { failedJobId: record.jobId, errorCode: record.failure?.errorCode || "", errorMessage: record.failure?.errorMessage || "" },
  };
  ui.restoreTarget = record.rootResourceIds[0] || ui.restoreTarget;
  ui.restoreStepOverrides = {};
  ui.restore = { bundle: true, intent: record.mode === "clone" ? "clone" : "restore", runId: record.sourceRunId };
  renderRestore();
  scrollRestoreSectionIntoView("#restore-plan-section");
}

function notifyBundleJobCompleted(job) {
  const result = job?.result;
  if (!result) return;
  if (job.action === "bundle-backup") {
    const failedCount = Number(result.failedCount || 0);
    const fromStatus = job.origin === "status";
    const rootId = result.bundle?.rootResourceIds?.[0] || job.backupResourceIds?.[0] || "";
    const rootName = job.targetResourceName
      || state?.resources?.find((item) => item.id.toLowerCase() === rootId.toLowerCase())?.name
      || rootId.split("/").at(-1)
      || "선택 리소스";
    const totalCaptured = Number(result.capturedCount || 0);
    const companionCount = Math.max(0, totalCaptured - 1);
    const statusSuccessMsg = companionCount > 0
      ? `${rootName} 외 ${companionCount}개 포함·연관 형상을 ${archiveLabel()}에 즉시 백업했습니다 · ${result.runId}`
      : `${rootName} 형상을 ${archiveLabel()}에 즉시 백업했습니다 · ${result.runId}`;
    notifier.notify({
      key: "bundle-done",
      level: failedCount > 0 ? "warning" : "success",
      message: failedCount > 0
        ? `${fromStatus ? `${rootName} 즉시 백업` : "묶음 백업"} 부분 완료 (${totalCaptured}개 보관 · ${failedCount}개 제외) · ${result.runId}`
        : (fromStatus ? statusSuccessMsg : `묶음 백업 완료 (${totalCaptured}개 리소스) · ${result.runId}`),
      details: failedCount > 0 ? {
        kind: "backup-partial",
        job,
        capturedCount: totalCaptured,
        failedCount,
        captureFailures: result.captureFailures || [],
        workspace: state?.workspace || null,
      } : null,
    });
    return;
  }
  if (job.recovery?.choice === "undo") {
    const left = result.recovery?.created?.length || 0;
    notifier.notify({
      key: "bundle-done", level: "success",
      message: `되돌리기를 마치고 작업 전 설정과 같은지 확인했습니다.${left ? ` 새로 만든 리소스 ${left}개는 남아 있습니다.` : ""}`,
      actions: ui.page !== "restore" ? [{ label: "복원·복제 결과 보기", run: () => { location.hash = "restore"; } }] : [],
    });
    return;
  }
  const isClone = (result.mode || job.operationMode) === "clone";
  const portalPrimary = portalTargetLinks(result, result?.tenantId || state?.workspace?.tenantId || "")[0] || null;
  const notifyActions = [
    ...(ui.page !== "restore" ? [{ label: "복원·복제 결과 보기", run: () => { location.hash = "restore"; } }] : []),
    ...(portalPrimary ? [{ label: `Azure 포털에서 열기 · ${portalPrimary.name}`, href: portalPrimary.url, external: true }] : []),
  ];
  const portalTodos = Array.isArray(result.portalTodos) ? result.portalTodos : [];
  const skipped = Array.isArray(result.omittedOrKept) ? result.omittedOrKept : [];
  if (portalTodos.length || skipped.length) {
    const sampleLines = portalTodos.length
      ? portalTodos.slice(0, 3).map((todo) => `• [포털 설정] ${todo.resource} · ${todo.title}`)
      : skipped.slice(0, 3).map((item) => `• ${item.resource} · ${item.path}`);
    const headline = portalTodos.length
      ? `${isClone ? "복제" : "복원"} 완료 · 포털 직접 설정 항목 ${portalTodos.length}건을 확인하세요.`
      : (isClone
          ? `복제 완료 · 자동 보정 또는 제외 항목 ${skipped.length}건이 함께 반영되었습니다.`
          : `가능한 설정 복원 완료 · 복원 불가/불변 속성 ${skipped.length}건은 제외 또는 현재 값으로 유지했습니다.`);
    notifier.notify({
      key: "bundle-partial-done",
      level: portalTodos.length ? "info" : "warning",
      message: `${headline}\n${sampleLines.join("\n")}`,
      actions: notifyActions,
      details: {
        kind: "bundle-partial",
        portalTodos,
        omittedOrKept: skipped,
        job,
        workspace: state?.workspace || null,
      },
    });
  } else {
    const targetLabel = portalPrimary?.name || "선택 리소스";
    notifier.notify({
      key: "bundle-done",
      level: "success",
      message: isClone
        ? `${targetLabel} 백그라운드 복제를 완료하고 사후 형상 일치를 확인했습니다.`
        : `${targetLabel} 백그라운드 복원을 완료하고 안전 백업·사후 형상 일치를 확인했습니다.`,
      actions: notifyActions,
    });
  }
}

function applyBundleJobOutcomeToState(job) {
  if (job.action === "bundle-backup" && job.origin === "status") return;
  if (job.recovery || job.recoveryPending) {
    if (!job.recovery) {
      const model = bundlePanel?.model || bundlePreferences;
      replanInputs = model?.selected?.length ? { jobId: job.id, model } : null;
      closeRestorePlan();
    } else if (job.recoveryPending && replanInputs?.jobId === job.recovery.jobId) {
      replanInputs.jobId = job.id;
    }
    settleRecovery(job).catch(showError);
    return;
  }
  const intent = job.operationMode === "clone" || job.result?.mode === "clone" ? "clone" : "restore";
  const primaryId = job.result?.primaryResourceIds?.[0] || job.plannedResources?.[0] || ui.restoreTarget || "";
  if (primaryId && !ui.restoreTarget) ui.restoreTarget = primaryId;
  bundlePreferences = {
    ...(bundlePreferences || {}),
    runId: job.action === "bundle-backup" && job.result?.runId ? job.result.runId : (job.sourceRunId || bundlePreferences?.runId || "current"),
    selected: bundlePreferences?.selected?.length ? bundlePreferences.selected : (job.plannedResources || []),
    mode: intent === "clone" ? "clone" : (bundlePreferences?.mode && bundlePreferences.mode !== "clone" ? bundlePreferences.mode : "update"),
    plan: null,
    approved: false,
    busy: false,
    result: job.status === "Succeeded" ? job.result : null,
    error: job.status === "Failed" ? `${job.error || "작업 실패"}${job.safetyRunId ? ` · 안전 백업 ${job.safetyRunId}` : ""}` : "",
  };
  if (!ui.restore && ["bundle-restore", "bundle-backup"].includes(job.action)) {
    ui.restore = { bundle: true, intent, runId: bundlePreferences.runId };
  }
  if (bundlePanel) {
    bundlePanel.setJobOutcome(job);
  } else if (ui.page === "restore" && state) {
    renderRestore();
  }
}

async function startBackgroundOperation(actionName, payload, meta = {}) {
  // A recovery plan was checked against live Azure just now, so an old screen snapshot does not block it.
  if (ui.busy || (ui.stale && !meta.recovery)) throw new ConsoleError("상태를 다시 조회하고 진행 중인 작업이 끝난 뒤 실행하세요.");
  const submitted = await api.submitOperation(actionName, payload);
  const enriched = {
    ...submitted,
    ...(meta.mode ? { operationMode: meta.mode } : {}),
    ...(meta.origin ? { origin: meta.origin } : {}),
    ...(meta.targetName ? { targetResourceName: meta.targetName } : {}),
    ...(meta.recovery ? { recovery: meta.recovery } : {}),
  };
  if (meta.recovery) closeRestorePlan();
  ui.job = enriched;
  ui.busy = true;
  writeTrackedJobId(enriched.id);
  renderOperation();
  syncViewStatus();
  trackBackgroundJob(enriched);
  return enriched;
}

function trackBackgroundJob(initialJob) {
  if (!initialJob?.id || activeJobTrackerId === initialJob.id) return;
  const trackedId = initialJob.id;
  activeJobTrackerId = trackedId;
  ui.job = initialJob;
  ui.busy = true;
  writeTrackedJobId(trackedId);
  renderOperation();
  syncViewStatus();
  const showProgress = (job) => {
    if (initialJob.recovery) recovery.setJob(job);
    else { bundlePanel?.setActiveJob(job); recovery.sync(); }
  };
  showProgress(initialJob);

  (async () => {
    const limit = initialJob.action === "bundle-restore" ? 3600 : 1200;
    for (let attempt = 0; attempt < limit; attempt++) {
      await new Promise((resolve) => setTimeout(resolve, 1200));
      if (activeJobTrackerId !== trackedId) return;
      let current;
      try {
        current = await api.job(trackedId);
      } catch {
        continue;
      }
      if (activeJobTrackerId !== trackedId) return;
      // The server adds the link to the stopped job when its worker starts.
      if (initialJob.recovery) current = { recovery: initialJob.recovery, ...current };
      ui.job = current;
      if (["Queued", "Running"].includes(current.status)) {
        renderOperation();
        showProgress(current);
        continue;
      }
      activeJobTrackerId = "";
      writeTrackedJobId("");
      ui.busy = false;
      if (ui.storage) ui.storage.loadedAt = 0;
      historyCache = null;
      renderOperation();
      syncViewStatus();
      recovery.sync();
      if (["bundle-restore", "bundle-backup"].includes(current.action)) {
        applyBundleJobOutcomeToState(current);
        if (current.status === "Succeeded") notifyBundleJobCompleted(current);
        else if (current.status === "Failed") showError(jobFailureError(current));
      } else if (current.status === "Succeeded") {
        if (current.action === "backup" && current.result?.failedCount > 0) {
          toast(
            `${current.savePolicy ? "대상을 저장하고 " : ""}${current.result.capturedCount}개 형상을 백업했습니다 · ${current.result.failedCount}개 항목은 오류로 제외되었습니다.`,
            "warning",
            {
              kind: "backup-partial",
              job: current,
              capturedCount: current.result.capturedCount,
              failedCount: current.result.failedCount,
              captureFailures: current.result.captureFailures || [],
              workspace: state?.workspace || null,
            },
          );
        } else {
          toast(`${readableJob({ ...current, phase: "complete" })}`);
        }
      } else if (current.status === "Failed") {
        showError(jobFailureError(current));
      }
      refresh("latest", true, true, true).catch((err) => showError(err, { background: true }));
      return;
    }
    activeJobTrackerId = "";
    ui.busy = false;
    syncViewStatus();
    recovery.sync();
    showError(new ConsoleError(`작업 ${trackedId}의 상태 확인 대기가 길어졌습니다. 서버 백그라운드에서는 계속 진행 중일 수 있으니 로그·작업 기록을 확인해 주세요.`));
  })();
}

async function resumeServerJobs() {
  recovery.load().then(announceRecoveries);
  let activeOp = state?.activeOperations?.[0] || null;
  let recentOps = [];
  if (typeof api.jobs === "function") {
    try {
      const summary = await api.jobs();
      if (!activeOp && Array.isArray(summary.activeOperations) && summary.activeOperations.length) {
        activeOp = summary.activeOperations[0];
      }
      if (Array.isArray(summary.recentOperations)) recentOps = summary.recentOperations;
    } catch { /* ignore optional jobs summary error */ }
  }
  const savedId = readTrackedJobId();
  if (activeOp) {
    if (!activeOp.recovery && (activeOp.action === "bundle-restore" || (activeOp.action === "bundle-backup" && activeOp.origin !== "status")) && !ui.restore) {
      const intent = activeOp.operationMode === "clone" ? "clone" : "restore";
      const targetRes = activeOp.plannedResources?.[0] || "";
      if (targetRes && !ui.restoreTarget) ui.restoreTarget = targetRes;
      bundlePreferences = {
        ...(bundlePreferences || {}),
        runId: activeOp.sourceRunId || "current",
        selected: activeOp.plannedResources || [],
        mode: intent === "clone" ? "clone" : "update",
      };
      ui.restore = { bundle: true, intent, runId: activeOp.sourceRunId || "current" };
      if (ui.page === "restore" && state) renderRestore();
    }
    trackBackgroundJob(activeOp);
    return;
  }
  if (savedId) {
    writeTrackedJobId("");
    let completed = recentOps.find((op) => op.id === savedId) || null;
    if (!completed && typeof api.job === "function") {
      try { completed = await api.job(savedId); } catch { completed = null; }
    }
    if (completed && !["Queued", "Running"].includes(completed.status)) {
      ui.job = completed;
      if (["bundle-restore", "bundle-backup"].includes(completed.action)) {
        applyBundleJobOutcomeToState(completed);
        if (completed.status === "Succeeded") notifyBundleJobCompleted(completed);
        else if (completed.status === "Failed") renderOperation();
      }
    }
  }
}
function openRestoreResourcePicker() {
  openResourcePicker({
    dialogElement: $("#app-dialog"),
    openDialog: dialog,
    closeDialog,
    state,
    items: backupItems(state),
    selectedId: ui.restoreTarget,
    title: "복원·복제 대상 리소스 선택",
    emptyMessage: "검증된 백업이 있는 리소스가 없습니다. 백업 현황에서 백업을 먼저 실행하세요.",
    renderMeta: (entry) => restorePickerMetaHtml(state, entry, { esc, relativeTime }),
    returnFocusSelector: '[data-action="open-resource-picker"]',
    helpers: { esc, icon, symbol: resourceSymbol },
    onSelect: (chosenId) => {
      browseBackups(chosenId, "", "", { scrollToStep: 2 });
    },
  });
}
function closeRestorePlan() {
  if (bundlePanel) { bundlePanel.destroy(); bundlePanel = null; }
  ui.restore = null;
  if (ui.restoreStepOverrides) delete ui.restoreStepOverrides[2];
  historyPanel?.setActiveAction("");
  const slot = $("#restore-plan-section");
  if (slot) slot.innerHTML = restoreUpcomingStepsHtml(Boolean(ui.restoreTarget), { esc, icon });
  syncLiveRestoreSteps();
}
function selectRestoreAction(record, intent = "restore") {
  const row = rowsFor(state, record.afterRunId).find((item) => item.resource.id.toLowerCase() === record.resourceId.toLowerCase());
  const availability = restoreAvailability(state, row);
  const canProceed = intent === "clone" ? (availability.cloneAllowed ?? availability.allowed) : availability.allowed;
  if (!canProceed) throw new ConsoleError((intent === "clone" && availability.cloneReason) || availability.reason);
  const defaultRestoreMode = row.observation?.status === "missing" ? "create" : "update";
  const mode = intent === "clone" ? "clone" : defaultRestoreMode;
  ui.restoreTarget = row.resource.id;
  ui.restore = { bundle: true, intent, runId: record.afterRunId, resourceId: row.resource.id };
  ui.restoreStepOverrides = {};
  historyPanel?.setActiveAction(intent);
  syncLiveRestoreSteps();
  if (bundlePanel && $("#restore-plan-section")?.contains(bundlePanel.root)) {
    if (bundlePanel.model?.stepOverrides) delete bundlePanel.model.stepOverrides;
    bundlePanel.setPlanContext({ runId: record.afterRunId, resourceIds: [row.resource.id], intent, defaultRestoreMode }).catch(showError);
  } else {
    bundlePreferences = {
      runId: record.afterRunId,
      primaryResourceIds: [row.resource.id],
      selected: [row.resource.id],
      includeRelated: intent === "clone",
      excludedRelated: [],
      mode,
      plan: null,
      approved: false,
      confirmGroup: "",
      result: null,
      error: "",
    };
    renderBundleWorkbench(intent);
  }
  recovery.clearResult();
  scrollRestoreSectionIntoView("#restore-step-3, #restore-plan-section");
}
function openBundle(row, sourceRunId = row?.snapshot.sourceRunId || ui.runId, intent = "restore") {
  bundlePreferences = { runId: row ? sourceRunId : "current",
    primaryResourceIds: row ? [row.resource.id] : [],
    selected: row ? [row.resource.id] : [], includeRelated: intent === "clone",
    mode: intent === "clone" ? "clone" : (row?.observation?.status === "missing" ? "create" : "update") };
  if (row) ui.restoreTarget = row.resource.id;
  if (ui.restoreStepOverrides) ui.restoreStepOverrides = {};
  ui.restore = { bundle: true, intent, runId: row ? sourceRunId : "current" };
  if (location.hash === "#restore") render(); else location.hash = "restore";
}
function isLiveStepOpen(stepNum) {
  const chosen = Boolean(restoreItem(state, ui.restoreTarget));
  if (stepNum === 1) return !chosen ? true : Boolean(ui.restoreStepOverrides?.[1]);
  if (!chosen) return false;
  if (ui.restoreStepOverrides && Object.hasOwn(ui.restoreStepOverrides, 2)) {
    return Boolean(ui.restoreStepOverrides[2]);
  }
  return !ui.restore?.bundle;
}
function syncLiveRestoreSteps() {
  if (!state) return;
  const step1El = $("#restore-step-1");
  if (step1El) {
    const info1 = formatRestoreTargetSummary(state, ui.restoreTarget, { esc });
    const open1 = isLiveStepOpen(1);
    step1El.dataset.stepState = info1.completed ? "completed" : "active";
    step1El.classList.toggle("is-completed", info1.completed);
    step1El.classList.toggle("is-active", !info1.completed);
    step1El.classList.toggle("is-open", open1);
    step1El.classList.toggle("is-collapsed", !open1);
    const btn1 = step1El.querySelector("[data-restore-step-toggle='1']");
    if (btn1) {
      btn1.disabled = !info1.completed;
      btn1.setAttribute("aria-expanded", String(open1));
    }
    const num1 = step1El.querySelector(".restore-step-num");
    if (num1) num1.innerHTML = info1.completed && !open1 ? icon("check") : "01";
    const sum1 = $("#restore-step-summary-1");
    if (sum1) { sum1.innerHTML = info1.summaryHtml; sum1.setAttribute("title", info1.summaryText); }
    const badge1 = step1El.querySelector(".restore-step-meta .side-badge");
    if (badge1) { badge1.className = `side-badge ${info1.badgeClass}`; badge1.textContent = info1.badgeText; }
    let actions1 = step1El.querySelector(".restore-step-actions");
    if (info1.completed && !open1) {
      if (!actions1) {
        actions1 = document.createElement("div");
        actions1.className = "restore-step-actions";
        const chev = step1El.querySelector(".restore-step-chevron");
        if (chev) chev.before(actions1);
        else step1El.querySelector(".restore-step-meta")?.append(actions1);
      }
      actions1.innerHTML = `<button class="button small" type="button" data-action="open-resource-picker" ${ui.busy ? "disabled" : ""}>대상 변경</button>`;
    } else if (actions1) {
      actions1.remove();
    }
    const body1 = $("#restore-step-body-1");
    if (body1) body1.hidden = !open1;
  }
  const step2El = $("#restore-step-2");
  if (step2El) {
    const info2 = formatRestoreBackupSummary(state, ui.restoreTarget, ui.restore?.bundle ? ui.restore : null, { esc, timezone: ui.timezone });
    const open2 = isLiveStepOpen(2);
    step2El.dataset.stepState = info2.state;
    step2El.classList.remove("is-completed", "is-active", "is-upcoming");
    step2El.classList.add(`is-${info2.state}`);
    step2El.classList.toggle("is-open", open2);
    step2El.classList.toggle("is-collapsed", !open2);
    const btn2 = step2El.querySelector("[data-restore-step-toggle='2']");
    if (btn2) {
      btn2.disabled = info2.state === "upcoming";
      btn2.setAttribute("aria-expanded", String(open2));
    }
    const num2 = step2El.querySelector(".restore-step-num");
    if (num2) num2.innerHTML = info2.completed && !open2 ? icon("check") : "02";
    const sum2 = $("#restore-step-summary-2");
    if (sum2) { sum2.innerHTML = info2.summaryHtml; sum2.setAttribute("title", info2.summaryText); }
    const badge2 = step2El.querySelector(".restore-step-meta .side-badge");
    if (badge2) { badge2.className = `side-badge ${info2.badgeClass}`; badge2.textContent = info2.badgeText; }
    const body2 = $("#restore-step-body-2");
    if (body2) body2.hidden = !open2;
    if (open2 && typeof requestAnimationFrame === "function") {
      requestAnimationFrame(() => {
        const scroller = $("#restore-calendar .calendar-scroll");
        if (scroller) scroller.scrollLeft = scroller.scrollWidth;
      });
    }
  }
}
function toggleLiveRestoreStep(stepNum) {
  if (stepNum !== 1 && stepNum !== 2) return;
  ui.restoreStepOverrides ||= {};
  const nextOpen = !isLiveStepOpen(stepNum);
  ui.restoreStepOverrides[stepNum] = nextOpen;
  syncLiveRestoreSteps();
  $(`[data-restore-step-toggle="${stepNum}"]`)?.focus({ preventScroll: true });
  if (nextOpen) scrollRestoreSectionIntoView(`#restore-step-${stepNum}`);
}
function renderRestoreCalendar(resourceId = "") {
  if (historyPanel) { historyPreferences = historyPanel.snapshot(); historyPanel.destroy(); }
  const stepper = $("#restore-stepper") || $("#page-content");
  const step2Open = isLiveStepOpen(2);
  stepper.insertAdjacentHTML(
    "beforeend",
    `${restoreBackupStepHtml(state, resourceId, ui.restore?.bundle ? ui.restore : null, { expanded: step2Open, esc, icon, timezone: ui.timezone })}<div id="restore-plan-section" class="restore-plan-steps">${ui.restore?.bundle ? "" : restoreUpcomingStepsHtml(true, { esc, icon })}</div>`,
  );
  const initial = {
    ...(historyPreferences || { weeks: 53, metric: "backups", showAll: true }),
    filters: { customer: "", type: "", query: "" },
    ...(ui.restore?.runId && ui.restore.runId !== "current" ? { selectedRunId: ui.restore.runId } : {}),
    activeAction: ui.restore?.intent || historyPreferences?.activeAction || "",
  };
  historyPanel = new HistoryPanel($("#restore-calendar"), {
    timezone: ui.timezone, fixedItem: true, busy: ui.busy,
    load: async (force) => {
      if (force) await refresh();
      const data = backupCalendarData(
        state,
        (row) => restoreAvailability(state, row),
        new Date().toISOString(),
        null,
        historyCache || state.changeHistory || null,
      );
      return {
        ...data,
        targetResourceId: resourceId,
        records: data.records.filter((record) => record.resourceId.toLowerCase() === resourceId.toLowerCase()),
      };
    },
    initial,
    detail: (record) => api.historyDetail(record),
    onSelectBackup: (record) => {
      if (!ui.restore) return;
      const allowed = ui.restore.intent === "clone" ? (record?.cloneAllowed ?? record?.restoreAllowed) : record?.restoreAllowed;
      if (!record || !allowed) {
        closeRestorePlan();
        return;
      }
      ui.restore.runId = record.afterRunId;
      syncLiveRestoreSteps();
      const defaultRestoreMode = state.current?.[record.resourceId.toLowerCase()]?.status === "missing" ? "create" : "update";
      bundlePanel?.setPlanContext({
        runId: record.afterRunId,
        resourceIds: [record.resourceId],
        intent: ui.restore.intent || "restore",
        defaultRestoreMode,
      }).catch(showError);
      recovery.sync();
    },
    onRestore: (record, intent = "restore") => {
      try { startRestore(record.resourceId, record.afterRunId, true, intent); }
      catch (error) { showError(error); }
    },
  });
}
function browseBackups(resourceId = "", selectedDate = "", selectedRunId = "", options = {}) {
  ui.restore = null;
  ui.restoreStepOverrides = {};
  bundlePreferences = null;
  if (resourceId) ui.restoreTarget = resourceId;
  historyPreferences = { weeks: 53, metric: "backups", showAll: true, selectedDate, selectedRunId,
    activeAction: "", filters: { customer: "", type: "", query: "" } };
  if (historyPanel) { historyPanel.destroy(); historyPanel = null; }
  if (bundlePanel) { bundlePanel.destroy(); bundlePanel = null; }
  if (location.hash === "#restore") {
    render();
    if (options.scrollToStep) scrollRestoreSectionIntoView(`#restore-step-${options.scrollToStep}`);
  } else {
    location.hash = "restore";
  }
}
function renderOperation() {
  const running = ["Queued", "Running"].includes(ui.job?.status);
  const failed = ui.job?.status === "Failed";
  if (!ui.job || !(running || failed)) { notifier.dismiss("job"); return; }
  const safetyHint = running ? " · 서버 백그라운드 수행 중 (메뉴 이동·브라우저 종료 안전)" : "";
  const errorHint = failed && ui.job.error ? ` · ${ui.job.error}` : "";
  const detail = `작업 ${ui.job.id}${ui.job.safetyRunId ? ` · 안전 백업 ${ui.job.safetyRunId}` : ""}${ui.job.appliedResources ? ` · 적용 ${ui.job.appliedResources.length}/${ui.job.totalCount || ui.job.plannedResources?.length || ui.job.appliedResources.length}개${failed ? " · 전체 검증 미완료 · 롤백 아님" : ""}` : ""}${safetyHint}${errorHint}`;
  const isRestoreJob = ["bundle-restore", "restore"].includes(ui.job.action)
    || (ui.job.action === "bundle-backup" && ui.job.origin !== "status");
  const actions = running && isRestoreJob && ui.page !== "restore"
    ? [{ label: "복원·복제 진행 보기", run: () => { location.hash = "restore"; } }]
    : (failed && ui.job.recoveryPending ? [{ label: "처리 방법 선택", run: openRecovery }] : []);
  notifier.notify({
    key: "job", level: running ? "progress" : "error", dedupe: true,
    message: `${readableJob(ui.job)}\n${JOB_STATES[ui.job.status] || ui.job.status} · ${detail}`,
    actions,
    details: failed ? { kind: "job-failed", job: ui.job, diagnostics: ui.job.diagnostics || null } : null,
  });
}
async function refresh(preferred = ui.runId, fresh = true, force = fresh, background = false) {
  if (ui.viewRefreshing || ui.busy || ui.loading) throw new ConsoleError("진행 중인 조회나 작업이 끝난 뒤 다시 갱신하세요.");
  const initial = !state, originalRunId = ui.runId;
  ui.viewRefreshing = true;
  ui.recentHistoryError = "";
  if (initial) ui.loading = true;
  const scheduled = (state?.workspace || session?.workspace)?.collectionMode === "scheduled-collector";
  const useLiveRefresh = fresh && (!scheduled || force);
  if (state && useLiveRefresh && !background) ui.stale = true;
  syncViewStatus();
  if (!background) notifier.notify({ key: "read", level: "progress", message: useLiveRefresh ? "현재 Azure 및 백업 목록을 새로고침하고 있습니다…" : "저장된 수집 결과를 확인하고 있습니다…" });
  $$("[data-action='refresh']").forEach((control) => { control.disabled = true; });
  if (!state) $("#main").innerHTML = LOADING_HTML;
  const oldPolicy = state?.policy;
  try {
    let next = useLiveRefresh ? await api.refreshState(force) : await api.state();
    if (next.statePending === true) {
      if (scheduled || next.workspace?.collectionMode === "scheduled-collector") {
        const detail = next.cacheRecovery ? `저장본 무결성 오류: ${next.cacheRecovery.reason}`
          : next.collection?.status === "Failed" ? `최근 수집 실패: ${next.collection.error}`
            : next.collection?.status === "Running" ? "백그라운드 수집기가 최초 데이터를 수집하고 있습니다."
              : "아직 수집된 데이터가 없습니다. 백그라운드 수집기가 곧 시작합니다. 계속되면 App Service 로그의 snapshot_ 이벤트를 확인해 주세요.";
        if (state) throw new ConsoleError(detail);
        notifier.dismiss("read");
        const pendingFailed = Boolean(next.collection?.status === "Failed" || next.cacheRecovery);
        notifier.notify({
          key: "collection",
          level: pendingFailed ? "error" : "info",
          message: detail,
          dedupe: true,
          details: pendingFailed ? {
            kind: "collection",
            collection: next.collection || null,
            diagnostics: next.collection?.diagnostics || null,
            cacheRecovery: next.cacheRecovery || null,
            workspace: next.workspace || null,
          } : null,
        });
        $("#main").innerHTML = `<section class="panel"><div class="panel-body">${button("refresh", "새로고침", "refresh")}</div></section>`;
        return;
      }
      notifier.notify({ key: "read", level: "progress", message: next.cacheRecovery ? "불완전한 중간 캐시를 정리하고 다시 수집하고 있습니다…" : "저장된 화면이 없어 최초 수집 중입니다. 이 작업은 다른 접속자와 공유합니다…" });
      $("#main").innerHTML = LOADING_HTML;
      next = await api.refreshState(false);
    }
    if (next.mode !== "live-lab" || !Array.isArray(next.runs) || !Array.isArray(next.resources)) throw new ConsoleError("실환경 상태 형식이 올바르지 않습니다.");
    const changed = stateContentChanged(state, next);
    state = next;
    ui.runId = initialRun(state, preferred === originalRunId ? ui.runId : preferred);
    if (!ui.policy || JSON.stringify(ui.policy) === JSON.stringify(oldPolicy)) ui.policy = clone(state.policy);
    if (!ui.scopesInitialized) {
      ui.expanded = new Set(state.scopes.map((scope) => scope.id));
      ui.scopesInitialized = true;
    }
    ui.stale = next.materializedView?.requiresLiveRefresh === true;
    if (initial) ui.loading = false;
    ui.viewRefreshing = false;
    const explicitReload = !background && force;
    if (initial || changed || explicitReload || viewNeedsRender) {
      if (changed || explicitReload) historyCache = null;
      if (background && ($("#app-dialog").open || document.activeElement?.closest("input, textarea, select"))) {
        viewNeedsRender = true;
        syncViewStatus();
      } else renderRefreshedView();
    } else syncViewStatus();
    notifier.dismiss("read");
    if (!background || viewError) errors.clear();
    viewError = null;
    syncViewStatus();
  } catch (error) {
    viewError = error;
    ui.stale = true;
    notifier.dismiss("read");
    if (initial) ui.loading = false;
    ui.viewRefreshing = false;
    showError(error, { background });
    if (state) syncViewStatus();
    else $("#main").innerHTML = `<section class="panel">${empty("실환경을 조회하지 못했습니다", "권한·연결·범위를 확인해 주세요. 예시 데이터로 대체하지 않았습니다.", button("refresh", "연결 다시 확인", "refresh", true), "alert")}</section>`;
    throw error;
  } finally { if (initial) ui.loading = false; ui.viewRefreshing = false; }
}
async function operation(action, payload) {
  if (ui.busy || ui.stale) throw new ConsoleError("현재 작업이 끝나고 상태를 다시 확인한 뒤 실행해 주세요.");
  ui.busy = true;
  render();
  const submittedPolicy = JSON.stringify(payload.policy);
  try {
    const job = await api.operation(action, payload, (progress) => {
      ui.job = progress;
      if (progress.policySaved && progress.savedPolicy) {
        state.policy = clone(progress.savedPolicy);
        if (JSON.stringify(ui.policy) === submittedPolicy) ui.policy = clone(progress.savedPolicy);
      }
      renderOperation();
      if (ui.page === "restore" && ui.restore) renderRestore();
    });
    ui.job = job;
    return job;
  } finally { if (ui.storage) ui.storage.loadedAt = 0; ui.busy = false; render(); }
}

async function loadAdminProcedures(preferredSlug = "") {
  const proc = ui.admin.procedures;
  if (proc.loading) return;
  proc.loading = true;
  try {
    const overview = await api.proceduresOverview();
    proc.overview = overview;
    const list = Array.isArray(overview.procedures) ? overview.procedures : [];
    const targetSlug = preferredSlug
      || (list.some((p) => p.slug === proc.selectedSlug) ? proc.selectedSlug : "")
      || (list.find((p) => p.slug !== "_defaults")?.slug || list[0]?.slug || "");
    if (targetSlug) {
      const detail = await api.procedureDetail(targetSlug);
      proc.selectedSlug = detail.slug;
      proc.detail = detail;
      proc.draftMarkdown = detail.markdown || "";
      proc.summary = "";
      proc.dirty = false;
      const nonCurrent = (detail.history || []).filter((h) => !h.isCurrent);
      proc.selectedHistoryBlob = nonCurrent[0]?.blobName || "";
    }
  } catch (error) {
    showError(error);
  } finally {
    proc.loading = false;
    if (ui.page === "admin") renderAdmin();
  }
}

async function loadAdmin() {
  const admin = ui.admin;
  if (admin.loading) return;
  const first = !admin.data;
  admin.loading = true; admin.error = "";
  try {
    admin.data = await api.admin();
    admin.loadedAt = Date.now();
    const saved = admin.data.schedule.schedule;
    if (first || !admin.retentionInitialized) {
      admin.form = {
        ...defaultRetentionFields(admin.data),
        ...admin.form,
        ...(first ? { time: saved.time, enabled: saved.enabled } : {}),
        ...(!admin.retentionInitialized ? defaultRetentionFields(admin.data) : {}),
      };
      admin.retentionInitialized = true;
    }
    if (!admin.procedures.overview && !admin.procedures.loading) {
      loadAdminProcedures();
    }
  } catch (error) {
    admin.error = failure(error);
  } finally {
    admin.loading = false;
    if (ui.page === "admin") renderAdmin();
  }
}
function renderAdmin() {
  const admin = ui.admin;
  const enrichedData = admin.data ? { ...admin.data, proceduresState: admin.procedures } : null;
  $("#page-content").innerHTML = adminHtml(enrichedData, admin.form, {
    esc, icon, date, timezone: timezone(), busy: ui.busy, loading: admin.loading, error: admin.error,
  });
  if (!admin.loading && !admin.error && (!admin.data || Date.now() - admin.loadedAt > 30_000)) loadAdmin();
}
function updateAdminGate() {
  const { form, data } = ui.admin;
  if (!data) return;
  const purge = $('[data-action="admin-purge"]');
  if (purge) purge.disabled = !purgeReady(data, form) || ui.busy;
  const save = $('[data-action="admin-save-schedule"]');
  if (save) {
    const saved = data.schedule.schedule;
    save.disabled = ui.busy || !/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(form.time)
      || (saved.time === form.time && saved.enabled === form.enabled);
  }
  const saveRetention = $('[data-action="admin-save-retention"]');
  if (saveRetention) {
    const merged = { ...defaultRetentionFields(data), ...form };
    saveRetention.disabled = ui.busy || !validRetentionForm(merged) || !retentionDirty(data, merged);
  }
}
async function loadStorage(prefix = ui.storage.requestPrefix, manual = false) {
  const st = ui.storage;
  if (st.loading) return;
  const previousPrefix = st.index?.prefix ?? null;
  st.loading = true;
  st.error = "";
  st.requestPrefix = prefix;
  if (st.data && manual) notifier.notify({ key: "storage-load", level: "progress", message: "저장소 디렉터리·Blob 크기를 다시 집계하고 있습니다…" });
  else if (ui.page === "storage") renderStorage();
  try {
    const data = await api.storage(prefix);
    const index = buildStorageIndex(data);
    st.data = data;
    st.index = index;
    st.loadedAt = Date.now();
    if (!st.initialized || previousPrefix !== index.prefix) {
      const wasInitialized = st.initialized;
      st.pane.collapsed = defaultCollapsedDirs(index);
      st.expandedDirs = defaultExpandedTableDirs(index);
      if (!wasInitialized && st.pane.scope === null) {
        st.pane.scope = defaultInitialScope(index);
        st.pane.focusKey = st.pane.scope ?? "";
      }
      st.initialized = true;
    }
    if (st.pane.scope && !index.dirs.has(st.pane.scope)) st.pane.scope = null;
    if (data.truncated) {
      notifier.notify({
        key: "storage-truncated", level: "warning", dedupe: true,
        message: `컨테이너의 Blob이 많아 처음 ${data.scanLimit.toLocaleString("en-US")}개까지만 집계했습니다(최소 ${formatBytes(data.totalBytes)}). 하위 디렉터리를 선택해 정밀 조회할 수 있습니다.`,
        details: {
          kind: "storage-truncated",
          scanLimit: data.scanLimit,
          totalBytes: data.totalBytes,
          prefix: data.prefix,
          workspace: state?.workspace || null,
        },
      });
    } else {
      notifier.dismiss("storage-truncated");
    }
  } catch (error) {
    st.error = failure(error);
    showError(error);
  } finally {
    notifier.dismiss("storage-load");
    st.loading = false;
    if (ui.page === "storage") renderStorage();
  }
}
function updateStorageView() {
  const index = ui.storage.index;
  if (!index || !$("#storage-tree-pane")) return;
  const paneNodes = buildStoragePaneNodes(index);
  ui.storage.pane.nodes = paneNodes;
  if (ui.storage.pane.scope !== null && !index.dirs.has(ui.storage.pane.scope)) ui.storage.pane.scope = null;
  renderTreePane($("#storage-tree-pane"), {
    nodes: paneNodes, pane: ui.storage.pane, rootCount: index.blobCount,
    rootLabel: index.root.name, rootIcon: "storage",
    rootKind: `${index.root.roleLabel} · ${index.blobCount.toLocaleString("en-US")}개`,
    rootMetaText: formatBytes(index.totalBytes),
    rootMetaLabel: `점유 크기 ${formatBytes(index.totalBytes)} (${exactBytes(index.totalBytes)})`,
    label: "디렉터리 계층",
  }, { esc, icon });
  $("#storage-scope").innerHTML = ui.storage.pane.open ? storageBreadcrumbHtml(index, ui.storage, { esc, icon }) : "";
  $("#storage-table-container").innerHTML = storageTableHtml(index, ui.storage, { esc, icon, date, timezone: timezone() });
  $("#storage-footer-hint").textContent = storageFooterText(index, ui.storage, { date, timezone: timezone() });
  $("#topbar-slot").innerHTML = storageTopbarHtml(ui.storage, { esc, icon, busy: ui.busy });
}
function renderStorage() {
  unmountTreeArea?.();
  unmountTreeArea = null;
  document.body.classList.add("fit-page");
  $("#topbar-slot").innerHTML = storageTopbarHtml(ui.storage, { esc, icon, busy: ui.busy });
  $("#page-content").innerHTML = storageShellHtml(ui.storage, { esc, icon });
  if (ui.storage.index && $("#storage-tree-area")) {
    unmountTreeArea = mountTreeArea($("#storage-tree-area"), $("#storage-table-container"), ui, () => updateStorageView());
    updateStorageView();
  }
  if (!ui.storage.loading && !ui.storage.error && (!ui.storage.data || Date.now() - ui.storage.loadedAt > 60_000)) {
    loadStorage();
  }
}
function statusHeadingHtml() {
  return button("refresh", "새로고침", "refresh", false, ui.busy || ui.loading || ui.viewRefreshing);
}
function summaryCardsHtml() {
  const all = rowsFor(state, ui.runId);
  const counts = {};
  for (const row of all) {
    const s = backupHealth(state, row.resource.id).status;
    counts[s] = (counts[s] || 0) + 1;
  }
  return `<section class="summary-cards" aria-label="리소스별 최근 일반 백업 상태">${Object.entries(BACKUP_STATUS).map(([status, info]) => `<button class="summary-card backup-${status}" data-action="backup-filter" data-id="${status}" title="백업 현황에서 이 상태의 리소스만 보기" aria-pressed="${ui.filters.backupStatus === status}"><span class="summary-top"><span class="summary-icon">${icon(info.icon)}</span>${info.label}</span><span class="summary-value">${counts[status] || 0}<small>개</small></span></button>`).join("")}</section>`;
}
function renderStatus() {
  unmountTreeArea?.();
  unmountTreeArea = null;
  const target = $("#page-content");
  const all = rowsFor(state, ui.runId);
  $("#topbar-slot").innerHTML = statusHeadingHtml();
  ui.shownHealth = healthSignature();
  if (state.warnings.length) {
    notifier.notify({
      key: "state-warnings",
      level: "warning",
      message: state.warnings.join("\n"),
      dedupe: true,
      details: { kind: "state-warnings", warnings: state.warnings, workspace: state.workspace },
    });
  }
  target.innerHTML = `
    <h1 class="sr-only">백업 현황</h1>
    ${!state.runs.length && !all.length ? `<section class="panel">${empty("아직 보관한 백업이 없습니다", "백업 대상 설정의 종류·범위에 해당하는 리소스가 없거나 아직 백업하지 않았습니다.", button("backup-now", "첫 백업 만들기", "plus", true, ui.busy))}</section>` : `
    <section class="panel status-panel" aria-label="보호 자원 · 형상 비교">
      <div class="toolbar"><label class="search-field">${icon("search")}<input type="search" id="resource-search" aria-label="리소스 검색" value="${esc(ui.filters.query)}" placeholder="리소스 이름, ID, 고객·담당 태그 검색"></label>
      <select id="customer-filter" class="filter-select" aria-label="고객 필터"><option value="">모든 고객 태그</option>${[...new Set(all.map((row) => row.resource.tags?.customer).filter(Boolean))].sort().map((customer) => `<option ${ui.filters.customer === customer ? "selected" : ""}>${esc(customer)}</option>`).join("")}</select>
      <select id="backup-status-filter" class="filter-select" aria-label="최근 백업 상태 필터"><option value="all">모든 백업 상태</option><option value="problem">실패·미백업</option>${Object.entries(BACKUP_STATUS).map(([status, info]) => `<option value="${status}">${info.label}</option>`).join("")}</select>
      <select id="group-view" class="filter-select" aria-label="리소스 그룹 보기"><option value="hierarchy" ${ui.grouping === "hierarchy" ? "selected" : ""}>리소스 체계별</option><option value="type" ${ui.grouping === "type" ? "selected" : ""}>리소스 종류별</option></select>
      <select id="type-filter" class="filter-select" aria-label="리소스 종류 필터"><option value="">모든 종류</option>${[...new Map(all.map((row) => [row.resource.type, row.resource.typeLabel])).entries()].map(([type, label]) => `<option value="${type}" ${ui.filters.type === type ? "selected" : ""}>${label}</option>`).join("")}</select>
      <span class="run-meta">${icon("clock")}<label class="run-label" for="baseline-run">비교 기준</label><select id="baseline-run" class="run-select" aria-label="비교 기준 백업" ${!state.latestView?.snapshots.length && !state.runs.length ? 'disabled title="첫 백업을 실행하면 비교 기준 백업을 선택할 수 있습니다."' : ui.runId === "latest" ? 'title="삭제되거나 다음 백업에서 제외된 자원도 마지막 검증된 일반 백업을 유지합니다. 행마다 수집 시각이 다를 수 있습니다."' : ""}>${!state.latestView?.snapshots.length && !state.runs.length ? '<option value="latest" selected>보관된 백업 없음 · 현재 자원 표시</option>' : `${state.latestView?.snapshots.length ? `<option value="latest" ${ui.runId === "latest" ? "selected" : ""}>리소스별 최신 검증된 일반 백업 · 행별 시각</option>` : ""}${state.runs.map((run) => `<option value="${run.id}" ${run.id === ui.runId ? "selected" : ""}>${date(run.capturedAt)} · ${esc(run.label || kinds[run.kind] || "백업")} · ${run.status}</option>`).join("")}`}</select></span>
      </div>
      <div class="tree-area" id="tree-area"><aside class="tree-pane" id="tree-pane" aria-label="리소스 계층"></aside>
        <div class="tree-area-main"><div id="tree-scope"></div><div class="table-scroll tree-grid-scroll" id="tree-container"></div></div></div>
      <div class="selection-toolbar"><span id="selection-hint">리소스를 선택해 즉시 백업하거나 복원·복제를 시작하세요.</span><div class="selection-toolbar-actions"><button class="button" type="button" data-action="backup-selected" aria-disabled="true" data-tooltip="즉시 백업할 항목을 먼저 선택해 주세요.">${icon("plus")}선택 리소스 백업</button><button class="button primary" type="button" data-action="start-restore" aria-disabled="true" data-tooltip="복원할 백업 항목을 먼저 선택해 주세요.">${icon("restore")}선택 리소스 복원</button></div></div>
    </section>`}`;
  if (ui.runId) {
    $("#backup-status-filter").value = ui.filters.backupStatus;
    if ($("#tree-area")) unmountTreeArea = mountTreeArea($("#tree-area"), $("#tree-container"), ui, () => updateTree());
    updateTree();
    loadRecentHistory();
  }
}
function loadRecentHistory() {
  if (historyCache || recentHistoryPromise || ui.recentHistoryError) return;
  if (state.workspace.collectionMode === "scheduled-collector" && Array.isArray(state.changeHistory?.records)) {
    historyCache = state.changeHistory;
    return;
  }
  const observed = state.materializedView?.contentSha256 || state.observedAt;
  const history = state.workspace.collectionMode === "scheduled-collector"
    ? Promise.resolve(state.changeHistory) : api.history();
  recentHistoryPromise = history.then((data) => {
    if (!data) throw new ConsoleError("저장본에 변경 이력이 없습니다. 다음 백그라운드 수집 결과를 기다려 주세요.");
    if (!Array.isArray(data.records)) throw new ConsoleError("변경 이력 데이터가 불완전합니다.");
    if ((state.materializedView?.contentSha256 || state.observedAt) === observed) historyCache = data;
  }).catch((error) => {
    ui.recentHistoryError = failure(error);
  }).finally(() => {
    recentHistoryPromise = null;
    if (ui.page === "status" && $("#tree-container")) {
      if (ui.recentHistoryError) {
        notifier.notify({
          key: "recent-history",
          level: "error",
          message: `변경 이력 조회 실패 · ${ui.recentHistoryError}`,
          details: { kind: "recent-history", serverError: ui.recentHistoryError, workspace: state?.workspace || null },
        });
      }
      updateTree();
      if (!historyCache && !ui.recentHistoryError) loadRecentHistory();
    }
  });
}
function miniCalendar(resourceId) {
  const lower = resourceId.toLowerCase();
  const observed = state?.current[lower];
  let calIndex = state ? MINI_CALENDAR_INDEX.get(state) : null;
  if (
    state && (
      !calIndex
      || calIndex.resRef !== state.resources || calIndex.resLen !== (state.resources?.length ?? 0)
      || calIndex.runsRef !== state.runs || calIndex.runsLen !== (state.runs?.length ?? 0)
    )
  ) {
    const resourceById = new Map();
    for (const item of state.resources || []) resourceById.set(item.id.toLowerCase(), item);
    const absencesById = new Map();
    for (const run of state.runs || []) {
      for (const entry of run.absences || []) {
        if (entry.status !== "ConfirmedAbsent" || !entry.resourceId) continue;
        const key = entry.resourceId.toLowerCase();
        let list = absencesById.get(key);
        if (!list) {
          list = [];
          absencesById.set(key, list);
        }
        list.push(entry.observedAt);
      }
    }
    calIndex = {
      resRef: state.resources, resLen: state.resources?.length ?? 0,
      runsRef: state.runs, runsLen: state.runs?.length ?? 0,
      resourceById, absencesById,
    };
    MINI_CALENDAR_INDEX.set(state, calIndex);
  }
  const resource = calIndex ? calIndex.resourceById.get(lower) : state?.resources?.find((item) => item.id.toLowerCase() === lower);
  const absentTimestamps = calIndex ? (calIndex.absencesById.get(lower) || []) : [];
  const effectiveHistory = historyCache || (
    state?.workspace?.collectionMode === "scheduled-collector" && Array.isArray(state?.changeHistory?.records)
      ? state.changeHistory
      : null
  );
  const days = recentResourceDays(effectiveHistory, resourceId, Date.now(), ui.timezone, {
    missingNow: observed?.status === "missing" && observed.confirmed === true,
    createdAt: resource?.createdAt || "",
    absentTimestamps,
  });
  return `<div class="recent-days" role="group" aria-label="최근 10일 백업·변경·삭제">${recentDaysHtml(days, {
    esc,
    cell: (day, classes, label, inner) => {
      if ((!day.backedUp && !day.deleted) || day.status === "loading") {
        return `<span class="${classes}" role="img" title="${label}" aria-label="${label}">${inner}</span>`;
      }
      return `<button class="${classes}" data-action="recent-day" data-resource="${esc(resourceId)}" data-day="${day.date}" title="${label}" aria-label="${label}" ${!effectiveHistory ? "disabled" : ""}>${inner}</button>`;
    },
  })}</div>`;
}
function updateTree(reveal = false) {
  const matched = selectionRows();
  const nested = nestDependents(matched, rowsFor(state, ui.runId), SUPPORTED_RESOURCES);
  const rows = nested.tops;
  if (reveal) {
    const matchedIds = new Set(matched.map((row) => row.resource.id));
    rows.filter((row) => !matchedIds.has(row.resource.id)).forEach((row) => ui.expanded.add(row.resource.id));
    rows.forEach((row) => {
      if (ui.grouping === "type") ui.expanded.add(`type:${row.resource.type}`);
      else ancestors(state, row.resource.groupId).forEach((scope) => ui.expanded.add(scope.id));
    });
  }
  if (!matched.some((row) => row.resource.id === ui.selected)) ui.selected = null;
  const attention = (row) => backupHealth(state, row.resource.id).red;
  const paneNodes = buildPaneNodes(state, rows, { grouping: ui.grouping, attention });
  ui.pane.nodes = paneNodes;
  if (ui.pane.scope !== null && (!paneNodes.some((node) => node.key === ui.pane.scope)
      || (reveal && !rowsInScope(state, rows, ui.grouping, ui.pane.scope).length))) ui.pane.scope = null;
  // 트리를 펼치면(E 형) 표는 선택한 범위의 자원만 평평하게 보이고, 접으면(A 형) 계층마다 제목 행을 둔다.
  const treeLayout = ui.pane.open;
  const scoped = treeLayout ? rowsInScope(state, rows, ui.grouping, ui.pane.scope) : rows;
  const nodes = treeLayout ? resourceNodes(scoped, null, 1, ui.expanded, nested.children)
    : ui.grouping === "type" ? visibleTypeTree(rows, ui.expanded, nested.children) : visibleTree(state, rows, ui.expanded, false, nested.children);
  if (ui.selected && !nodes.some((node) => node.id === ui.selected)
      && [...nested.children.values()].some((list) => list.some((dep) => dep.row.resource.id === ui.selected))) ui.selected = null;
  ui.tree = nodes;
  if (!nodes.some((node) => node.id === ui.focus)) ui.focus = nodes[0]?.id;
  const body = nodes.map((node, index) => {
    const common = `data-node="${esc(node.id)}" tabindex="${ui.focus === node.id ? 0 : -1}" role="row" aria-level="${node.level}" aria-rowindex="${index + 2}" aria-posinset="${node.position}" aria-setsize="${node.setSize}"${node.expandable ? ` aria-expanded="${ui.expanded.has(node.id)}"` : ""}`;
    if (node.kind === "scope") {
      const open = ui.expanded.has(node.id);
      const labels = { managementGroup: "Management Group", subscription: "Subscription", resourceType: "리소스 종류", resourceGroup: "Resource Group" };
      return `<tbody class="tree-grid-group"><tr ${common} class="scope-row scope-${node.scope.kind}" aria-expanded="${open}"><td role="gridcell" colspan="7" data-tree-depth="${node.level - 1}"><div class="scope-cell">${indent(node.level - 1)}<button class="tree-toggle ${open ? "open" : ""}" data-action="toggle-scope" data-id="${node.id}" aria-label="${esc(node.scope.name)} ${open ? "접기" : "펼치기"}" tabindex="-1">${icon("chevron")}</button>${icon(node.scope.kind === "managementGroup" ? "layers" : node.scope.kind === "subscription" ? "cloud" : node.scope.kind === "resourceType" ? "box" : "folder")}<span class="scope-name">${esc(node.scope.name)}</span><span class="count-pill">${node.count}</span><span class="scope-kind">${labels[node.scope.kind]}</span></div></td></tr></tbody>`;
    }
    const row = node.row;
    const current = row.observation;
    const availability = restoreAvailability(state, row);
    const actor = current?.actor;
    const health = backupHealth(state, row.resource.id);
    const open = ui.expanded.has(node.id);
    const deps = node.deps || [];
    const dependent = node.dependent;
    const relation = dependent ? `<span class="relation-tag" title="${esc(dependent.owner)}의 ${dependent.relation === "contained" ? "포함" : "연관"} 리소스${dependent.shared ? ` · 다른 주 대상 ${dependent.shared}개와 공유` : ""}">${dependent.relation === "contained" ? "포함" : "연관"}${dependent.shared ? " · 공유" : ""}</span>` : "";
    const toggle = node.expandable
      ? `<button class="tree-toggle ${open ? "open" : ""}" data-action="toggle-scope" data-id="${esc(node.id)}" aria-label="${esc(row.resource.name)} 하위 리소스 ${deps.length}개 ${open ? "접기" : "펼치기"}" tabindex="-1">${icon("chevron")}</button>`
      : "";
    const containedChildDiff = deps.some(
      (dep) => dep.dependent?.relation === "contained" && dep.row?.status && !["same", "unknown"].includes(dep.row.status),
    );
    const shapeSummaryText = row.status === "same"
      ? (containedChildDiff ? "하위 구성 차이 있음" : "현재 형상 같음")
      : row.status === "unknown" ? "현재 비교 미확인" : "현재 형상 차이 있음";
    return `<tbody class="resource-group"><tr ${common} class="resource-row backup-${health.status} ${dependent ? "dependent-row" : ""} ${ui.selected === node.id ? "selected" : ""}" aria-selected="${ui.selected === node.id}" data-action="select-resource" data-id="${esc(node.id)}">
      <td role="gridcell"><input type="checkbox" tabindex="-1" aria-label="${esc(row.resource.name)} 선택" ${ui.selected === node.id ? "checked" : ""}></td>
      <td role="gridcell"><div class="resource-identity">${resourceSymbol(row.resource)}<span class="resource-name-wrap"><span class="resource-name-line"><span class="resource-name" title="${esc(node.id)}">${esc(row.resource.name)}</span>${toggle}</span>${relation ? `<span class="resource-region">${relation}</span>` : ""}</span></div></td>
      <td role="gridcell"><span class="type-text">${esc(row.resource.typeLabel)}</span><span class="table-sub">${row.snapshot.restoreSupported ? (row.snapshot.omittedCount ? `가능 속성 복원 · 제외 ${row.snapshot.omittedCount}개` : "형상 복원 지원") : "비교만 지원"}</span></td>
      <td role="gridcell"><time class="table-time" datetime="${esc(row.snapshot.capturedAt || "")}" title="${row.snapshot.capturedAt ? date(row.snapshot.capturedAt) + " " + timezone() : "검증된 백업 없음"}">${relativeTime(row.snapshot.capturedAt)}</time><span class="table-sub backup-health-sub" title="${esc(health.lastAttemptAt)}">${icon(BACKUP_STATUS[health.status].icon)}${health.label}</span></td>
      <td role="gridcell"><span class="table-time">${current?.status === "present" ? date(current.observedAt, true) : current?.status === "missing" ? "현재 부재 확인" : "조회 미확인"}</span><span class="table-sub">${esc(current?.code || current?.provisioningState || "ARM REST")}</span>${current?.warnings?.length ? `<span class="table-sub resource-warning">${icon("alert")}현재 형상 경고 · ${current.warnings.map(esc).join("<br>")}</span>` : ""}</td>
      <td role="gridcell">${miniCalendar(row.resource.id)}<span class="table-sub">${shapeSummaryText}</span></td>
      <td role="gridcell">${actor ? `<span class="actor-name" title="${esc(actor.operation)} · ${esc(actor.eventResourceId || row.resource.id)}">${esc(actor.caller)}</span><span class="table-sub">${date(actor.at, true)} · 최근 ${state.workspace.activityDays}일</span>` : '<span class="actor-empty">미확인</span><span class="table-sub">기간 내 없음·지연·권한 확인</span>'}<span class="sr-only">${esc(availability.reason)}</span></td>
          </tr></tbody>`;
  }).join("");
        const emptyTree = () => empty(treeLayout && ui.pane.scope !== null ? "선택한 계층 범위에 자원이 없습니다" : "조건에 맞는 백업 자원이 없습니다",
          treeLayout && ui.pane.scope !== null ? "왼쪽 계층에서 다른 범위를 고르거나 ‘전체’를 선택해 주세요."
            : selectedRun()?.absences.length ? "이 안전 백업은 부재 기록만 포함할 수 있습니다. 다른 기준 백업을 선택해 주세요." : "고객·백업 상태·검색 필터를 확인해 주세요.");
        renderTreePane($("#tree-pane"), { nodes: paneNodes, pane: ui.pane, rootCount: rows.length, rootAttention: rows.filter(attention).length }, { esc, icon });
        $("#tree-scope").innerHTML = treeLayout ? scopeBarHtml({ nodes: paneNodes, scope: ui.pane.scope, count: scoped.length }, { esc, icon }) : "";
        $("#tree-container").innerHTML = nodes.length ? `<table class="resource-table tree-grid" role="treegrid" aria-label="실제 Azure 최근 백업 상태와 최근 10일 변경" aria-multiselectable="false" aria-colcount="7" aria-rowcount="${nodes.length + 1}"><colgroup><col class="selection-col"><col class="resource-col"><col class="type-col"><col class="time-col"><col class="time-col"><col class="recent-col"><col class="actor-col"></colgroup><thead><tr role="row" aria-rowindex="1"><th role="columnheader"><span class="sr-only">선택</span></th><th role="columnheader">리소스</th><th role="columnheader">종류 / 복원 지원</th><th role="columnheader">백업 형상 · 상대시각</th><th role="columnheader">현재 형상</th><th role="columnheader">변경 달력 · 최근 10일</th><th role="columnheader">기간 내 최근 변경 주체</th></tr></thead>${body}</table>` : emptyTree();
  const extras = currentOnly(state, ui.runId);
  if (extras.length) notifier.notify({
    key: "current-only", level: "warning", dedupe: true,
    message: `이 기준 백업에 없는 현재 자원이 ${extras.length}개 있습니다. 백업 범위 차이일 수 있으며 자동 삭제하지 않습니다.`,
    details: { kind: "current-only", extras, runId: ui.runId, workspace: state.workspace },
  });
  else notifier.dismiss("current-only");
  const row = selectedRow();
  const availability = row ? restoreAvailability(state, row) : { allowed: false, cloneAllowed: false };
  const canStart = Boolean(availability.allowed || availability.cloneAllowed) && !ui.busy;
  const backupAvail = typeof immediateBackupAvailability === "function"
    ? immediateBackupAvailability(state, row, { busy: ui.busy, stale: ui.stale })
    : { allowed: Boolean(row && row.observation?.status === "present" && !ui.busy && !ui.stale), reason: !row ? "즉시 백업할 항목을 먼저 선택해 주세요." : "" };
  const restoreReason = !row ? "복원할 백업 항목을 먼저 선택해 주세요."
    : ui.busy ? "진행 중인 작업이 끝난 뒤 복원·복제를 시작할 수 있습니다."
      : !availability.allowed && availability.cloneAllowed ? `${availability.reason} 복원·복제 화면에서 백업 확인 및 복제를 진행할 수 있습니다.`
        : ui.stale && availability.allowed ? "최신 ARM 상태 확인 전입니다. 복원·복제 화면에서 최신 상태를 재확인한 뒤 적용합니다."
          : availability.reason;
  const hintText = !row ? ""
    : ui.busy ? "진행 중인 작업이 끝난 뒤 즉시 백업 또는 복원·복제를 시작할 수 있습니다."
      : row.snapshot?.viewOnly && backupAvail.allowed ? "보관된 검증 백업이 없습니다. ‘선택 리소스 백업’으로 지금 백업할 수 있습니다."
        : restoreReason;
  const backupBtn = $('[data-action="backup-selected"]');
  if (backupBtn) {
    backupBtn.disabled = false;
    if (backupAvail.allowed) {
      backupBtn.removeAttribute?.("aria-disabled");
      delete backupBtn.ariaDisabled;
    } else {
      backupBtn.setAttribute?.("aria-disabled", "true");
      backupBtn.ariaDisabled = "true";
    }
    if (backupAvail.reason) {
      backupBtn.setAttribute?.("data-tooltip", backupAvail.reason);
      if (backupBtn.dataset) backupBtn.dataset.tooltip = backupAvail.reason;
    } else {
      backupBtn.removeAttribute?.("data-tooltip");
      if (backupBtn.dataset) delete backupBtn.dataset.tooltip;
    }
    if (backupBtn.removeAttribute) backupBtn.removeAttribute("title");
    else backupBtn.title = "";
    if (typeof syncTooltipTarget === "function") syncTooltipTarget(backupBtn);
  }
  const restore = $('[data-action="start-restore"]');
  const tooltipText = !canStart ? restoreReason
    : (!availability.allowed || ui.stale) ? restoreReason : "";
  restore.disabled = false;
  if (canStart) {
    restore.removeAttribute?.("aria-disabled");
    delete restore.ariaDisabled;
  } else {
    restore.setAttribute?.("aria-disabled", "true");
    restore.ariaDisabled = "true";
  }
  if (tooltipText) {
    restore.setAttribute?.("data-tooltip", tooltipText);
    if (restore.dataset) restore.dataset.tooltip = tooltipText;
  } else {
    restore.removeAttribute?.("data-tooltip");
    if (restore.dataset) delete restore.dataset.tooltip;
  }
  if (restore.removeAttribute) restore.removeAttribute("title");
  else restore.title = "";
  if (typeof syncTooltipTarget === "function") syncTooltipTarget(restore);
  $("#selection-hint").innerHTML = row ? `<strong>${esc(row.resource.name)}</strong> 선택 · ${esc(hintText)}` : "리소스를 선택해 즉시 백업하거나 복원·복제를 시작하세요.";
}
function healthSignature() {
  const all = rowsFor(state, ui.runId);
  const counts = {};
  for (const row of all) {
    const s = backupHealth(state, row.resource.id).status;
    counts[s] = (counts[s] || 0) + 1;
  }
  return Object.keys(BACKUP_STATUS).map((status) => counts[status] || 0).join(",");
}
function diffTable(diffs, truncated = false) {
  return renderDiffWorkbenchHtml(diffs, {
    truncated,
    leftTitle: "선택한 백업 · 복원 목표",
    rightTitle: "현재 관측값",
    ariaLabel: "선택한 백업과 현재 관측값의 변경 속성 비교",
  });
}
function policyMatches(resource, policy) {
  const contained = resource.type.startsWith("microsoft.cdn/profiles/") || resource.type.startsWith("microsoft.network/loadbalancers/");
  if (!policyMatchesScope(state, resource, policy)) return false;
  if (!policy.types.includes(resource.type) && !(contained && policy.types.some((type) =>
    ["microsoft.cdn/profiles", "microsoft.network/loadbalancers"].includes(type) && resource.type.startsWith(type + "/")))) return false;
  const tags = Object.fromEntries(Object.entries(resource.tags || {}).map(([name, value]) => [name.toLowerCase(), value]));
  return policy.tags.every((rule) => Object.hasOwn(tags, rule.key.toLowerCase()) && (rule.operator === "exists" || tags[rule.key.toLowerCase()] === rule.value));
}
function updatePolicyPreview() {
  const roots = state.resources.filter((resource) => SUPPORTED_RESOURCES.some((entry) => entry.type === resource.type)
    && state.current[resource.id.toLowerCase()]?.status === "present" && policyMatches(resource, ui.policy));
  const selected = relatedPolicyResources(state.resources, state.current, roots);
  const clean = JSON.stringify(ui.policy) === JSON.stringify(state.policy);
  $("#target-count").textContent = selected.length;
  const dirty = $("#policy-dirty");
  if (dirty) {
    dirty.hidden = clean;
    dirty.textContent = clean ? "" : "아직 서버에 저장하지 않은 변경이 있습니다.";
  }
  const discard = $('[data-action="discard-policy"]');
  if (discard) {
    discard.disabled = ui.busy || clean;
    discard.title = clean ? "변경한 설정이 없습니다." : "";
  }
}
function computeScopeResourceCounts() {
  const scopeCounts = new Map();
  for (const resource of state.resources) {
    for (const scope of ancestors(state, resource.groupId)) {
      scopeCounts.set(scope.id, (scopeCounts.get(scope.id) ?? 0) + 1);
    }
  }
  return scopeCounts;
}
function openLivePolicyScopePicker() {
  const scopeCounts = computeScopeResourceCounts();
  openPolicyScopePicker({
    dialogElement: $("#app-dialog"),
    openDialog: dialog,
    closeDialog,
    initialDraft: ui.policy,
    getNodes: (draft) => policySelection(state, draft).map((node) => ({
      ...node,
      resourceCount: scopeCounts.get(node.id) ?? 0,
    })),
    toggleNode: (draft, scopeId, checked) => ({
      ...draft,
      scopeIds: togglePolicyScope(state, draft, scopeId, checked),
    }),
    setAllNodes: (draft, selectAll) => ({
      ...draft,
      scopeIds: selectAll
        ? policySelection(state, draft).filter((n) => !n.parentId).map((n) => n.id.toLowerCase())
        : [],
    }),
    countMatchedResources: (draft) => {
      const roots = state.resources.filter((resource) => SUPPORTED_RESOURCES.some((entry) => entry.type === resource.type)
        && state.current[resource.id.toLowerCase()]?.status === "present" && policyMatches(resource, draft));
      return relatedPolicyResources(state.resources, state.current, roots).length;
    },
    returnFocusSelector: '[data-action="open-policy-scope-picker"]',
    helpers: { esc, icon },
    onApply: (nextDraft) => {
      ui.policy = nextDraft;
      renderSettings();
    },
  });
}
function renderSettings() {
  const policy = ui.policy;
  const choices = policySelection(state, policy);
  const scopeNames = { managementGroup: "관리 그룹", subscription: "구독", resourceGroup: "리소스 그룹" };
  const scopeIcons = { managementGroup: "layers", subscription: "cloud", resourceGroup: "folder" };
  const scopeCounts = computeScopeResourceCounts();
  const topSelected = choices.filter(
    (node) => node.checked && !choices.some((p) => p.checked && p.id.toLowerCase() === node.parentId?.toLowerCase()),
  );
  const scopeTrigger = pickerTriggerHtml({
    ariaLabel: "허용된 리소스 체계 요약",
    segments: topSelected.slice(0, 3).map((node) => ({
      icon: scopeIcons[node.kind],
      kind: scopeNames[node.kind],
      value: node.name,
    })),
    emptyTitle: "선택된 범위가 없습니다",
    emptyHint: "관리 그룹 · 구독 · 리소스 그룹을 선택하세요",
    metaHtml: topSelected.length > 3 ? `<span class="count-pill">외 ${topSelected.length - 3}개</span>` : `<span class="count-pill">선택 ${topSelected.length}개</span>`,
    buttonLabel: "범위 선택",
    actionAttr: 'data-action="open-policy-scope-picker"',
    disabled: ui.busy,
    attention: topSelected.length === 0,
  }, { esc, icon });
  const wholeSubscription = state.workspace.inventoryScope === "subscription";
  const typeCards = SUPPORTED_RESOURCES.map((entry) =>
    resourceTypeOptionHtml(entry, policy.types.includes(entry.type), { esc, icon })).join("");
  $("#page-content").innerHTML = `
    <h1 class="sr-only">백업 대상 설정</h1>
    <div class="settings-layout"><div class="settings-sections">
    <section class="panel"><div class="panel-header"><h2 class="panel-title"><span class="section-number">01</span>수집할 리소스 종류</h2></div><div class="panel-body"><div class="type-grid">${typeCards}</div><p class="small-text muted">공유 VNet/Subnet·업무 데이터는 별도입니다.</p>${legacyPolicyTypes(policy.types).length ? '<p class="small-text" role="alert">기존 정책에 공식 목록 밖의 종류가 있습니다. 공식 종류를 선택해 다시 저장해야 새 백업을 실행할 수 있습니다. 기존 백업은 유지합니다.</p>' : ""}</div></section>
    <section class="panel"><div class="panel-header"><h2 class="panel-title"><span class="section-number">02</span>태그 조건 ${helpTipHtml("태그 조건", "입력한 모든 태그 조건을 만족하는 리소스만 선택합니다(AND).")}</h2></div><div class="panel-body">${policy.tags.length ? policy.tags.map((tag, index) => `<div class="tag-rule"><input type="text" data-tag-index="${index}" data-field="key" aria-label="태그 ${index + 1} 이름" value="${esc(tag.key)}" placeholder="customer"><select data-tag-index="${index}" data-field="operator" aria-label="태그 ${index + 1} 연산자"><option value="equals" ${tag.operator === "equals" ? "selected" : ""}>같음 =</option><option value="exists" ${tag.operator === "exists" ? "selected" : ""}>키 있음</option></select><input type="text" data-tag-index="${index}" data-field="value" aria-label="태그 ${index + 1} 값" value="${esc(tag.value)}" placeholder="customer-alpha" ${tag.operator === "exists" ? "disabled" : ""}><button class="icon-button" data-action="remove-tag" data-index="${index}" aria-label="태그 ${index + 1} 삭제">${icon("close")}</button></div>`).join("") : ""}${button("add-tag", "태그 조건 추가", "plus")}</div></section>
    <section class="panel"><div class="panel-header"><h2 class="panel-title"><span class="section-number">03</span>허용된 리소스 체계</h2><span class="context-chip">${wholeSubscription ? "구독 전체 조회·백업" : "LAB 범위"}</span></div><div class="panel-body">${scopeTrigger}${topSelected.length ? `<div class="scope-choices below-table">${topSelected.map((node) => `<div class="scope-choice ${node.kind}">${icon(scopeIcons[node.kind])}<span class="scope-choice-name" title="${esc(node.detail || node.id)}">${esc(node.name)}</span><span class="count-pill" title="이 범위에서 조회된 리소스 ${scopeCounts.get(node.id) ?? 0}개"><span class="sr-only">리소스 </span>${scopeCounts.get(node.id) ?? 0}<span class="sr-only">개</span></span><span class="scope-choice-detail">${esc(scopeNames[node.kind])} · 하위 포함</span><button class="icon-button" type="button" data-action="remove-policy-scope" data-id="${esc(node.id)}" aria-label="${esc(node.name)} 범위 제외" ${ui.busy ? "disabled" : ""}>${icon("close")}</button></div>`).join("")}</div>` : '<div class="scope-choices" hidden></div>'}</div></section>
    <p class="dirty-label" id="policy-dirty" hidden></p></div>
    <aside class="panel settings-summary"><div class="summary-preview"><h2 class="panel-title">다음 백업의 예상 대상 ${helpTipHtml("백업 대상 저장", "종류·모든 태그 조건·범위를 함께 적용하고 포함·연관 설정을 수집합니다. ‘대상 저장 후 백업’은 저장 후 바로 백업하고, ‘저장만’은 백업하지 않습니다. 저장한 대상은 일일 예약 백업에도 적용됩니다.")}</h2><div class="summary-preview-number"><strong id="target-count">0</strong><span>개 리소스</span></div><div class="summary-actions">${button("save-backup", "대상 저장 후 백업", "plus", true, ui.busy || ui.stale || legacyPolicyTypes(policy.types).length > 0)}${button("save-policy", "저장만", "check", false, ui.busy || ui.stale || legacyPolicyTypes(policy.types).length > 0)}${button("discard-policy", "변경 취소", "", false, ui.busy || JSON.stringify(policy) === JSON.stringify(state.policy))}</div></div></aside></div>`;
  updatePolicyPreview();
}

function startRestore(id, runId = ui.runId, fromCalendar = false, intent = "restore") {
  const row = rowsFor(state, runId).find((item) => item.resource.id.toLowerCase() === id.toLowerCase());
  const availability = restoreAvailability(state, row);
  const canProceed = intent === "clone" ? (availability.cloneAllowed ?? availability.allowed) : availability.allowed;
  if (!canProceed) throw new ConsoleError((intent === "clone" && availability.cloneReason) || availability.reason);
  const sourceRunId = row.snapshot?.sourceRunId || runId;
  if (!fromCalendar) {
    browseBackups(row.resource.id, "", sourceRunId !== "latest" ? sourceRunId : "");
    return;
  }
  if (typeof document !== "undefined" && location.hash === "#restore" && $("#restore-plan-section")) {
    selectRestoreAction({ resourceId: row.resource.id, afterRunId: sourceRunId }, intent);
    return;
  }
  openBundle(row, sourceRunId, intent);
}
function renderRestore() {
  if (historyPanel) { historyPreferences = historyPanel.snapshot(); historyPanel.destroy(); historyPanel = null; }
  if (bundlePanel) { bundlePreferences = bundlePanel.snapshot(); bundlePanel.destroy(); bundlePanel = null; }
  const target = $("#page-content");
  if (!ui.restoreTarget) {
    const available = backupItems(state);
    const preferred = available.find((item) =>
      SUPPORTED_RESOURCES.some((entry) => entry.type === item.resource.type.toLowerCase()),
    ) || available[0];
    if (preferred) ui.restoreTarget = preferred.resource.id;
  }
  if (!ui.restore?.bundle && !ui.job?.recovery && ["Queued", "Running"].includes(ui.job?.status)
      && (ui.job?.action === "bundle-restore" || (ui.job?.action === "bundle-backup" && ui.job?.origin !== "status"))) {
    ui.restore = {
      bundle: true,
      intent: ui.job.operationMode === "clone" ? "clone" : "restore",
      runId: ui.job.sourceRunId || "current",
    };
    ui.restoreStepOverrides = {};
  }
  const chosen = restoreItem(state, ui.restoreTarget)?.resource.id || "";
  target.innerHTML = `${restoreHeading()}<div id="restore-recovery" class="restore-recovery"></div><div class="restore-stepper" id="restore-stepper">${restoreTargetPanel()}</div>`;
  recovery.mount($("#restore-recovery"));
  if (!chosen) {
    $("#restore-stepper")?.insertAdjacentHTML(
      "beforeend",
      `${restoreBackupStepHtml(state, "", null, { expanded: false, esc, icon, timezone: ui.timezone, calendarHtml: "" })}<div id="restore-plan-section" class="restore-plan-steps">${restoreUpcomingStepsHtml(false, { esc, icon })}</div>`,
    );
    return;
  }
  renderRestoreCalendar(chosen);
  if (ui.restore?.bundle) {
    renderBundleWorkbench(ui.restore.intent || "restore");
  }
}
function updateRestoreGate() {
  const r = ui.restore;
  if (!r?.plan?.targetResourceId) return;
  const execute = $('[data-action="execute-restore"]');
  if (execute) execute.disabled = !r.confirmed || r.confirmTarget !== r.plan.targetResourceId.split("/").at(-1)
    || (r.plan.mode === "update" && r.plan.comparison.status === "same") || ui.busy || ui.stale;
}

function logsEmpty() {
  if (ui.logTab !== "analytics") return empty("표시할 작업 기록이 없습니다", "새 작업의 완료 기록은 현재 상태를 다시 조회한 뒤 읽습니다.");
  const ws = state?.workspace || session?.workspace;
  if (ws?.loggingEnabled === false) {
    return ws.loggingWarning
      ? empty("Log Analytics 점검 필요", `${esc(ws.loggingWarning)} · 백업·복원과 Storage 작업 완료 기록 탭은 정상 동작합니다.`, "", "alert")
      : empty("Log Analytics Workspace·DCR 미연결", "현재는 Storage 작업 완료 기록 탭과 App Service 컨테이너 로그를 사용합니다. 추후 Workspace·DCR을 수동 구성해 연결할 수 있습니다.");
  }
  if (ui.logs?.error) return empty("로그 조회에 실패했습니다", "위 오류를 확인한 뒤 다시 조회해 주세요. 실패한 조회를 빈 결과로 보지 마세요.", "", "alert");
  if (!ui.logs) return empty("아직 조회하지 않았습니다", "기간·수준을 정하고 ‘실제 로그 조회’를 눌러 주세요.");
  return empty("조건에 맞는 로그가 없습니다", "기간·수준을 넓혀 보세요. 수집 지연으로 최근 작업이 아직 보이지 않을 수 있습니다.");
}
function renderLogs() {
  const filters = ui.logFilters;
  const ws = state?.workspace || session?.workspace;
  const loggingDisabled = ws?.loggingEnabled === false;
  const queryDisabled = ws?.loggingConfigured ? false : loggingDisabled;
  const entries = ui.logTab === "analytics" ? ui.logs?.logs || [] : state.journal;
  $("#page-content").innerHTML = `
    ${heading("로그·작업 이력")}
    ${summaryCardsHtml()}
    <div class="workflow-bar"><button class="workflow-button ${ui.logTab === "analytics" ? "active" : ""}" data-action="log-tab" data-id="analytics">Log Analytics · 실제 조회</button><button class="workflow-button ${ui.logTab === "journal" ? "active" : ""}" data-action="log-tab" data-id="journal">${esc(archiveLabel())} · 작업 완료 기록</button></div>
    <div class="notice ${ui.logs?.error && ui.logTab === "analytics" ? "error" : ""} below-table">${icon("info")}${ui.logTab === "analytics"
      ? loggingDisabled
        ? ws?.loggingWarning
          ? `Log Analytics 설정 점검 필요(${esc(ws.loggingWarning)}). 백업·복원은 멈추지 않으며 Storage 작업 완료 기록 탭에서 이력을 확인할 수 있습니다.`
          : "Log Analytics Workspace·DCR이 연결되지 않았습니다. 작업 이력은 Storage 작업 완료 기록 탭에서 확인하세요."
        : ui.loading ? "Workspace를 조회하고 있습니다. 아래 이전 결과는 새 조회가 완료된 뒤 교체합니다."
        : ui.logs?.error ? esc(ui.logs.error) : ui.logs ? `Workspace에서 ${ui.logs.logs.length}건을 조회했습니다. 수집·색인 지연으로 직전 작업이 아직 보이지 않을 수 있습니다. 다른 원천으로 자동 대체하지 않습니다.`
        : "Log Analytics Workspace의 실제 로그를 조회하는 탭입니다. 서버 작업 기록은 별도 탭에서 봅니다."
      : `${esc(archiveLabel())}에 저장한 작업 완료 기록입니다. Log Analytics 조회 결과와 혼합하거나 대신하지 않습니다. 실행 중 작업은 상단 작업 ID로 확인하세요.`}</div>
    <section class="panel below-table"><div class="panel-header"><h2 class="panel-title">${ui.logTab === "analytics" ? "ArmBackup_CL · 지정 Workspace" : "서버의 영속 작업 이력"}</h2><span class="panel-header-note">${timezone()} · 원천 분리</span></div>
      ${ui.logTab === "analytics" ? `<form class="toolbar" id="logs-form"><label class="search-field">${icon("search")}<input type="search" name="search" aria-label="로그 검색" placeholder="이벤트·티켓·리소스·작업 ID" value="${esc(filters.search)}"></label><select name="days" aria-label="로그 조회 기간">${[1, 7, 30].map((days) => `<option value="${days}" ${days === filters.days ? "selected" : ""}>최근 ${days === 1 ? "24시간" : days + "일"}</option>`).join("")}</select><select name="level" aria-label="로그 수준"><option value="">모든 수준</option>${["Information", "Warning", "Error"].map((level) => `<option ${filters.level === level ? "selected" : ""}>${level}</option>`).join("")}</select><button class="button primary" type="submit" ${ui.loading || queryDisabled ? "disabled" : ""}>실제 로그 조회</button></form>` : ""}
      ${entries.length ? `<div class="table-scroll"><table class="logs-table" aria-label="${ui.logTab === "analytics" ? "실제 Log Analytics 로그" : "서버 작업 완료 기록"}"><colgroup><col class="time-col"><col class="level-col"><col class="event-col"><col><col class="detail-col"></colgroup><thead><tr><th>시각 · ${timezone()}</th><th>${ui.logTab === "analytics" ? "수준" : "결과"}</th><th>${ui.logTab === "analytics" ? "이벤트" : "작업"}</th><th>티켓 · 추적 ID · 대상</th><th><span class="sr-only">상세</span></th></tr></thead><tbody>${entries.map((entry, index) => `<tr><td><time class="table-time">${date(entry.time || entry.finishedAt)}</time><span class="table-sub">${ui.logTab === "analytics" ? "Log Analytics" : esc(archiveLabel())}</span></td><td><span class="log-level ${entry.level || (entry.status === "Failed" ? "Error" : "Information")}">${esc(entry.level || entry.status)}</span>${entry.decision ? `<span class="table-sub">${DECISIONS[entry.decision.choice] || ""}</span>` : ""}</td><td class="log-event"><span class="mono">${esc(entry.event || entry.action)}</span>${entry.recovery ? `<span class="table-sub">${entry.recovery.choice === "undo" ? "되돌리기" : "이어서 진행"} · ${esc(entry.recovery.jobId.slice(0, 8))}</span>` : ""}</td><td><span class="log-message">${esc(entry.ticket || entry.details?.ticket || "티켓 없음")}</span><span class="table-sub mono">${esc(entry.correlationId || entry.id)}</span><span class="table-sub">${esc((entry.resourceId || entry.targetResourceId || "").split("/").at(-1))}</span></td><td><button class="icon-button" data-action="log-detail" data-index="${index}" aria-label="로그 ${index + 1} 상세">${icon("chevron")}</button></td></tr>`).join("")}</tbody></table></div>` : logsEmpty()}
      <div class="table-bottom"><span>${entries.length}건 · ${ui.logTab === "analytics" ? "최대 200건, 지정 RG와 상관관계 범위만" : "최근 완료 작업 최대 30건"}</span>${ui.logTab === "journal" ? button("refresh", "작업 상태 새로고침", "refresh") : ""}</div></section>
    ${ui.logs?.query && ui.logTab === "analytics" ? `<details class="panel query-panel"><summary>실제 실행한 KQL 확인</summary><pre>${esc(ui.logs.query)}</pre></details>` : ""}`;
}
async function loadLogs() {
  ui.loading = true;
  renderLogs();
  try {
    ui.logs = await api.logs(ui.logFilters);
    ui.logTab = "analytics";
    errors.clear();
  } catch (error) {
    ui.logs = { error: failure(error), logs: [] };
    showError(error);
  } finally { ui.loading = false; renderLogs(); }
}

function focusTree(id) {
  const row = $$("[data-node]").find((item) => item.dataset.node === id);
  if (!row) return;
  ui.focus = id;
  $$("[data-node]").forEach((item) => { item.tabIndex = item === row ? 0 : -1; });
  row.focus({ preventScroll: true }); row.scrollIntoView({ block: "nearest" });
}
function treeKey(event) {
  const element = event.target.closest("[data-node]");
  if (!element || event.target !== element) return;
  const index = ui.tree.findIndex((node) => node.id === element.dataset.node);
  const node = ui.tree[index];
  let next;
  if (event.key === "ArrowDown") next = ui.tree[Math.min(index + 1, ui.tree.length - 1)].id;
  else if (event.key === "ArrowUp") next = ui.tree[Math.max(index - 1, 0)].id;
  else if (event.key === "Home") next = ui.tree[0].id;
  else if (event.key === "End") next = ui.tree.at(-1).id;
  else if (event.key === "ArrowRight" && (node.kind === "scope" || node.expandable)) {
    if (!ui.expanded.has(node.id)) { ui.expanded.add(node.id); updateTree(); next = node.id; }
    else next = ui.tree[index + 1]?.id;
  } else if (event.key === "ArrowLeft") {
    if ((node.kind === "scope" || node.expandable) && ui.expanded.has(node.id)) { ui.expanded.delete(node.id); updateTree(); next = node.id; }
    else next = node.parentId;
  } else if (["Enter", " "].includes(event.key)) {
    if (node.kind === "scope") {
      if (ui.expanded.has(node.id)) ui.expanded.delete(node.id); else ui.expanded.add(node.id);
    } else ui.selected = ui.selected === node.id ? null : node.id;
    updateTree(); next = node.id;
  } else return;
  event.preventDefault();
  if (next) focusTree(next);
}

async function action(name, target) {
  if (name === "close-dialog") { closeDialog(); return; }
  if (name === "copy-issue-detail") {
    try {
      const ok = await copyDiagnosticText(currentIssueCopyText, document);
      if (target) target.innerHTML = ok ? `${icon("check")}복사됨` : "원문 영역에서 직접 복사해 주세요";
    } catch {
      if (target) target.textContent = "원문 영역에서 직접 복사해 주세요";
    }
    return;
  }
  const readOnlyActions = new Set([
    "storage-refresh", "storage-query-prefix", "storage-dir", "storage-open-dir",
    "storage-toggle-dir", "storage-toggle-row", "storage-clear-search", "storage-inspect-blob",
    "admin-reload", "backup-filter", "recent-day", "browse-backups", "open-resource-picker",
    "pick-restore-item", "clear-restore", "toggle-restore-step", "show-day-changes", "recent-detail", "toggle-scope",
    "select-resource", "current-only", "restore-status", "restore-logs", "log-tab", "log-detail",
  ]);
  if (ui.loading || (ui.busy && !readOnlyActions.has(name))) {
    throw new ConsoleError("조회 또는 백그라운드 작업이 진행 중입니다. 완료 상태를 확인한 뒤 새 작업을 실행해 주세요.");
  }
  if (name === "refresh") { historyCache = null; await refresh(ui.runId, true, true); await recovery.load(); return; }
  if (name === "storage-refresh") { ui.storage.error = ""; await loadStorage(ui.storage.requestPrefix, true); return; }
  if (name === "storage-query-prefix") {
    const nextPrefix = target.dataset.prefix || "";
    if (nextPrefix && ui.storage.index) selectStorageDirectory(ui.storage.index, ui.storage, nextPrefix);
    else ui.storage.pane.scope = null;
    await loadStorage(nextPrefix, true);
    return;
  }
  if (name === "storage-dir") {
    selectStorageDirectory(ui.storage.index, ui.storage, target.dataset.dir || "");
    updateStorageView();
    return;
  }
  if (name === "storage-open-dir") {
    selectStorageDirectory(ui.storage.index, ui.storage, target.dataset.dir || "");
    updateStorageView();
    focusStorageRow($("#main"), ui.storage, "");
    return;
  }
  if (name === "storage-toggle-dir" || name === "storage-toggle-row") {
    toggleStorageTableDir(ui.storage, target.dataset.dir || "");
    updateStorageView();
    focusStorageRow($("#main"), ui.storage, `scope:${target.dataset.dir}`);
    return;
  }
  if (name === "storage-clear-search") {
    ui.storage.query = "";
    const input = $("#storage-search");
    if (input) { input.value = ""; input.focus(); }
    updateStorageView();
    return;
  }
  if (name === "storage-inspect-blob") {
    dialog("Blob 상세 정보", blobDetailDialogHtml(ui.storage.index, target.dataset.blob || "", { esc, date, timezone: timezone() }));
    return;
  }
  if (name === "admin-reload") { ui.admin.error = ""; renderAdmin(); return; }
  if (name === "admin-proc-reload") {
    await loadAdminProcedures(ui.admin.procedures.selectedSlug);
    toast("절차 Runbook 및 실행 피드백 목록을 새로 불러왔습니다.");
    return;
  }
  if (name === "admin-proc-validate") {
    const res = await api.validateProcedure(ui.admin.procedures.draftMarkdown);
    toast(`검증 통과: ${res.title} (API ${res.preferredApiVersion || "기본"} · 복구 규칙 ${res.remediationCount}개 · 제외 경로 ${res.stripPathCount}개)`);
    return;
  }
  if (name === "admin-proc-save") {
    const proc = ui.admin.procedures;
    if (!proc.selectedSlug) return;
    proc.saving = true;
    try {
      const saved = await api.saveProcedure(proc.selectedSlug, proc.draftMarkdown, proc.summary);
      proc.detail = saved;
      proc.draftMarkdown = saved.markdown || "";
      proc.summary = "";
      proc.dirty = false;
      proc.overview = await api.proceduresOverview();
      const nonCurrent = (saved.history || []).filter((h) => !h.isCurrent);
      proc.selectedHistoryBlob = nonCurrent[0]?.blobName || "";
      toast(`${saved.title} 절차 Runbook v${saved.revision}을 저장했습니다. 코드 배포 없이 다음 복원·복제부터 즉시 반영됩니다.`);
    } finally {
      proc.saving = false;
      renderAdmin();
    }
    return;
  }
  if (name === "admin-proc-rollback" || name === "admin-proc-reset-seed") {
    const proc = ui.admin.procedures;
    if (!proc.selectedSlug) return;
    const resetToSeed = name === "admin-proc-reset-seed";
    if (!resetToSeed && !proc.selectedHistoryBlob) {
      throw new ConsoleError("롤백할 이전 버전을 선택해 주세요.");
    }
    proc.saving = true;
    try {
      const restored = await api.rollbackProcedure(proc.selectedSlug, {
        historyBlob: resetToSeed ? "" : proc.selectedHistoryBlob,
        resetToSeed,
      });
      proc.detail = restored;
      proc.draftMarkdown = restored.markdown || "";
      proc.summary = "";
      proc.dirty = false;
      proc.overview = await api.proceduresOverview();
      const nonCurrent = (restored.history || []).filter((h) => !h.isCurrent);
      proc.selectedHistoryBlob = nonCurrent[0]?.blobName || "";
      toast(resetToSeed ? `${restored.title} 절차를 초기 Seed 기준으로 복원했습니다 (v${restored.revision}).` : `${restored.title} 절차를 선택한 이전 버전으로 롤백했습니다 (v${restored.revision}).`);
    } finally {
      proc.saving = false;
      renderAdmin();
    }
    return;
  }
  if (name === "admin-view-feedback") {
    dialogTrigger = target;
    const jobOrBlob = target.dataset.feedbackBlob || "";
    const detail = await api.feedbackExecution(jobOrBlob);
    dialog("복원·복제 실행 원장 및 ARM API Flight Recorder", renderFeedbackDetailDialogHtml(detail, { esc, date, timezone: timezone() }));
    $("#dialog-actions [data-action='close-dialog']")?.focus({ preventScroll: true });
    return;
  }
  if (name === "admin-save-schedule") {
    const { time, enabled } = ui.admin.form;
    ui.admin.data = await api.saveSchedule({ time, enabled });
    ui.admin.loadedAt = Date.now();
    renderAdmin();
    toast(enabled ? `매일 ${time} (KST)에 백업합니다.` : "일일 백업을 껐습니다.");
    return;
  }
  if (name === "admin-save-retention") {
    const merged = { ...defaultRetentionFields(ui.admin.data), ...ui.admin.form };
    if (!validRetentionForm(merged)) throw new ConsoleError("보존 정책의 입력 범위를 확인해 주세요.");
    ui.admin.data = await api.saveRetention(buildRetentionPayload(merged));
    ui.admin.form = { ...ui.admin.form, ...defaultRetentionFields(ui.admin.data) };
    ui.admin.loadedAt = Date.now();
    renderAdmin();
    toast("저장소 데이터 및 백업 보존 정책을 저장했습니다.");
    return;
  }
  if (name === "admin-preview-retention") {
    dialogTrigger = target;
    const preview = await api.previewMaintenance("all");
    dialog("보존 정리 대상 미리보기", maintenancePreviewDialogHtml(preview, { esc }));
    $("#dialog-actions [data-action='close-dialog']")?.focus({ preventScroll: true });
    return;
  }
  if (name === "admin-run-internal-retention" || name === "admin-run-retention") {
    const scope = name === "admin-run-internal-retention" ? "internal" : "all";
    const job = await operation("maintenance", { scope });
    ui.admin.loadedAt = 0;
    if (scope === "all") { historyCache = null; await refresh(); }
    await loadAdmin();
    const res = job.result || {};
    toast(
      scope === "internal"
        ? `내부 캐시·관리 파일 ${res.internalDeletedBlobs || 0}개 (${formatBytes(res.internalDeletedBytes || 0)})를 정리했습니다.`
        : `내부 파일 ${res.internalDeletedBlobs || 0}개 · 만료 백업 ${res.backupDeletedRuns || 0}건 (${formatBytes((res.internalDeletedBytes || 0) + (res.backupDeletedBytes || 0))})을 정리했습니다.`,
    );
    return;
  }
  if (name === "admin-preview-migration") {
    dialogTrigger = target;
    const prune = ui.admin.form.pruneLegacy !== false;
    const preview = await api.previewMigration(prune);
    dialog("v2 백업 포맷 마이그레이션 미리보기", migrationPreviewDialogHtml(preview, { esc }));
    $("#dialog-actions [data-action='close-dialog']")?.focus({ preventScroll: true });
    return;
  }
  if (name === "admin-run-migration") {
    const pruneLegacy = ui.admin.form.pruneLegacy !== false;
    const job = await operation("migration", { pruneLegacy });
    ui.admin.loadedAt = 0;
    historyCache = null;
    await refresh();
    await loadAdmin();
    const res = job.result || {};
    toast(
      `구버전 백업 ${res.migratedCount || 0}건을 v2 패키지(.pack)로 전환하고 개별 파일 ${res.legacyBlobsRemoved || 0}개를 정리했습니다.`,
    );
    return;
  }
  if (name === "admin-purge") {
    const { confirmGroup, confirmPhrase } = ui.admin.form;
    if (!purgeReady(ui.admin.data, ui.admin.form)) throw new ConsoleError("확인 값을 정확히 입력해 주세요.");
    const job = await operation("purge", { confirmGroup, confirmPhrase });
    ui.admin.form = { ...ui.admin.form, confirmGroup: "", confirmPhrase: "" };
    ui.admin.loadedAt = 0;
    ui.restore = null; ui.restoreTarget = ""; historyCache = null; bundlePreferences = null; historyPreferences = null;
    await refresh("latest");
    toast(`저장된 백업 파일 ${job.result.deletedTotal}개를 삭제했습니다.`);
    return;
  }
  if (name === "backup-filter") {
    const onStatus = ui.page === "status";
    ui.filters.backupStatus = onStatus && ui.filters.backupStatus === target.dataset.id ? "all" : target.dataset.id;
    if (!onStatus) { location.hash = "status"; return; }
    $("#backup-status-filter").value = ui.filters.backupStatus; updateTree(true);
  }
  if (name === "recent-day") {
    browseBackups(target.dataset.resource, target.dataset.day);
    return;
  }
  if (name === "browse-backups") { browseBackups(); return; }
  if (name === "toggle-restore-step") { toggleLiveRestoreStep(Number(target.dataset.step)); return; }
  if (name === "open-resource-picker") { openRestoreResourcePicker(); return; }
  if (name === "open-policy-scope-picker") { openLivePolicyScopePicker(); return; }
  if (name === "remove-policy-scope") {
    ui.policy.scopeIds = togglePolicyScope(state, ui.policy, target.dataset.id, false);
    renderSettings();
    $('[data-action="open-policy-scope-picker"]')?.focus({ preventScroll: true });
    return;
  }
  if (name === "pick-restore-item") { browseBackups(target.dataset.id); return; }
  if (name === "clear-restore") {
    openRestoreResourcePicker();
    return;
  }
  if (name === "show-day-changes") {
    const days = recentResourceDays(historyCache, target.dataset.resource, Date.now(), ui.timezone);
    const day = days.find((day) => day.date === target.dataset.day);
    ui.recentGeneration++;
    ui.recentRecords = day.records;
    dialog(`${day.date} · ${target.dataset.resource.split("/").at(-1)}`,
      `<p>백업 관측 간 기록 · ${timezone()} · ${day.changes}건 변경</p>${day.records.length ? day.records.map((record, index) =>
        `<div class="recent-record">${date(record.at)} · ${esc(HISTORY_KINDS[record.kind])} · 속성 ${record.propertyCount}개 <button class="button small" data-action="recent-detail" data-index="${index}" ${record.kind === "unknown" ? "disabled" : ""}>${icon("edit")}이전/이후 원본</button></div>`).join("") : "<p>이 날짜의 이 리소스는 관측 기록이 없습니다. 변화 없음으로 판정하지 않습니다.</p>"}`);
  }
  if (name === "recent-detail") {
    const generation = ++ui.recentGeneration;
    const record = ui.recentRecords[Number(target.dataset.index)];
    target.disabled = true;
    try {
      const detail = await api.historyDetail(record);
      if (generation !== ui.recentGeneration || !$("#app-dialog").open) return;
      $("#dialog-body").innerHTML = `<p>이전 ${date(detail.beforeAt)} → 이후 ${date(detail.afterAt)} · ${timezone()}</p>${detail.comparison.diffs.length ? diffTable(detail.comparison.diffs, detail.comparison.truncated) : `<p>${esc(detail.comparison.reason)}</p>`}`;
    } finally { if (target.isConnected) target.disabled = false; }
  }
  if (name === "toggle-scope") {
    if (ui.expanded.has(target.dataset.id)) ui.expanded.delete(target.dataset.id); else ui.expanded.add(target.dataset.id);
    updateTree(); focusTree(target.dataset.id);
  }
  if (name === "select-resource") {
    ui.selected = ui.selected === target.dataset.id ? null : target.dataset.id;
    updateTree(); focusTree(target.dataset.id);
  }
  if (name === "current-only") showCurrentOnly();
  if (name === "backup-now") {
    if (ui.policy && JSON.stringify(ui.policy) !== JSON.stringify(state.policy)) throw new ConsoleError("대상 설정에 미저장 변경이 있습니다. 먼저 저장하거나 취소해 주세요.");
    const job = await operation("backup", { label: `MSP manual · ${date(new Date().toISOString())}` });
    historyCache = null;
    ui.runId = "latest";
    await refresh("latest", true, true);
    if (job.result.failedCount > 0) {
      toast(
        `${job.result.capturedCount}개 관리 형상을 ${archiveLabel()}에 백업했습니다 · ${job.result.failedCount}개 항목은 오류로 제외되었습니다.`,
        "warning",
        {
          kind: "backup-partial",
          job,
          capturedCount: job.result.capturedCount,
          failedCount: job.result.failedCount,
          captureFailures: job.result.captureFailures || [],
          workspace: state?.workspace || null,
        },
      );
    } else {
      toast(`${job.result.capturedCount}개 관리 형상을 ${archiveLabel()}에 보관하고 완료 표식·로그 전송을 확인했습니다.`);
    }
  }
  if (name === "save-backup") {
    const job = await operation("backup", { policy: clone(ui.policy), label: `MSP manual · ${date(new Date().toISOString())}` });
    historyCache = null;
    ui.runId = "latest";
    await refresh("latest", true, true);
    if (job.result.failedCount > 0) {
      toast(
        `대상을 저장하고 ${job.result.capturedCount}개 관리 형상을 ${archiveLabel()}에 백업했습니다 · ${job.result.failedCount}개 항목은 오류로 제외되었습니다.`,
        "warning",
        {
          kind: "backup-partial",
          job,
          capturedCount: job.result.capturedCount,
          failedCount: job.result.failedCount,
          captureFailures: job.result.captureFailures || [],
          workspace: state?.workspace || null,
        },
      );
    } else {
      toast(`대상을 저장하고 ${job.result.capturedCount}개 관리 형상을 ${archiveLabel()}에 백업했습니다.`);
    }
  }
  if (name === "add-tag") {
    ui.policy.tags.push({ key: "", operator: "equals", value: "" });
    renderSettings();
    if (typeof $$ === "function") $$("[data-tag-index][data-field='key']").at(-1)?.focus();
  }
  if (name === "remove-tag") { ui.policy.tags.splice(Number(target.dataset.index), 1); renderSettings(); }
  if (name === "discard-policy") { ui.policy = clone(state.policy); renderSettings(); }
  if (name === "save-policy") {
    const job = await operation("policy", { policy: ui.policy });
    ui.policy = clone(job.result.policy);
    historyCache = null;
    await refresh(ui.runId, true, true);
    toast(`다음 백업(수동·일일 예약)에 적용할 대상 정책을 ${archiveLabel()}에 저장했습니다.`);
  }
  if (name === "backup-selected") {
    const row = selectedRow();
    if (!row) return;
    const availability = immediateBackupAvailability(state, row, { busy: ui.busy, stale: ui.stale });
    if (!availability.allowed) return;
    const targetId = availability.targetResourceId || row.resource.id;
    const targetLabel = availability.targetName || row.resource.name;
    await startBackgroundOperation(
      "bundle-backup",
      {
        resourceIds: [targetId],
        includeRelated: true,
        origin: "status",
        label: `개별 백업 · ${targetLabel} · ${date(new Date().toISOString())}`,
      },
      { origin: "status", targetName: targetLabel },
    );
    return;
  }
  if (name === "start-restore") {
    const row = selectedRow();
    if (!row || ui.busy) return;
    const availability = restoreAvailability(state, row);
    if (!availability.allowed && !availability.cloneAllowed) return;
    const sourceRunId = row.snapshot?.sourceRunId || (ui.runId !== "latest" ? ui.runId : "");
    if (sourceRunId && (availability.allowed || availability.cloneAllowed)) {
      const intent = availability.allowed ? "restore" : "clone";
      historyPreferences = { weeks: 53, metric: "backups", showAll: true, selectedDate: "",
        selectedRunId: sourceRunId, activeAction: intent, filters: { customer: "", type: "", query: "" } };
      openBundle(row, sourceRunId, intent);
    } else {
      browseBackups(ui.selected, "", sourceRunId);
    }
  }
  if (name === "restore-next") { ui.restore.step = 2; renderRestore(); }
  if (name === "restore-back") { ui.restore.step = Math.max(1, ui.restore.step - 1); ui.restore.plan = null; ui.restore.confirmed = false; renderRestore(); }
  if (name === "review-plan") {
    ui.loading = true;
    renderRestore();
    try {
      const r = ui.restore;
      r.plan = await api.review({ resourceId: r.resourceId, runId: r.runId, mode: r.mode,
        targetName: r.targetName, ticket: r.ticket, reason: r.reason });
      r.step = 3; r.confirmed = false; r.confirmTarget = "";
      errors.clear();
    } finally { ui.loading = false; renderRestore(); }
  }
  if (name === "execute-restore") {
    const r = ui.restore;
    if (!r.confirmed || r.confirmTarget !== r.plan.targetResourceId.split("/").at(-1)) throw new ConsoleError("실행 확인과 대상 이름을 확인해 주세요.");
    const plan = r.plan;
    try {
      const job = await operation("restore", { planId: plan.id, approvalSha256: plan.approvalSha256, confirmTarget: r.confirmTarget });
      r.result = job.result;
      await refresh(r.runId);
      renderRestore();
    } catch (error) {
      r.confirmed = false; r.plan = null; r.step = 2;
      await refresh(r.runId);
      renderRestore();
      throw error;
    }
  }
  if (name === "restore-status") { location.hash = "status"; }
  if (name === "restore-logs") { ui.logFilters.search = ui.restore.result.ticket; ui.logTab = "analytics"; location.hash = "logs"; await loadLogs(); }
  if (name === "log-tab") { ui.logTab = target.dataset.id; renderLogs(); }
  if (name === "log-detail") {
    const entries = ui.logTab === "analytics" ? ui.logs.logs : state.journal;
    dialog(ui.logTab === "analytics" ? "Log Analytics 실제 레코드" : "서버 작업 완료 기록", `<pre>${esc(JSON.stringify(entries[Number(target.dataset.index)], null, 2))}</pre>`);
  }
}

document.addEventListener("click", (event) => {
  if (narrowScreen.matches && $("#sidebar").classList.contains("mobile-open")
      && !$("#sidebar").contains(event.target) && !$("#menu-toggle").contains(event.target)) {
    $("#sidebar").classList.remove("mobile-open");
    syncNavigation();
    event.preventDefault();
    return;
  }
  const link = event.target.closest('a[href^="#"]');
  if (link && ui.loading && !state) { event.preventDefault(); toast("최초 화면 데이터를 불러온 뒤 이동해 주세요.", "warning"); return; }
  if (link) {
    $("#sidebar").classList.remove("mobile-open");
    syncNavigation();
  }
  const target = event.target.closest("[data-action]");
  if (target && !target.disabled && target.getAttribute("aria-disabled") !== "true") action(target.dataset.action, target).catch(showError);
});
$("#main").addEventListener("input", (event) => {
  const target = event.target;
  if (target.id === "resource-search") { ui.filters.query = target.value; updateTree(true); }
  if (target.id === "storage-search") { ui.storage.query = target.value; updateStorageView(); }
  if (target.dataset.tagIndex !== undefined && ["key", "value"].includes(target.dataset.field)) {
    ui.policy.tags[Number(target.dataset.tagIndex)][target.dataset.field] = target.value;
    updatePolicyPreview();
  }
  const fields = { "target-name": "targetName", "restore-ticket": "ticket", "restore-reason": "reason", "confirm-target": "confirmTarget" };
  if (fields[target.id] && ui.restore) { ui.restore[fields[target.id]] = target.value; updateRestoreGate(); }
  const adminFields = {
    "admin-time": "time",
    "admin-confirm-group": "confirmGroup",
    "admin-confirm-phrase": "confirmPhrase",
    "admin-view-grace": "viewOrphanGraceMinutes",
    "admin-plan-hours": "planRetentionHours",
    "admin-job-days": "jobRetentionDays",
    "admin-job-max": "jobMaxCount",
    "admin-config-revs": "configHistoryMaxRevisions",
    "admin-daily-days": "dailyKeepDays",
    "admin-weekly-days": "weeklyKeepDays",
    "admin-monthly-days": "monthlyKeepDays",
    "admin-safety-days": "safetyKeepDays",
    "admin-min-verified": "minVerifiedRuns",
    "admin-cool-days": "coolTierAfterDays",
  };
  if (adminFields[target.id] && ui.admin.data) { ui.admin.form[adminFields[target.id]] = target.value; updateAdminGate(); }
  if (target.id === "admin-proc-markdown") {
    const proc = ui.admin.procedures;
    proc.draftMarkdown = target.value;
    proc.dirty = proc.draftMarkdown !== (proc.detail?.markdown || "");
    const saveBtn = $('[data-action="admin-proc-save"]');
    if (saveBtn) saveBtn.disabled = ui.busy || proc.saving || !proc.dirty;
  }
  if (target.id === "admin-proc-summary") {
    ui.admin.procedures.summary = target.value;
  }
});
$("#main").addEventListener("change", (event) => {
  const target = event.target;
  if (target.id === "admin-proc-select") {
    loadAdminProcedures(target.value);
    return;
  }
  if (target.id === "admin-proc-history-select") {
    ui.admin.procedures.selectedHistoryBlob = target.value;
    return;
  }
  if (target.id === "group-view") {
    ui.grouping = target.value;
    if (ui.grouping === "type" && !ui.typeGroupsInitialized) {
      state.resources.forEach((resource) => ui.expanded.add(`type:${resource.type}`));
      ui.typeGroupsInitialized = true;
    }
    updateTree(); $("#group-view").focus();
  }
  const filters = { "customer-filter": "customer", "backup-status-filter": "backupStatus", "type-filter": "type" };
  if (filters[target.id]) { ui.filters[filters[target.id]] = target.value; updateTree(true); }
  if (target.id === "baseline-run") { ui.runId = target.value; ui.selected = null; renderStatus(); $("#baseline-run").focus(); }
  if (target.id === "storage-mode") { ui.storage.mode = target.value; updateStorageView(); $("#storage-mode")?.focus(); }
  if (target.id === "storage-sort") { ui.storage.sort = target.value; updateStorageView(); $("#storage-sort")?.focus(); }
  if (target.dataset.policyScope) {
    ui.policy.scopeIds = togglePolicyScope(state, ui.policy, target.dataset.policyScope, target.checked);
    renderSettings();
    $$("[data-policy-scope]").find((element) => element.dataset.policyScope === target.dataset.policyScope)?.focus();
  }
  if (target.dataset.type) {
    const supported = officialPolicyTypes(ui.policy.types);
    ui.policy.types = target.checked ? [...new Set([...supported, target.dataset.type])] : supported.filter((type) => type !== target.dataset.type);
    renderSettings();
    $$("[data-type]").find((element) => element.dataset.type === target.dataset.type)?.focus();
  }
  if (target.dataset.field === "operator") {
    ui.policy.tags[Number(target.dataset.tagIndex)].operator = target.value; renderSettings();
    $$("[data-tag-index][data-field='operator']").find((element) => element.dataset.tagIndex === target.dataset.tagIndex)?.focus();
  }
  if (target.name === "restore-mode") { ui.restore.mode = target.value; renderRestore(); }
  if (target.id === "admin-enabled" && ui.admin.data) { ui.admin.form.enabled = target.checked; updateAdminGate(); }
  if (target.id === "admin-retention-enabled" && ui.admin.data) { ui.admin.form.retentionEnabled = target.checked; updateAdminGate(); }
  if (target.id === "admin-protect-latest" && ui.admin.data) { ui.admin.form.protectLatestPerResource = target.checked; updateAdminGate(); }
  if (target.id === "admin-prune-legacy" && ui.admin.data) { ui.admin.form.pruneLegacy = target.checked; updateAdminGate(); }
  if (target.id === "restore-confirm") { ui.restore.confirmed = target.checked; updateRestoreGate(); }
});
$("#main").addEventListener("submit", (event) => {
  if (event.target.id !== "logs-form") return;
  event.preventDefault();
  if (ui.loading) { showError(new ConsoleError("진행 중인 조회가 끝난 뒤 다시 조회해 주세요.")); return; }
  const data = new FormData(event.target);
  ui.logFilters = { days: Number(data.get("days")), level: String(data.get("level")), search: String(data.get("search")) };
  loadLogs().catch(showError);
});
$("#main").addEventListener("keydown", (event) => {
  if (ui.page === "storage" && handleStorageTableKey(event, $("#main"), ui.storage.index, ui.storage, {
    rerender: updateStorageView,
    inspectBlob: (blobName) => dialog("Blob 상세 정보", blobDetailDialogHtml(ui.storage.index, blobName, { esc, date, timezone: timezone() })),
  })) return;
  treeKey(event);
});
bindTreePane($("#main"), ui, () => (ui.page === "storage" ? updateStorageView() : updateTree()));
$("#main").addEventListener("focusin", (event) => {
  const row = event.target.closest("[data-node]");
  if (row) { ui.focus = row.dataset.node; $$("[data-node]").forEach((item) => { item.tabIndex = item === row ? 0 : -1; }); }
  const storageRow = event.target.closest("[data-storage-row]");
  if (storageRow) {
    ui.storage.focusId = storageRow.dataset.storageRow;
    $$("[data-storage-row]").forEach((item) => { item.tabIndex = item === storageRow ? 0 : -1; });
  }
});
$("#menu-toggle").addEventListener("click", () => {
  const open = $("#sidebar").classList.toggle("mobile-open");
  syncNavigation();
  if (open) $(".navigation a").focus();
});
narrowScreen.addEventListener("change", syncNavigation);
window.addEventListener("resize", syncNavigation);
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && narrowScreen.matches && $("#sidebar").classList.contains("mobile-open")) {
    $("#sidebar").classList.remove("mobile-open");
    syncNavigation();
    $("#menu-toggle").focus();
  }
});
$("#dialog-close").addEventListener("click", closeDialog);
$("#app-dialog").addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  event.preventDefault();
  event.stopPropagation();
  closeDialog();
});
$("#app-dialog").addEventListener("close", () => {
  if ($("#app-dialog").open) return;
  if ($("#app-dialog").dataset) delete $("#app-dialog").dataset.modalKind;
  ui.recentGeneration++;
  const returnTarget = dialogTrigger && dialogTrigger.isConnected && dialogTrigger !== document.body
    ? dialogTrigger : ($("#notification-bell") || $("#main"));
  dialogTrigger = null;
  returnTarget?.focus({ preventScroll: true });
  flushRefreshedView();
});
document.addEventListener("focusout", () => { setTimeout(flushRefreshedView, 0); });
$("#preview-guide").addEventListener("click", () => { if (session) showScopeGuide(); });
$("#reload-connection").addEventListener("click", () => (session ? refresh() : bootstrap()).catch(showError));
$("#logout")?.addEventListener("click", async () => {
  try { await api.request("/api/logout", {}); } catch (error) {
    if (!(error instanceof ConsoleError) || error.status !== 401) { showError(error); return; }
  }
  location.replace("/login");
});
window.addEventListener("hashchange", () => {
  if ($("#app-dialog").open) closeDialog();
  if (state) { render(); $("#main").focus({ preventScroll: true }); }
});
window.addEventListener("beforeunload", (event) => {
  if (state && ui.policy && JSON.stringify(ui.policy) !== JSON.stringify(state.policy)) event.preventDefault();
});
setInterval(() => {
  syncViewStatus();
  if (ui.page === "status" && !ui.busy && !ui.loading && !$("#app-dialog").open
      && $("#tree-container") && !document.activeElement?.closest(".recent-days")) {
    const changed = healthSignature() !== ui.shownHealth;
    if (changed) renderRefreshedView();
    else $$('time.table-time[datetime]').forEach((time) => { time.textContent = relativeTime(time.dateTime); });
  }
}, 60_000);
setInterval(() => {
  if (session && !ui.busy && !ui.loading && !ui.viewRefreshing) {
    refresh(ui.runId, true, false, true).catch((error) => showError(error, { background: true }));
  }
}, 60_000);
window.addEventListener("error", (event) => showError(event.error || new ConsoleError("화면 처리 오류입니다. 상태를 다시 확인해 주세요.")));
window.addEventListener("unhandledrejection", (event) => showError(event.reason));
async function bootstrap() {
  syncNavigation();
  try {
    session = await api.connect();
    if (session.workspace.loggingEnabled === false) ui.logTab = "journal";
    await refresh(ui.runId, false);
    if (typeof resumeServerJobs === "function") {
      await resumeServerJobs();
    } else if (state?.activeOperations?.length) {
      ui.busy = true;
      ui.job = state.activeOperations[0];
      render();
      try {
        ui.job = await api.waitJob(ui.job.id, (job) => { ui.job = job; renderOperation(); });
      } finally {
        ui.busy = false;
        await refresh();
      }
    }
    if (ui.stale && !ui.busy && session.workspace.collectionMode !== "scheduled-collector") {
      await refresh(ui.runId, true, false, true);
    }
  }
  catch (error) {
    if (!state) $("#main").replaceChildren();
    showError(error);
  }
}
bootstrap();
