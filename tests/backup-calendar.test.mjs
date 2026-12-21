import assert from "node:assert/strict";
import test from "node:test";
import { backupCalendarData } from "../src/armbackup/ui_static/backup-calendar.mjs";
import { calendarWeeks, dateKey, summarizeHistory, dayLabel } from "../src/armbackup/ui_static/change-calendar.mjs";
import { classifyDiffEntry, formatDiffSideValue, parseDiffPath, renderDiffWorkbenchHtml } from "../src/armbackup/ui_static/diff-view.mjs";
import { HistoryPanel } from "../src/armbackup/ui_static/history-panel.mjs";

function fixture() {
  const resource = { id: "/resource", name: "gateway", type: "agw", typeLabel: "Application Gateway", tags: { customer: "alpha" } };
  const snapshot = { resourceId: resource.id, complete: true, restoreSupported: true,
    comparison: { status: "same" }, raw: {} };
  return {
    workspace: { archiveLabel: "Azure Blob" }, resources: [resource], current: { "/resource": { status: "present" } },
    runs: [
      { id: "newer", capturedAt: "2026-11-04T00:00:00Z", status: "Captured", kind: "scheduled", snapshots: [snapshot] },
      { id: "older", capturedAt: "2026-11-03T15:10:00Z", status: "Captured", kind: "manual", snapshots: [snapshot] },
      { id: "failed", capturedAt: "2026-11-03T13:00:00Z", status: "Incomplete", kind: "manual", snapshots: [{ ...snapshot, complete: false }] },
      { id: "safety", capturedAt: "2026-11-03T14:00:00Z", status: "Captured", kind: "safety", snapshots: [snapshot] },
    ],
  };
}
const allowed = (row) => ({ allowed: row.snapshot.complete, reason: row.snapshot.complete ? "검토 후 승인" : "불완전" });

test("unchanged and initial backups remain selectable, with the exact source run and resource", () => {
  const data = backupCalendarData(fixture(), allowed, "2026-11-04T01:00:00Z");
  assert.equal(data.records.length, 4);
  assert.equal(data.records.filter((record) => record.restoreAllowed).length, 3);
  assert.equal(data.records.find((record) => record.runKind === "safety").label, "복원 전 안전 백업");
  const summary = summarizeHistory(data, "Asia/Seoul");
  const day = summary.get("2026-11-04");
  assert.equal(day.records.length, 2);
  assert.equal(day.changedResources, 0);
  const cell = calendarWeeks("2026-11-04", 13, summary, "backups").flatMap((column) => column.days)
    .find((item) => item.date === "2026-11-04");
  assert.equal(cell.value, 2);
  assert.match(dayLabel(cell, "backups"), /백업 자원 2건/);
  assert.deepEqual(day.records.map((record) => record.afterRunId), ["newer", "older"]);
  assert.equal(day.records[0].beforeRunId, "older");
  assert.equal(day.records[1].beforeRunId, "");
  assert.equal(data.records.find((record) => record.runKind === "safety").inspectAllowed, false);
});

test("timezone, resource type, customer and search consistently filter backup calendar entries", () => {
  const data = backupCalendarData(fixture(), allowed);
  assert.equal(dateKey(data.records.find((record) => record.afterRunId === "older").at, "UTC"), "2026-11-03");
  for (const filters of [{ customer: "beta" }, { type: "lb" }, { query: "not-found" }]) {
    const summaries = summarizeHistory(data, "Asia/Seoul", filters);
    assert.ok([...summaries.values()].every((day) => day.records.length === 0));
  }
  assert.equal(summarizeHistory(data, "Asia/Seoul", { query: "/RESOURCE" }).get("2026-11-04").records.length, 2);
});

test("incomplete backups and unavailable current resources never become executable", () => {
  const state = fixture();
  const data = backupCalendarData(state, () => ({ allowed: false, reason: "현재 조회 오류" }));
  assert.ok(data.records.every((record) => !record.restoreAllowed));
  assert.match(data.records.find((record) => record.afterRunId === "failed").restoreReason, /완료 표식/);
  assert.match(data.records.find((record) => record.afterRunId === "older").restoreReason, /현재 조회 오류/);
  assert.equal(data.warnings.length, 1);
});

test("undated corrupt runs are explicitly reported without breaking the valid backup browser", () => {
  const state = fixture();
  state.runs.push({ id: "corrupt", capturedAt: "", status: "IntegrityError", snapshots: [] });
  const data = backupCalendarData(state, allowed);
  assert.equal(data.records.length, 4);
  assert.ok(data.warnings.some((warning) => warning.includes("백업 시각 미확인")));
  state.resources = [];
  assert.throws(() => backupCalendarData(state, allowed), /리소스 정보/);
});

test("a chosen calendar record passes its historical source and restore/clone intent, ignoring disabled records", () => {
  const panel = Object.create(HistoryPanel.prototype), selected = [];
  panel.data = backupCalendarData(fixture(), allowed);
  panel.onRestore = (record, intent) => selected.push([record.afterRunId, record.resourceId, intent]);
  const record = panel.data.records.find((item) => item.afterRunId === "older");
  panel.click({ target: { closest: () => ({ disabled: false, dataset: { restoreBackup: record.id, restoreIntent: "restore" } }) } });
  panel.click({ target: { closest: () => ({ disabled: false, dataset: { restoreBackup: record.id, restoreIntent: "clone" } }) } });
  panel.click({ target: { closest: () => ({ disabled: true, dataset: { restoreBackup: record.id, restoreIntent: "restore" } }) } });
  const failed = panel.data.records.find((item) => item.afterRunId === "failed");
  panel.click({ target: { closest: () => ({ disabled: false, dataset: { restoreBackup: failed.id, restoreIntent: "restore" } }) } });
  assert.deepEqual(selected, [["older", "/resource", "restore"], ["older", "/resource", "clone"]]);
});

test("restore calendar tooltips replace the fixed bar while the timepoint flow selects intra-day backups", () => {
  const state = fixture();
  state.runs.push({
    id: "single-day-run",
    capturedAt: "2026-11-01T15:00:00Z",
    status: "Captured",
    kind: "scheduled",
    snapshots: [state.runs[0].snapshots[0]],
  });
  state.runs[0].snapshots = [{
    ...state.runs[0].snapshots[0],
    comparison: {
      status: "warning",
      reason: "1개 속성 차이",
      diffs: [{ path: "properties.sku.capacity", before: 2, after: 4, beforePresent: true, afterPresent: true }],
      truncated: false,
    },
  }];
  const data = backupCalendarData(state, allowed, "2026-11-04T01:00:00Z");
  const dayRoot = { innerHTML: "" }, detailRoot = { replaceChildren() {} }, previewEl = { innerHTML: "" };
  const scroller = { scrollLeft: 0, scrollWidth: 320 };
  const panel = Object.create(HistoryPanel.prototype);
  Object.assign(panel, {
    data, onRestore: () => {}, fixedItem: true, timezone: "Asia/Seoul", weeks: 13, metric: "backups",
    filters: { customer: "", type: "", query: "" }, selectedDate: "2026-11-04", selectedRecordId: "",
    selectedRunId: "", activeAction: "", busy: false,
    root: {
      innerHTML: "",
      querySelector(selector) {
        if (selector === ".history-day-root") return dayRoot;
        if (selector === ".history-detail-root") return detailRoot;
        if (selector === ".calendar-preview") return previewEl;
        if (selector === ".calendar-scroll") return scroller;
        return null;
      },
      querySelectorAll: () => [],
    },
  });
  panel.render();
  assert.doesNotMatch(panel.root.innerHTML, /class="calendar-preview"/);
  assert.match(panel.root.innerHTML, /data-date="2026-11-04"[^>]*data-tooltip="2026-11-04 수요일 · 하루 2회 백업/);
  const multiDayCell = panel.cells.find((cell) => cell.date === "2026-11-04");
  const tooltip = panel.calendarTooltip(multiDayCell);
  assert.match(tooltip, /하루 2회 백업/);
  assert.match(tooltip, /00:10:00 KST · 수동/);
  assert.match(tooltip, /09:00:00 KST · 자동/);
  assert.match(tooltip, /아래 시점 흐름에서 백업을 선택/);
  assert.match(dayRoot.innerHTML, /class="timepoint-bridge is-multi state-changed"/);
  assert.doesNotMatch(dayRoot.innerHTML, /class="comparison-sides"/);
  assert.equal((dayRoot.innerHTML.match(/class="timepoint-step-hit"/g) || []).length, 2);
  assert.ok(dayRoot.innerHTML.indexOf("00:10:00 KST") < dayRoot.innerHTML.indexOf("2026.11.04 09:00:00 KST"));
  assert.match(dayRoot.innerHTML, /1회차 · 수동 백업/);
  assert.match(dayRoot.innerHTML, /선택한 백업 시점/);
  assert.match(dayRoot.innerHTML, /선택 시점 이후 1시간 경과/);
  assert.match(dayRoot.innerHTML, /현재 시점/);
  assert.match(dayRoot.innerHTML, /properties\.sku\.capacity/);
  assert.match(dayRoot.innerHTML, /data-restore-intent="restore"[^>]*>복원<\/button>/);
  assert.match(dayRoot.innerHTML, /data-restore-intent="clone"[^>]*>복제<\/button>/);
  assert.doesNotMatch(dayRoot.innerHTML, /원본 비교|복원 검토/);
  const olderRecord = data.records.find((item) => item.afterRunId === "older");
  panel.selectRecord(olderRecord);
  assert.match(dayRoot.innerHTML, /Run older/);
  assert.match(dayRoot.innerHTML, /is-backup is-selected[\s\S]*Run older/);
  assert.match(dayRoot.innerHTML, /is-backup is-after-selected/);
  assert.match(dayRoot.innerHTML, /선택 시점 이후 9시간 50분 경과/);

  const singleDayCell = panel.cells.find((cell) => cell.date === "2026-11-02");
  assert.match(panel.calendarTooltip(singleDayCell), /자동 백업[\s\S]*00:00:00 KST/);
  panel.selectDate(singleDayCell);
  assert.match(dayRoot.innerHTML, /class="timepoint-bridge state-same"/);
  assert.doesNotMatch(dayRoot.innerHTML, /is-multi/);
  panel.selectDate(multiDayCell);
  const bridgeButton = { disabled: false, dataset: { selectRecord: olderRecord.id }, closest: () => ({}) };
  panel.click({ target: { closest: (selector) => selector === "[data-select-record]" ? bridgeButton : null } });
  assert.equal(panel.selectedRunId, "older");
  assert.match(dayRoot.innerHTML, /is-backup is-selected[\s\S]*Run older/);
});

test("restore calendar tooltips distinguish absent, missing and unverified backups", () => {
  const panel = Object.create(HistoryPanel.prototype);
  panel.timezone = "UTC";
  const cell = { date: "2026-11-03", row: 1, summary: { records: [], failedRuns: 1 } };
  assert.match(panel.calendarTooltip({ ...cell, state: "absent", existedFromDate: "2026-11-04" }), /생성 이전.*2026-11-04/);
  assert.match(panel.calendarTooltip({ ...cell, state: "removed" }), /현재 리소스 부재.*미검증 백업 1개/);
  assert.match(panel.calendarTooltip({ ...cell, state: "unobserved" }), /백업 없음[\s\S]*미검증 백업 1개/);
  assert.match(panel.calendarTooltip({ ...cell, future: true }), /미래 날짜/);
  const restricted = { at: "2026-11-03T00:00:00Z", runKind: "manual", label: "수동 백업", kind: "unknown", restoreAllowed: false, restoreReason: "권한 부족" };
  assert.match(panel.calendarTooltip({ ...cell, state: "partial", summary: { records: [restricted] } }), /직전 비교 미확인.*권한 부족/);
  assert.match(panel.calendarTooltip({ ...cell, summary: { records: Array(5).fill(restricted) } }), /외 2개/);
});

test("diff workbench classifies modified, added, and removed properties with group chips, path breakdown, and category filter", () => {
  assert.equal(classifyDiffEntry({ beforePresent: true, afterPresent: true }).kind, "modified");
  assert.equal(classifyDiffEntry({ beforePresent: false, afterPresent: true }).kind, "added-now");
  assert.equal(classifyDiffEntry({ beforePresent: true, afterPresent: false }).kind, "removed-now");

  const parsed = parseDiffPath("properties.securityRules[allow-https].properties.sourceAddressPrefix");
  assert.equal(parsed.groupLabel, "보안 규칙");
  assert.equal(parsed.scopeTrail, "[allow-https]");
  assert.equal(parsed.leaf, "sourceAddressPrefix");

  const storageStaticParsed = parseDiffPath("blobServices.properties.staticWebsite.indexDocument");
  assert.equal(storageStaticParsed.groupLabel, "Blob 데이터 보호 · 정적 웹");
  assert.equal(storageStaticParsed.scopeTrail, "staticWebsite");
  assert.equal(storageStaticParsed.leaf, "indexDocument");

  // Contained child diffs (Storage Account blobServices/default Data Protection & Static Website) roll up onto parent calendar record
  const saId = "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg-app/providers/Microsoft.Storage/storageAccounts/alertbotdatast";
  const blobSvcId = `${saId}/blobServices/default`;
  const saState = {
    workspace: { archiveLabel: "Azure Blob" },
    resources: [
      { id: saId, name: "alertbotdatast", type: "microsoft.storage/storageaccounts", typeLabel: "Storage Account", tags: {} },
      { id: blobSvcId, name: "default", type: "microsoft.storage/storageaccounts/blobservices", typeLabel: "Blob Service", ownershipParent: saId, tags: {} },
    ],
    current: {
      [saId.toLowerCase()]: { status: "present", apiVersion: "2025-08-01" },
      [blobSvcId.toLowerCase()]: { status: "present", apiVersion: "2025-08-01" },
    },
    runs: [
      {
        id: "sa-r3", capturedAt: "2026-12-02T03:00:00Z", status: "Captured", kind: "manual",
        snapshots: [
          { resourceId: saId, apiVersion: "2025-08-01", complete: true, restoreSupported: true, comparison: { status: "same", diffs: [] }, raw: { properties: { minimumTlsVersion: "TLS1_2" } } },
          { resourceId: blobSvcId, apiVersion: "2025-08-01", complete: true, restoreSupported: true, comparison: { status: "same", diffs: [] }, raw: { properties: { changeFeed: { enabled: true }, staticWebsite: { enabled: true, indexDocument: "index.html" } } } },
        ],
      },
      {
        id: "sa-r2", capturedAt: "2026-12-02T02:00:00Z", status: "Captured", kind: "manual",
        snapshots: [
          { resourceId: saId, apiVersion: "2025-08-01", complete: true, restoreSupported: true, comparison: { status: "same", diffs: [] }, raw: { properties: { minimumTlsVersion: "TLS1_2" } } },
          { resourceId: blobSvcId, apiVersion: "2025-08-01", complete: true, restoreSupported: true, comparison: { status: "warning", diffs: [{ path: "properties.staticWebsite.enabled", before: false, after: true, beforePresent: true, afterPresent: true }] }, raw: { properties: { changeFeed: { enabled: true }, staticWebsite: { enabled: false } } } },
        ],
      },
      {
        id: "sa-r1", capturedAt: "2026-12-02T01:00:00Z", status: "Captured", kind: "manual",
        snapshots: [
          { resourceId: saId, apiVersion: "2023-05-01", complete: true, restoreSupported: true, comparison: { status: "same", diffs: [] }, raw: { properties: { minimumTlsVersion: "TLS1_2" } } },
          { resourceId: blobSvcId, apiVersion: "2023-05-01", complete: true, restoreSupported: true, comparison: { status: "warning", diffs: [{ path: "properties.changeFeed.enabled", before: false, after: true, beforePresent: true, afterPresent: true }, { path: "properties.staticWebsite.enabled", before: false, after: true, beforePresent: true, afterPresent: true }] }, raw: { properties: { changeFeed: { enabled: false }, staticWebsite: { enabled: false } } } },
        ],
      },
    ],
  };
  const saCal = backupCalendarData(saState, allowed, "2026-12-02T04:00:00Z");
  const parentRecords = saCal.records.filter((r) => r.resourceId === saId);
  assert.deepEqual(parentRecords.map((r) => [r.afterRunId, r.kind]), [
    ["sa-r3", "changed"],
    ["sa-r2", "changed"],
    ["sa-r1", "baseline"],
  ]);
  const r1Parent = parentRecords.find((r) => r.afterRunId === "sa-r1");
  assert.equal(r1Parent.currentComparison.status, "warning");
  assert.deepEqual(r1Parent.currentComparison.diffs.map((d) => d.path), [
    "blobServices.properties.changeFeed.enabled",
    "blobServices.properties.staticWebsite.enabled",
  ]);

  const armVal = formatDiffSideValue({
    beforePresent: true,
    before: "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg-prod-network/providers/Microsoft.Network/virtualNetworks/vnet-hub/subnets/snet-agw",
  }, "before");
  assert.equal(armVal.kind, "arm-id");
  assert.match(armVal.compact, /rg-prod-network › virtualNetworks\/vnet-hub\/subnets\/snet-agw/);

  const sampleDiffs = [
    { path: "properties.securityRules[allow-https].properties.sourceAddressPrefix", before: "10.20.0.0/16", after: "*", beforePresent: true, afterPresent: true },
    { path: "tags.costCenter", before: null, after: "cc-900", beforePresent: false, afterPresent: true },
    { path: "properties.probes[0]", before: { name: "httpProbe" }, after: null, beforePresent: true, afterPresent: false },
  ];
  const allHtml = renderDiffWorkbenchHtml(sampleDiffs, { enableFilter: true, filterKind: "all" });
  assert.match(allHtml, /변경 속성 <strong>3<\/strong>건/);
  assert.match(allHtml, /값 변경 <strong>1<\/strong>/);
  assert.match(allHtml, /현재 추가됨 <strong>1<\/strong>/);
  assert.match(allHtml, /현재 삭제됨 <strong>1<\/strong>/);
  assert.match(allHtml, /data-diff-filter="removed-now"/);
  assert.doesNotMatch(allHtml, /\sstyle="/);

  const removedOnly = renderDiffWorkbenchHtml(sampleDiffs, { enableFilter: true, filterKind: "removed-now" });
  assert.match(removedOnly, /probes\[0\]/);
  assert.doesNotMatch(removedOnly, /sourceAddressPrefix/);
});

test("compact snapshots without full properties preserve baseline, unchanged, and changed calendar kinds via prevDiff", () => {
  const resource = { id: "/resource", name: "gateway", type: "agw", typeLabel: "Application Gateway", tags: { customer: "alpha" } };
  const compactState = {
    workspace: { archiveLabel: "Azure Blob" },
    resources: [resource],
    current: { "/resource": { status: "present" } },
    runs: [
      {
        id: "r3", capturedAt: "2026-11-04T03:00:00Z", status: "Captured", kind: "scheduled",
        snapshots: [{
          resourceId: "/resource", complete: true, restoreSupported: true,
          raw: { tags: { customer: "alpha" } }, configSha256: "b".repeat(64),
          prevDiff: { beforeRunId: "r2", kind: "changed", propertyCount: 3, truncated: false },
          comparison: { status: "same", diffs: [] },
        }],
      },
      {
        id: "r2", capturedAt: "2026-11-03T03:00:00Z", status: "Captured", kind: "scheduled",
        snapshots: [{
          resourceId: "/resource", complete: true, restoreSupported: true,
          raw: { tags: { customer: "alpha" } }, configSha256: "a".repeat(64),
          prevDiff: { beforeRunId: "r1", kind: "unchanged", propertyCount: 0, truncated: false },
          comparison: { status: "warning", diffs: [{ path: "properties.sku.capacity", before: 2, after: 4, beforePresent: true, afterPresent: true }] },
        }],
      },
      {
        id: "r1", capturedAt: "2026-11-02T03:00:00Z", status: "Captured", kind: "scheduled",
        snapshots: [{
          resourceId: "/resource", complete: true, restoreSupported: true,
          raw: { tags: { customer: "alpha" } }, configSha256: "a".repeat(64),
          prevDiff: { beforeRunId: "", kind: "baseline", propertyCount: 0, truncated: false },
          comparison: { status: "warning", diffs: [] },
        }],
      },
    ],
  };
  const cal = backupCalendarData(compactState, allowed, "2026-11-04T04:00:00Z");
  const byRun = Object.fromEntries(cal.records.map((rec) => [rec.afterRunId, rec]));
  assert.equal(byRun.r1.kind, "baseline");
  assert.equal(byRun.r2.kind, "unchanged");
  assert.equal(byRun.r2.propertyCount, 0);
  assert.equal(byRun.r3.kind, "changed");
  assert.equal(byRun.r3.propertyCount, 3);
});


