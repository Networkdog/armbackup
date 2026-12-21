import { resourceHierarchy } from "./resource-picker.mjs";

const key = (value) => String(value).toLowerCase();
const customerOf = (resource) => resource.tags?.customer || "";

export function backupItems(state) {
  const items = new Map();
  const resources = new Map(state.resources.map((resource) => [key(resource.id), resource]));
  for (const run of state.runs) {
    if (run.status !== "Captured") continue;
    for (const snapshot of run.snapshots) {
      const resource = resources.get(key(snapshot.resourceId));
      if (!resource || resource.ownershipParent || String(resource.type || "").split("/").length > 2) continue;
      const item = items.get(key(resource.id)) || { resource, count: 0, latestAt: "" };
      item.count++;
      const at = snapshot.capturedAt || run.capturedAt || "";
      if (at > item.latestAt) item.latestAt = at;
      items.set(key(resource.id), item);
    }
  }
  return [...items.values()].sort((a, b) => a.resource.name.localeCompare(b.resource.name, "en"));
}

export function filterBackupItems(items, query, state = null) {
  const text = String(query || "").trim().toLowerCase();
  if (!text) return items;
  return items.filter(({ resource }) => {
    const hierarchy = state ? resourceHierarchy(state, resource) : null;
    const scopeText = hierarchy
      ? `${hierarchy.managementGroupPath} ${hierarchy.subscription} ${hierarchy.resourceGroup}`
      : "";
    return `${resource.name} ${resource.id} ${resource.typeLabel || resource.type} ${customerOf(resource)} ${scopeText}`
      .toLowerCase().includes(text);
  });
}

export function restoreItem(state, resourceId) {
  if (!resourceId) return null;
  const resource = state.resources.find((item) => key(item.id) === key(resourceId));
  if (!resource) return null;
  return { ...(backupItems(state).find((item) => key(item.resource.id) === key(resourceId)) || { count: 0, latestAt: "" }), resource };
}

const currentLabel = (status) => status === "present" ? "있음" : status === "missing" ? "없음" : "미확인";

export function restorePickerMetaHtml(state, entry, { esc, relativeTime }) {
  const current = state?.current?.[key(entry.resource.id)]?.status;
  return `<strong>백업 ${entry.count}회</strong><small>${entry.latestAt ? `${esc(relativeTime(entry.latestAt))} · ` : ""}현재 ${currentLabel(current)}</small>`;
}

export function restoreTargetHtml(state, targetId, queryOrHelpers, maybeHelpers) {
  const helpers = (maybeHelpers ?? queryOrHelpers) || {};
  const { esc, icon, relativeTime, symbol, busy = false } = helpers;
  const info = targetId ? restoreItem(state, targetId) : null;
  const items = backupItems(state);
  if (!info) {
    const empty = !items.length;
    return `<section class="restore-context restore-item restore-item-unselected" aria-label="선택한 백업 항목"><span class="resource-symbol network">${icon("layers")}</span><div class="restore-context-empty"><strong>${empty ? "검증된 백업이 있는 리소스가 없습니다" : "선택된 리소스가 없습니다"}</strong><span>${empty ? "백업 현황에서 백업을 먼저 실행한 뒤 다시 확인하세요." : "‘항목 변경’을 눌러 관리 그룹 · 구독 · 리소스 그룹에서 대상을 선택하세요."}</span></div><button class="button primary small" type="button" data-action="open-resource-picker" ${busy || empty ? "disabled" : ""}>항목 변경</button></section>`;
  }
  const { resource, count, latestAt } = info;
  const hierarchy = resourceHierarchy(state, resource);
  const current = state.current?.[key(resource.id)]?.status;
  const customer = customerOf(resource);
  const mgLabel = hierarchy.managementGroup || "미확인";
  const mgTitle = hierarchy.managementGroupPath || mgLabel;
  return `<section class="restore-context restore-item" aria-label="선택한 백업 항목"><ol class="restore-hierarchy" aria-label="선택한 리소스 계층"><li><span class="hierarchy-kind">관리 그룹</span><strong title="${esc(mgTitle)}">${esc(mgLabel)}</strong></li><li><span class="hierarchy-kind">구독</span><strong title="${esc(hierarchy.subscriptionDetail || hierarchy.subscription)}">${esc(hierarchy.subscription)}</strong></li><li><span class="hierarchy-kind">리소스 그룹</span><strong>${esc(hierarchy.resourceGroup)}</strong></li><li class="hierarchy-resource" title="${esc(resource.id)}">${symbol(resource)}<span class="hierarchy-resource-text"><span class="hierarchy-kind">리소스</span><strong>${esc(resource.name)}</strong><span class="hierarchy-type">${esc(resource.typeLabel || resource.type)}${customer ? ` · ${esc(customer)}` : ""}</span></span></li></ol><div class="restore-context-side"><dl class="restore-item-facts"><div><dt>백업</dt><dd>${count}회${latestAt ? ` · ${esc(relativeTime(latestAt))}` : ""}</dd></div><div><dt>현재</dt><dd>${currentLabel(current)}</dd></div></dl><button class="button small" type="button" data-action="open-resource-picker" ${busy ? "disabled" : ""}>항목 변경</button></div></section>`;
}

const STEP_RUN_LABELS = {
  scheduled: "일일 백업",
  manual: "수동 백업",
  bundle: "묶음 백업",
  safety: "복원 전 안전 백업",
};

function formatStepDateTime(value, timezone = "Asia/Seoul") {
  if (!value || !Number.isFinite(Date.parse(value))) return "";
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
  }).formatToParts(new Date(value)).map((part) => [part.type, part.value]));
  return `${parts.year}.${parts.month}.${parts.day} ${parts.hour}:${parts.minute}:${parts.second} ${tz === "UTC" ? "UTC" : "KST"}`;
}

export function restoreStepSectionHtml({
  step,
  title,
  ariaLabel = "",
  state = "upcoming",
  expanded = false,
  canToggle = false,
  summaryHtml = "",
  summaryTitle = "",
  badgeText = "",
  badgeClass = "",
  headerActionsHtml = "",
  bodyHtml = "",
  extraClass = "",
  idPrefix = "restore-step",
}, { esc, icon }) {
  const stepNum = Number(step) || 1;
  const numLabel = `0${stepNum}`;
  const sectionId = `${idPrefix}-${stepNum}`;
  const summaryId = `${idPrefix}-summary-${stepNum}`;
  const bodyId = `${idPrefix}-body-${stepNum}`;
  const effectiveBadgeText = badgeText || (state === "completed" ? "" : state === "active" ? "진행 중" : "대기");
  const effectiveBadgeClass = badgeClass || (state === "completed" ? "verified" : state === "active" ? "step-current" : "unverified");
  const markerInner = state === "completed" ? icon("check") : numLabel;
  const cls = [
    "panel",
    "restore-step",
    `is-${state}`,
    expanded ? "is-open" : "is-collapsed",
    extraClass,
  ].filter(Boolean).join(" ");
  return `<section class="${cls}" id="${esc(sectionId)}" data-restore-step="${stepNum}" data-step-state="${esc(state)}" aria-label="${esc(ariaLabel || title)}"><div class="restore-step-head"><h2 class="restore-step-h2"><button type="button" class="restore-step-trigger" data-action="toggle-restore-step" data-restore-step-toggle="${stepNum}" data-step="${stepNum}" aria-expanded="${Boolean(expanded)}" aria-controls="${esc(bodyId)}" aria-describedby="${esc(summaryId)}" ${canToggle ? "" : "disabled"}><span class="section-number restore-step-num" aria-hidden="true">${markerInner}</span><span class="restore-step-title">${esc(title)}</span>${state === "completed" ? '<span class="sr-only">완료</span>' : ""}</button></h2><div class="restore-step-summary" id="${esc(summaryId)}" ${summaryTitle ? `title="${esc(summaryTitle)}"` : ""}>${summaryHtml}</div><div class="restore-step-meta">${effectiveBadgeText ? `<span class="side-badge ${esc(effectiveBadgeClass)}">${esc(effectiveBadgeText)}</span>` : ""}${headerActionsHtml ? `<div class="restore-step-actions">${headerActionsHtml}</div>` : ""}${canToggle ? `<span class="restore-step-chevron" aria-hidden="true">${icon("down")}</span>` : ""}</div></div><div class="restore-step-body" id="${esc(bodyId)}" ${expanded ? "" : "hidden"}>${bodyHtml}</div></section>`;
}

export function formatRestoreTargetSummary(state, targetId, { esc }) {
  const info = targetId ? restoreItem(state, targetId) : null;
  const items = backupItems(state);
  if (!info) {
    const msg = items.length ? "복원·복제할 대상 리소스를 지정하세요" : "검증된 백업이 있는 리소스가 없습니다";
    return {
      completed: false,
      summaryText: msg,
      summaryHtml: `<span>${esc(msg)}</span>`,
      badgeText: "선택 필요",
      badgeClass: "step-current",
    };
  }
  const { resource, count } = info;
  const hierarchy = resourceHierarchy(state, resource);
  const current = state.current?.[key(resource.id)]?.status;
  const typeText = resource.typeLabel || resource.type;
  const scopePath = `${hierarchy.subscription} / ${hierarchy.resourceGroup}`;
  const factsText = `백업 ${count}회 · 현재 ${currentLabel(current)}`;
  const summaryText = `${resource.name} · ${typeText} · ${scopePath} · ${factsText}`;
  return {
    completed: true,
    summaryText,
    summaryHtml: `<strong>${esc(resource.name)}</strong><span class="step-summary-sep" aria-hidden="true">·</span><span>${esc(typeText)}</span><span class="step-summary-sep" aria-hidden="true">·</span><span>${esc(scopePath)}</span><span class="step-summary-sep" aria-hidden="true">·</span><span>${esc(factsText)}</span>`,
    badgeText: "",
    badgeClass: "verified",
  };
}

export function scrollRestoreSectionIntoView(target, doc = globalThis.document) {
  const el = typeof target === "string" ? doc?.querySelector?.(target) : target;
  if (!el || typeof el.scrollIntoView !== "function") return;
  const reduced = Boolean(globalThis.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches);
  const run = () => {
    try {
      el.scrollIntoView({ behavior: reduced ? "instant" : "smooth", block: "start" });
    } catch {
      el.scrollIntoView(true);
    }
  };
  if (typeof globalThis.requestAnimationFrame === "function") {
    globalThis.requestAnimationFrame(run);
  } else {
    run();
  }
}

export function restoreTargetStepHtml(state, targetId, helpers) {
  const { esc, icon, expanded = false, busy = false } = helpers;
  const summary = formatRestoreTargetSummary(state, targetId, { esc });
  const isExpanded = summary.completed ? Boolean(expanded) : true;
  const quickChangeBtn = summary.completed && !isExpanded
    ? `<button class="button small" type="button" data-action="open-resource-picker" ${busy ? "disabled" : ""}>대상 변경</button>`
    : "";
  return restoreStepSectionHtml({
    step: 1,
    title: "백업 대상 리소스",
    ariaLabel: "1단계 · 백업 대상 리소스",
    state: summary.completed ? "completed" : "active",
    expanded: isExpanded,
    canToggle: summary.completed,
    summaryHtml: summary.summaryHtml,
    summaryTitle: summary.summaryText,
    badgeText: summary.badgeText,
    badgeClass: summary.badgeClass,
    headerActionsHtml: quickChangeBtn,
    bodyHtml: restoreTargetHtml(state, targetId, helpers),
  }, { esc, icon });
}

export function formatRestoreBackupSummary(state, targetId, restoreState, { esc, timezone = "Asia/Seoul", compareFn = null }) {
  const info = targetId ? restoreItem(state, targetId) : null;
  if (!info) {
    const msg = "1단계에서 백업 대상 리소스를 먼저 지정하세요";
    return {
      completed: false,
      state: "upcoming",
      summaryText: msg,
      summaryHtml: `<span>${esc(msg)}</span>`,
      badgeText: "대기",
      badgeClass: "unverified",
    };
  }
  if (!restoreState?.runId) {
    const msg = `달력에서 백업 시점을 확인하고 ‘복원’ 또는 ‘복제’를 선택하세요 (백업 ${info.count}회)`;
    return {
      completed: false,
      state: "active",
      summaryText: msg,
      summaryHtml: `<span>달력에서 백업 시점을 확인하고 <strong>복원</strong> 또는 <strong>복제</strong>를 선택하세요 (백업 ${info.count}회)</span>`,
      badgeText: "진행 중",
      badgeClass: "step-current",
    };
  }
  const runId = restoreState.runId;
  const intentLabel = restoreState.intent === "clone" ? "복제" : "복원";
  const run = (state.runs || []).find((item) => item.id === runId) || null;
  const snap = run?.snapshots?.find((item) => key(item.resourceId) === key(info.resource.id)) || null;
  const obs = state.current?.[key(info.resource.id)] || null;
  const comp = snap?.comparison || (snap && typeof compareFn === "function" ? compareFn(snap, obs, info.resource.type, run?.status || "Captured") : null);
  const childSnaps = (run?.snapshots || []).filter((item) => key(item.resourceId).startsWith(`${key(info.resource.id)}/`));
  let childDiffCount = 0;
  let childTruncated = false;
  for (const cSnap of childSnaps) {
    const cObs = state.current?.[key(cSnap.resourceId)] || null;
    const cResource = state.resources?.find((r) => key(r.id) === key(cSnap.resourceId));
    const cComp = cSnap?.comparison || (cSnap && cResource && typeof compareFn === "function"
      ? compareFn(cSnap, cObs, cResource.type, run?.status || "Captured")
      : null);
    if (Array.isArray(cComp?.diffs) && cComp.diffs.length > 0) {
      childDiffCount += cComp.diffs.length;
      childTruncated = childTruncated || Boolean(cComp.truncated);
    }
  }
  const totalDiffs = (Array.isArray(comp?.diffs) ? comp.diffs.length : 0) + childDiffCount;
  const anyTruncated = Boolean(comp?.truncated) || childTruncated;
  const capturedText = formatStepDateTime(snap?.capturedAt || run?.capturedAt || "", timezone) || (runId === "current" ? "현재 기준" : runId);
  const runLabel = run?.label || STEP_RUN_LABELS[run?.kind] || "선택된 백업";
  const diffText = obs?.status === "missing" && obs.confirmed
    ? "현재 리소스 부재"
    : totalDiffs > 0
      ? `Diff ${totalDiffs}${anyTruncated ? "+" : ""}개`
      : comp?.status === "same"
        ? "현재와 차이 없음"
        : "시점 지정됨";
  const summaryText = `${intentLabel} · ${capturedText} · ${runLabel} · ${diffText}`;
  return {
    completed: true,
    state: "completed",
    summaryText,
    summaryHtml: `<span class="step-intent-tag">${esc(intentLabel)}</span><strong>${esc(capturedText)}</strong><span class="step-summary-sep" aria-hidden="true">·</span><span>${esc(runLabel)}</span><span class="step-summary-sep" aria-hidden="true">·</span><span>${esc(diffText)}</span>`,
    badgeText: "",
    badgeClass: "verified",
  };
}

export function restoreBackupStepHtml(state, targetId, restoreState, { expanded = true, esc, icon, timezone = "Asia/Seoul", compareFn = null, calendarHtml = '<div id="restore-calendar" class="change-history-panel"></div>' }) {
  const summary = formatRestoreBackupSummary(state, targetId, restoreState, { esc, timezone, compareFn });
  const canToggle = summary.state !== "upcoming";
  const isExpanded = summary.state === "upcoming" ? false : Boolean(expanded);
  return restoreStepSectionHtml({
    step: 2,
    title: "복원할 백업 지정",
    ariaLabel: "2단계 · 복원할 백업 지정",
    state: summary.state,
    expanded: isExpanded,
    canToggle,
    summaryHtml: summary.summaryHtml,
    summaryTitle: summary.summaryText,
    badgeText: summary.badgeText,
    badgeClass: summary.badgeClass,
    bodyHtml: calendarHtml,
  }, { esc, icon });
}

export function restoreUpcomingStepsHtml(hasResource, { esc, icon }) {
  const step3Msg = hasResource
    ? "2단계에서 백업 시점을 확인하고 ‘복원’ 또는 ‘복제’를 선택하면 단계별 실행 계획과 맞춤 옵션이 열립니다"
    : "백업 대상 리소스와 백업 시점을 먼저 지정하세요";
  return restoreStepSectionHtml({
    step: 3,
    title: "복원·복제 계획 및 옵션",
    ariaLabel: "3단계 · 복원·복제 계획 및 옵션",
    state: "upcoming",
    expanded: false,
    canToggle: false,
    summaryHtml: `<span>${esc(step3Msg)}</span>`,
    summaryTitle: step3Msg,
  }, { esc, icon });
}
