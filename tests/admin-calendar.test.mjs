import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { adminHtml, purgeReady, scheduleDirty, validTime } from "../src/armbackup/ui_static/admin-panel.mjs";
import {
  RECENT_DAY_LEGEND, recentCellClass, recentDayLabel, recentDaysHtml, recentLegendHtml, recentResourceDays,
} from "../src/armbackup/ui_static/backup-view.mjs";

const now = Date.parse("2026-11-01T03:00:00Z");
const esc = (value) => String(value).replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;");
const helpers = { esc, icon: () => "", date: (value) => value, timezone: "KST", busy: false, loading: false, error: "" };
const asset = (name) => readFileSync(new URL(`../src/armbackup/ui_static/${name}`, import.meta.url), "utf8");

test("each day cell separates backup, change, addition, removal, unknown and missing-backup states", () => {
  const record = (at, kind) => ({ resourceId: "/r", at, kind, propertyCount: 0 });
  const data = { records: [
    record("2026-11-01T02:00:00Z", "inventory_removed"),
    record("2026-10-31T02:00:00Z", "changed"), record("2026-10-31T03:00:00Z", "changed"),
    record("2026-10-30T02:00:00Z", "inventory_added"),
    record("2026-10-29T02:00:00Z", "unchanged"),
    record("2026-10-28T02:00:00Z", "baseline"),
    record("2026-10-27T02:00:00Z", "unknown"),
  ] };
  const days = recentResourceDays(data, "/R", now);
  const status = Object.fromEntries(days.map((day) => [day.date, day.status]));
  assert.deepEqual(status, {
    "2026-10-23": "unobserved", "2026-10-24": "unobserved", "2026-10-25": "unobserved", "2026-10-26": "unobserved",
    "2026-10-27": "unknown", "2026-10-28": "baseline", "2026-10-29": "unchanged", "2026-10-30": "added",
    "2026-10-31": "changed", "2026-11-01": "removed",
  });
  assert.equal(days[8].counts.changed, 2);
  assert.equal(days[0].backedUp, false);
  assert.equal(days[6].backedUp, true);
});

test("a confirmed-missing resource marks only today as deleted, even without a backup that day", () => {
  const days = recentResourceDays({ records: [] }, "/r", now, "Asia/Seoul", { missingNow: true });
  assert.equal(days[9].status, "removed");
  assert.equal(days[9].deleted, true);
  assert.equal(days.slice(0, 9).every((day) => !day.deleted), true);
  assert.match(recentDayLabel(days[9]), /삭제됨/);
  assert.match(recentDayLabel(days[0]), /백업 없음/);
});

test("labels state backup and change facts without calling a missing list entry a confirmed deletion", () => {
  const days = recentResourceDays({ records: [
    { resourceId: "/r", at: "2026-11-01T02:00:00Z", kind: "inventory_removed" },
    { resourceId: "/r", at: "2026-10-31T02:00:00Z", kind: "changed" },
  ] }, "/r", now);
  assert.match(recentDayLabel(days[8]), /백업됨 · 변경 1건/);
  assert.match(recentDayLabel(days[9]), /목록에서 제외 1건\(삭제 확인 아님\)/);
});

test("cells and legend share the same state classes and stay escaped", () => {
  const days = recentResourceDays(null, "/r", now);
  const html = recentDaysHtml(days, { esc, cell: (day, classes, label) => `<i class="${classes}" title="${label}"></i>` });
  assert.equal((html.match(/day-loading/g) || []).length, 10);
  const legend = recentLegendHtml(esc);
  for (const [status] of RECENT_DAY_LEGEND) assert.ok(legend.includes(`day-${status}`));
  assert.doesNotMatch(asset("styles.css"), /\.recent-day[^{]*\{[^}]*(border-radius:\s*50%|content:)/);
});

test("per-resource day cells reuse the restore calendar squares and differ only in how many days they show", () => {
  const record = (at, kind) => ({ resourceId: "/r", at, kind, propertyCount: 0 });
  const days = recentResourceDays({ records: [
    record("2026-11-01T02:00:00Z", "inventory_removed"),
    record("2026-10-31T02:00:00Z", "changed"), record("2026-10-31T03:00:00Z", "changed"),
    record("2026-10-29T02:00:00Z", "unchanged"), record("2026-10-28T02:00:00Z", "baseline"),
    record("2026-10-27T02:00:00Z", "unknown"),
  ] }, "/r", now);
  assert.deepEqual(days.map(recentCellClass), [
    "unobserved", "unobserved", "unobserved", "unobserved", "partial", "baseline", "heat-0", "unobserved", "heat-2", "removed",
  ]);
  const styles = asset("styles.css");
  for (const name of ["heat-0", "heat-1", "heat-2", "heat-3", "heat-4", "unobserved", "baseline", "partial"]) {
    assert.match(styles, new RegExp(`\\.day-cell\\.${name}\\b`));
  }
  assert.match(recentDaysHtml(days, { esc, cell: (day, classes) => `<i class="${classes}"></i>` }), /^<i class="day-cell recent-day /);
});

test("overlapping events on the same day compose backup fill, manual top bar, multi-day bar, baseline ring and dice pips", () => {
  const days = recentResourceDays({ records: [
    { resourceId: "/r", at: "2026-10-30T01:00:00Z", kind: "baseline", runKind: "manual", propertyCount: 0 },
    { resourceId: "/r", at: "2026-10-30T05:00:00Z", kind: "changed", runKind: "scheduled", propertyCount: 2 },
    { resourceId: "/r", at: "2026-10-31T01:00:00Z", kind: "changed", runKind: "scheduled", propertyCount: 1 },
    { resourceId: "/r", at: "2026-10-31T04:00:00Z", kind: "changed", runKind: "manual", propertyCount: 1 },
    { resourceId: "/r", at: "2026-10-31T07:00:00Z", kind: "changed", runKind: "manual", propertyCount: 1 },
  ] }, "/r", now, "Asia/Seoul", { createdAt: "2026-10-28T00:00:00Z" });
  const rendered = [];
  recentDaysHtml(days, { esc, cell: (day, classes, label, inner) => { rendered.push({ date: day.date, classes, label, inner }); return ""; } });
  const byDate = Object.fromEntries(rendered.map((item) => [item.date, item]));
  assert.match(byDate["2026-10-27"].classes, /\babsent\b/);
  assert.match(byDate["2026-10-29"].classes, /\bunobserved\b/);
  // 2026-10-30: baseline + change + manual + scheduled (2 backups) all coexist
  assert.match(byDate["2026-10-30"].classes, /\bheat-1\b/);
  assert.match(byDate["2026-10-30"].classes, /\bbaseline-ring\b/);
  assert.match(byDate["2026-10-30"].classes, /\bbackup-manual\b/);
  assert.match(byDate["2026-10-30"].classes, /\bbackup-mixed\b/);
  assert.match(byDate["2026-10-30"].classes, /\bmulti-day\b/);
  assert.match(byDate["2026-10-30"].inner, /data-pips="1"/);
  // 2026-10-31: 3 changes -> 3 dice pips + manual + multi-day
  assert.match(byDate["2026-10-31"].classes, /\bheat-2\b/);
  assert.match(byDate["2026-10-31"].classes, /\bbackup-manual\b/);
  assert.match(byDate["2026-10-31"].classes, /\bmulti-day\b/);
  assert.equal((byDate["2026-10-31"].inner.match(/class="day-pip"/g) || []).length, 3);
});


test("schedule form validates 24-hour minutes and only enables saving when it differs", () => {
  assert.ok(validTime("00:00") && validTime("23:59"));
  for (const value of ["24:00", "2:30", "12:60", "", undefined]) assert.equal(validTime(value), false);
  const admin = { schedule: { schedule: { time: "02:00", enabled: true } } };
  assert.equal(scheduleDirty(admin, { time: "02:00", enabled: true }), false);
  assert.equal(scheduleDirty(admin, { time: "03:00", enabled: true }), true);
  assert.equal(scheduleDirty(admin, { time: "02:00", enabled: false }), true);
});

test("purge stays disabled until the scope value and the phrase are both typed exactly", () => {
  const admin = {
    schedule: { schedule: { time: "02:00", enabled: true }, today: "waiting", nextRunAt: "2026-11-02T17:00:00Z", last: null, retryMinutes: 15, maxAttempts: 3, catchUpHours: 3 },
    runnerActive: true, storage: { account: "https://sa.blob.core.windows.net", container: "armbackup" },
    purge: { confirmGroup: "sub-id", phrase: "모든 백업 삭제" },
  };
  assert.equal(purgeReady(admin, { confirmGroup: "sub-id", confirmPhrase: "모든 백업" }), false);
  assert.equal(purgeReady(admin, { confirmGroup: "SUB-ID", confirmPhrase: "모든 백업 삭제" }), false);
  assert.equal(purgeReady(admin, { confirmGroup: "sub-id", confirmPhrase: "모든 백업 삭제" }), true);
  const form = { time: "02:00", enabled: true, confirmGroup: "", confirmPhrase: "" };
  const html = adminHtml(admin, form, helpers);
  assert.match(html, /data-action="admin-purge" disabled/);
  assert.match(html, /data-action="admin-save-schedule" disabled/);
  assert.ok(!html.includes("예약 실행기가 꺼져"));
  const off = adminHtml({ ...admin, runnerActive: false }, form, helpers);
  assert.ok(off.includes("예약 실행기가 꺼져"));
  const ready = adminHtml(admin, { ...form, confirmGroup: "sub-id", confirmPhrase: "모든 백업 삭제", time: "03:10" }, helpers);
  assert.ok(!/data-action="admin-purge" disabled/.test(ready));
  assert.ok(!/data-action="admin-save-schedule" disabled/.test(ready));
});

test("admin page shows load errors with a retry and escapes server text", () => {
  const html = adminHtml(null, {}, { ...helpers, error: "<script>x</script>" });
  assert.ok(html.includes("&lt;script&gt;") && html.includes('data-action="admin-reload"'));
  assert.match(html, /<h1>관리<\/h1>/);
});

test("admin purge target names the actual local archive path instead of unused Blob URL in local mode", () => {
  const admin = {
    schedule: { schedule: { time: "02:00", enabled: true }, today: "waiting", nextRunAt: "", last: null, retryMinutes: 15, maxAttempts: 3, catchUpHours: 3 },
    runnerActive: false,
    storage: { account: "https://unused.blob.core.windows.net", container: "armbackup", archive: "local", path: "D:\\archive-local" },
    purge: { confirmGroup: "sub-id", phrase: "모든 백업 삭제" },
  };
  const html = adminHtml(admin, { time: "02:00", enabled: true, confirmGroup: "", confirmPhrase: "" }, helpers);
  assert.ok(html.includes("로컬 저장소 (D:\\archive-local)"));
  assert.ok(!html.includes("unused.blob.core.windows.net"));
});

test("navigation drops the relations workbench, renames restore and adds an admin menu", () => {
  const index = asset("index.html"), live = asset("live-app.mjs");
  assert.ok(!index.includes('href="#relations"') && !index.includes("자원·관계 작업대"));
  assert.match(index, /href="#restore"[^>]*>[\s\S]*?<span class="side-label">복원·복제<\/span>/);
  assert.match(index, /href="#admin" data-page="admin" class="live-only"/);
  assert.ok(!live.includes("자원·관계 작업대") && !live.includes("relations: renderRelations"));
  assert.match(live, /restore: "복원·복제"/);
  assert.match(live, /admin: "관리"/);
});

test("admin retention and migration panels validate ranges, track dirty state and escape previews", async () => {
  const {
    defaultRetentionFields,
    maintenancePreviewDialogHtml,
    migrationPreviewDialogHtml,
    retentionDirty,
    validRetentionForm,
  } = await import("../src/armbackup/ui_static/admin-panel.mjs");

  const admin = {
    schedule: { schedule: { time: "02:00", enabled: true }, today: "waiting", nextRunAt: "", last: null, retryMinutes: 15, maxAttempts: 3, catchUpHours: 3 },
    runnerActive: true,
    storage: { account: "https://sa.blob.core.windows.net", container: "armbackup", archive: "blob" },
    storageManagement: {
      retention: {
        policy: {
          enabled: true,
          internal: { viewOrphanGraceMinutes: 15, planRetentionHours: 24, claimRetentionDays: 7, jobRetentionDays: 90, jobMaxCount: 100, scheduleRunRetentionDays: 90, configHistoryMaxRevisions: 10, agentMemoryMaxCount: 200 },
          backup: { dailyKeepDays: 30, weeklyKeepDays: 90, monthlyKeepDays: 365, safetyKeepDays: 14, incompleteKeepDays: 7, minVerifiedRuns: 3, protectLatestPerResource: true, coolTierAfterDays: 30 },
        },
        revision: 1,
      },
      format: { currentFormatVersion: 2, v2RunCount: 12, v2Bytes: 245760, legacyV1RunCount: 2, legacyV1BlobCount: 84, legacyV1Bytes: 655360, catalogHealthy: true, catalogMonthCount: 2, lastMigratedAt: "" },
      internalSummary: { totalBlobs: 18, totalBytes: 65536, reclaimableBlobs: 4, reclaimableBytes: 12288, categories: [] },
      backupSummary: { totalRuns: 14, keptRuns: 12, expiredRuns: 2, expiredBytes: 40960, coolTierCandidates: 3, pinnedRuns: 1 },
      lastMaintenance: null,
    },
    purge: { confirmGroup: "sub-id", phrase: "모든 백업 삭제" },
  };

  const form = { time: "02:00", enabled: true, confirmGroup: "", confirmPhrase: "", ...defaultRetentionFields(admin) };
  assert.equal(validRetentionForm(form), true);
  assert.equal(retentionDirty(admin, form), false);
  assert.equal(validRetentionForm({ ...form, coolTierAfterDays: 15 }), false);
  assert.equal(validRetentionForm({ ...form, dailyKeepDays: 120, weeklyKeepDays: 90 }), false);
  assert.equal(retentionDirty(admin, { ...form, dailyKeepDays: 14 }), true);

  const html = adminHtml(admin, form, helpers);
  assert.match(html, /저장소 보존 관리/);
  assert.match(html, /백업 포맷 마이그레이션/);
  assert.match(html, /data-action="admin-save-retention" disabled/);
  assert.doesNotMatch(html, /data-action="admin-run-migration" disabled/);
  assert.doesNotMatch(html, /\sstyle="/);

  const prevHtml = maintenancePreviewDialogHtml({
    internal: { candidateCount: 2, candidateBytes: 4096, categories: [{ category: "viewCache", candidateCount: 2, candidateBytes: 4096, keptCount: 3 }] },
    backup: { totalRuns: 5, keptRunCount: 4, expiredRunCount: 1, expiredBytes: 8192, coolTierCandidateCount: 1, pinnedRunCount: 1, expiredRuns: [{ runId: "<bad>", kind: "safety", ageDays: 20, bytes: 8192, reason: "safety-expired" }], protectedRuns: [] },
  }, { esc });
  assert.match(prevHtml, /&lt;bad&gt;/);
  assert.doesNotMatch(prevHtml, /\sstyle="/);

  const migHtml = migrationPreviewDialogHtml({
    legacyRunCount: 2, legacyBytes: 10240, migratedCount: 2, estimatedV2Bytes: 3072, alreadyPackedCount: 0, legacyBlobsRemoved: 24, corruptSkippedCount: 1, corruptSkipped: [{ runId: "r1", error: "<err>" }],
  }, { esc });
  assert.match(migHtml, /&lt;err&gt;/);
  assert.doesNotMatch(migHtml, /\sstyle="/);
});

test("current resources outside the saved policy never appear as unbacked red rows", async () => {
  const { rowsFor, currentOnly } = await import("../src/armbackup/ui_static/live-client.mjs");
  const resource = (id, inPolicy) => ({ id, name: id, type: "t", typeLabel: "t", tags: {}, ...(inPolicy === undefined ? {} : { inPolicy }) });
  const state = {
    resources: [resource("/in", true), resource("/out", false), resource("/legacy")],
    current: Object.fromEntries(["/in", "/out", "/legacy"].map((id) => [id, { status: "present" }])),
    runs: [], latestView: { snapshots: [] },
  };
  assert.deepEqual(rowsFor(state, "latest").map((row) => row.resource.id).sort(), ["/in", "/legacy"]);
  assert.deepEqual(currentOnly(state, "latest").map((item) => item.id).sort(), ["/in", "/legacy"]);
});
