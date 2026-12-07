import {
  DAY_MS, backupOriginClass, backupOriginFromRecords, backupOriginLabel,
  dateKey, dateNumber, dayCellInnerHtml, heatLevel, isMutation,
} from "./change-calendar.mjs";

export const BACKUP_STATUS = {
  healthy: { label: "최근 백업 완료", icon: "check" },
  failed: { label: "최근 백업 실패", icon: "alert" },
  overdue: { label: "24시간 이상 미백업", icon: "clock" },
  never: { label: "검증된 백업 없음", icon: "alert" },
  unknown: { label: "백업 상태 미확인", icon: "help" },
  excluded: { label: "백업 대상 제외", icon: "sliders" },
};

export function relativeTime(value, now = Date.now()) {
  if (!value) return "백업 없음";
  const at = Date.parse(value), reference = typeof now === "number" ? now : Date.parse(now);
  if (!Number.isFinite(at) || !Number.isFinite(reference) || at > reference) return "시각 미확인";
  const seconds = Math.floor((reference - at) / 1000);
  if (seconds < 60) return "방금 전";
  if (seconds < 3600) return `${Math.floor(seconds / 60)}분 전`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}시간 전`;
  if (seconds < 604800) return `${Math.floor(seconds / 86400)}일 전`;
  return `${Math.floor(seconds / 604800)}주 전`;
}

export function backupHealth(state, resourceId, now = Date.now()) {
  const id = resourceId.toLowerCase();
  const runs = [...state.runs].filter((run) => run.kind !== "safety").sort((a, b) =>
    (Date.parse(b.capturedAt) || 0) - (Date.parse(a.capturedAt) || 0));
  let latestSuccess = null;
  let latestAttempt = null;
  for (const run of runs) {
    const snapshot = run.snapshots.find((snapshot) => snapshot.resourceId.toLowerCase() === id);
    const attempt = run.resourceAttempts?.find((attempt) => attempt.resourceId.toLowerCase() === id);
    if (!latestAttempt && (snapshot || attempt)) latestAttempt = { run, snapshot, attempt };
    if (!latestSuccess && run.status === "Captured" && snapshot?.complete) latestSuccess = snapshot;
  }
  const overflow = state.resourceBackupSummary?.[id];
  if (overflow) {
    if (!latestAttempt && overflow.lastAttemptAt) {
      latestAttempt = {
        run: {
          id: overflow.runId || "",
          capturedAt: overflow.lastAttemptAt,
          status: overflow.lastRunStatus || "Captured",
        },
        snapshot: overflow.lastSuccessAt && overflow.lastSuccessAt === overflow.lastAttemptAt
          ? { resourceId, capturedAt: overflow.lastSuccessAt, complete: true }
          : null,
        attempt: overflow.lastAttemptStatus ? { resourceId, status: overflow.lastAttemptStatus } : null,
      };
    }
    if (!latestSuccess && overflow.lastSuccessAt) {
      latestSuccess = { resourceId, capturedAt: overflow.lastSuccessAt, complete: true };
    }
  }
  if (!latestSuccess && Array.isArray(state.latestView?.snapshots)) {
    const latestSnap = state.latestView.snapshots.find(
      (snap) => snap.resourceId?.toLowerCase() === id && snap.complete && snap.capturedAt,
    );
    if (latestSnap) latestSuccess = latestSnap;
  }
  let status;
  const failedJob = (state.journal || []).filter((job) => job.status === "Failed"
    && ["backup", "bundle-backup"].includes(job.action)
    && job.backupResourceIds?.some((resourceId) => resourceId.toLowerCase() === id))
    .sort((a, b) => Date.parse(b.finishedAt) - Date.parse(a.finishedAt))[0];
  if (failedJob && (!latestAttempt || Date.parse(failedJob.finishedAt) > Date.parse(latestAttempt.run.capturedAt))) status = "failed";
  else if (latestAttempt?.attempt?.status === "Excluded") status = "excluded";
  else if (latestAttempt && latestAttempt.run.status !== "Captured") status = "failed";
  else if (latestAttempt?.attempt?.status === "Failed") status = "failed";
  else if (!latestSuccess) status = (state.historyLimited && !state.catalogComplete) ? "unknown" : "never";
  else if (!Number.isFinite(Date.parse(latestSuccess.capturedAt)) || Date.parse(latestSuccess.capturedAt) > now) status = "unknown";
  else if (now - Date.parse(latestSuccess.capturedAt) >= DAY_MS) status = "overdue";
  else status = "healthy";
  return { status, label: BACKUP_STATUS[status].label, lastSuccessAt: latestSuccess?.capturedAt || "",
    lastAttemptAt: latestAttempt?.run.capturedAt || "", runId: latestAttempt?.run.id || "",
    red: ["failed", "overdue", "never"].includes(status) };
}

const HISTORY_INDEX_CACHE = new WeakMap();

function getHistoryIndex(rawRecords) {
  if (!Array.isArray(rawRecords) || rawRecords.length === 0) {
    return { byResource: new Map(), mutatedChildRuns: new Map() };
  }
  const len = rawRecords.length;
  const first = rawRecords[0];
  const last = rawRecords[len - 1];
  const cached = HISTORY_INDEX_CACHE.get(rawRecords);
  if (cached && cached.len === len && cached.first === first && cached.last === last) {
    return cached;
  }
  const byResource = new Map();
  const mutatedChildRuns = new Map();
  for (const rec of rawRecords) {
    const rLow = String(rec.resourceId || "").toLowerCase();
    let bucket = byResource.get(rLow);
    if (!bucket) {
      bucket = [];
      byResource.set(rLow, bucket);
    }
    bucket.push(rec);
    if (rec.afterRunId && isMutation(rec)) {
      const isArm = rLow.startsWith("/subscriptions/");
      for (let cut = rLow.lastIndexOf("/"); cut > 0; cut = rLow.lastIndexOf("/", cut - 1)) {
        const parentId = rLow.slice(0, cut);
        if (isArm && parentId.split("/").length < 9) break;
        let runSet = mutatedChildRuns.get(parentId);
        if (!runSet) {
          runSet = new Set();
          mutatedChildRuns.set(parentId, runSet);
        }
        runSet.add(rec.afterRunId);
      }
    }
  }
  const built = { len, first, last, byResource, mutatedChildRuns };
  HISTORY_INDEX_CACHE.set(rawRecords, built);
  return built;
}

export function recentResourceDays(
  data,
  resourceId,
  now = Date.now(),
  timezone = "Asia/Seoul",
  { missingNow = false, createdAt = "", absentTimestamps = [] } = {},
) {
  const end = dateNumber(dateKey(now, timezone)), id = resourceId.toLowerCase();
  const isTopResource = id.startsWith("/subscriptions/") ? id.split("/").length <= 9 : true;
  const rawRecords = data?.records || [];
  const index = getHistoryIndex(rawRecords);
  const ownRecords = index.byResource.get(id) || [];
  const mutatedRuns = isTopResource ? index.mutatedChildRuns.get(id) : null;
  const records = mutatedRuns?.size
    ? ownRecords.map((rec) => (
        rec.kind === "unchanged" && rec.afterRunId && mutatedRuns.has(rec.afterRunId)
          ? { ...rec, kind: "changed" }
          : rec
      ))
    : ownRecords;
  const byDate = new Map();
  for (const record of records) {
    const dKey = dateKey(record.at, timezone);
    let list = byDate.get(dKey);
    if (!list) {
      list = [];
      byDate.set(dKey, list);
    }
    list.push(record);
  }
  const existedFromDate = createdAt && Number.isFinite(Date.parse(createdAt)) ? dateKey(createdAt, timezone) : "";
  const absentDates = new Set(
    (absentTimestamps || []).filter((at) => Number.isFinite(Date.parse(at))).map((at) => dateKey(at, timezone)),
  );
  return Array.from({ length: 10 }, (_, i) => {
    const date = new Date(end - (9 - i) * DAY_MS).toISOString().slice(0, 10);
    const items = byDate.get(date) || [];
    const count = (kind) => items.filter((record) => record.kind === kind).length;
    const counts = { changed: count("changed"), added: count("inventory_added"), removed: count("inventory_removed"),
      unchanged: count("unchanged"), baseline: count("baseline"), unknown: count("unknown") };
    const deleted = missingNow && i === 9;
    const changes = items.filter(isMutation).length;
    const comparable = counts.changed + counts.unchanged > 0;
    const backupOrigin = backupOriginFromRecords(items);
    const absentBeforeCreation = Boolean(!items.length && !deleted && existedFromDate && date < existedFromDate);
    const confirmedAbsent = Boolean(!items.length && !deleted && absentDates.has(date));
    const status = !data ? "loading" : counts.unknown ? "unknown" : counts.removed || deleted ? "removed"
      : counts.changed ? "changed" : counts.added ? "added" : comparable ? "unchanged"
        : items.length ? "baseline" : (absentBeforeCreation || confirmedAbsent) ? "absent" : "unobserved";
    return {
      date, status, changes, counts, deleted, backedUp: items.length > 0,
      backupOrigin, existedFromDate: absentBeforeCreation ? existedFromDate : "",
      records: items,
    };
  });
}

export const RECENT_DAY_LEGEND = [
  ["absent", "리소스 없음(생성 전)"],
  ["unobserved", "백업 없음"],
  ["baseline", "첫 백업"],
  ["unchanged", "백업됨"],
  ["changed", "변경 횟수(주사위 점)"],
  ["unknown", "비교 미확인"],
  ["removed", "목록 제외 · 현재 부재"],
];

// 변경 이력 달력(history-panel)의 칸 색·무늬와 같은 클래스를 쓴다. 칸 수만 다르다.
export function recentCellClass(day) {
  if (day.status === "changed" || day.status === "added") return `heat-${Math.max(1, heatLevel(day.changes))}`;
  return { absent: "absent", unchanged: "heat-0", baseline: "baseline", unknown: "partial", removed: "removed" }[day.status] || "unobserved";
}

export function recentDayLabel(day) {
  if (day.status === "loading") return `${day.date} · 이력 조회 중`;
  if (day.status === "absent") {
    return `${day.date} · 리소스 없음${day.existedFromDate ? ` (생성일 ${day.existedFromDate} 이전)` : " (부재 확인)"}`;
  }
  const parts = [];
  if (day.deleted) parts.push("현재 리소스 부재 확인(삭제됨)");
  if (!day.backedUp && !day.deleted) return `${day.date} · 백업 없음`;
  if (day.backedUp) parts.push("백업됨");
  const { counts } = day;
  if (counts.changed) parts.push(`변경 ${counts.changed}건`);
  if (counts.added) parts.push(`목록 추가 ${counts.added}건`);
  if (counts.removed) parts.push(`다음 백업 목록에서 제외 ${counts.removed}건(삭제 확인 아님)`);
  if (counts.unchanged && !counts.changed) parts.push("변경 없음");
  if (counts.baseline) parts.push("첫 관측");
  if (counts.unknown) parts.push("비교 미확인");
  const originText = backupOriginLabel(day.backupOrigin);
  if (originText) parts.push(day.records?.length >= 2 ? `${originText}(${day.records.length}회)` : originText);
  else if (day.records?.length >= 2) parts.push(`백업 ${day.records.length}회`);
  return `${day.date} · ${parts.join(" · ")}`;
}

export function recentDaysHtml(days, { esc, cell }) {
  return days.map((day) => {
    const label = recentDayLabel(day);
    const base = recentCellClass(day);
    const origin = backupOriginClass(day.backupOrigin);
    const multi = (day.records?.length || 0) >= 2 ? "multi-day" : "";
    const baselineRing = day.counts?.baseline > 0 && base !== "baseline" ? "baseline-ring" : "";
    const partialOverlay = day.counts?.unknown > 0 && base !== "partial" ? "partial" : "";
    const backedOverlay = day.status === "unknown" && day.backedUp ? "backed-partial" : "";
    const extra = [base, origin, multi, baselineRing, partialOverlay, backedOverlay].filter(Boolean).join(" ");
    const classes = `day-cell recent-day day-${day.status} ${extra}`;
    const inner = dayCellInnerHtml(day.changes, { deleted: day.deleted || day.status === "removed" });
    return cell(day, classes, esc(label), inner);
  }).join("");
}

export function recentLegendHtml(esc = (value) => value) {
  const cell = (status, extra, inner = "") => `<i class="day-cell recent-day day-${status} ${extra}" aria-hidden="true">${inner}</i>`;
  const samples = [[1, 1], [2, 2], [2, 3], [3, 4], [4, 6]];
  return `<div class="recent-legend" aria-label="변경 달력 범례">${RECENT_DAY_LEGEND.map(([status, label]) => status === "changed"
    ? `<span class="legend-pips-group">${esc(label)} ${samples.map(([level, num], idx) => `<i class="day-cell recent-day ${idx === 0 ? `day-${status} ` : ""}heat-${level}" aria-hidden="true">${dayCellInnerHtml(num)}</i>`).join("")}</span>`
    : `<span>${cell(status, recentCellClass({ status, changes: 0 }), status === "removed" ? '<span class="day-mark" aria-hidden="true">×</span>' : "")}${esc(label)}</span>`).join("")}<span><i class="day-cell recent-day heat-0 backup-manual" aria-hidden="true"></i>수동 백업(상단선)</span><span><i class="day-cell recent-day heat-0 multi-day" aria-hidden="true"></i>다회 백업(하단선)</span><span><i class="day-cell recent-day heat-2 backup-manual multi-day" aria-hidden="true">${dayCellInnerHtml(2)}</i>복합 중첩 예시</span></div>`;
}
