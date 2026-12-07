function childDiffPrefix(parentId, childId) {
  const rel = childId.length > parentId.length + 1
    ? childId.slice(parentId.length + 1)
    : childId.split("/").at(-1) || childId;
  const parts = rel.split("/").filter(Boolean);
  if (parts.length === 2) {
    const isSingleton = parts[1].toLowerCase() === "default"
      || (parts[0].toLowerCase() === "config" && parts[1].toLowerCase() === "web");
    return isSingleton ? parts[0] : `${parts[0]}[${parts[1]}]`;
  }
  if (parts.length === 4) {
    const left = parts[1].toLowerCase() === "default" ? parts[0] : `${parts[0]}[${parts[1]}]`;
    const right = parts[3].toLowerCase() === "default" ? parts[2] : `${parts[2]}[${parts[3]}]`;
    return `${left}.${right}`;
  }
  return parts.join(".");
}

function countBodyDiffs(before, after, limit = 201) {
  let total = 0;
  function visit(left, right) {
    if (total >= limit || Object.is(left, right)) return;
    if (Array.isArray(left) && Array.isArray(right)) {
      const length = Math.max(left.length, right.length);
      for (let i = 0; i < length && total < limit; i++) {
        if (i >= left.length || i >= right.length) total++;
        else visit(left[i], right[i]);
      }
      return;
    }
    if (left && right && typeof left === "object" && typeof right === "object" && !Array.isArray(left) && !Array.isArray(right)) {
      const keys = new Set([...Object.keys(left), ...Object.keys(right)]);
      for (const key of keys) {
        if (total >= limit) return;
        const inLeft = Object.hasOwn(left, key), inRight = Object.hasOwn(right, key);
        if (!inLeft || !inRight) total++;
        else visit(left[key], right[key]);
      }
      return;
    }
    total++;
  }
  visit(before, after);
  return total;
}

export function backupCalendarData(
  state,
  availability,
  generatedAt = new Date().toISOString(),
  compareFn = null,
  changeHistory = null,
) {
  const resources = new Map(state.resources.map((resource) => [resource.id.toLowerCase(), resource]));
  const historySource = changeHistory || state.changeHistory || null;
  const historyByKey = new Map();
  if (Array.isArray(historySource?.records)) {
    for (const item of historySource.records) {
      if (item.kind === "inventory_removed" || !item.afterRunId || !item.resourceId) continue;
      historyByKey.set(`${item.afterRunId}\0${item.resourceId.toLowerCase()}`, item);
    }
  }
  const records = [], observations = [], warnings = [];
  const runById = new Map();
  const snapByRunAndRes = new Map();
  for (const run of state.runs) {
    if (!run.capturedAt || !Number.isFinite(Date.parse(run.capturedAt))) {
      warnings.push(`${run.id} · 백업 시각 미확인 · 날짜 탐색 불가`);
      continue;
    }
    runById.set(run.id, run);
    observations.push({ runId: run.id, at: run.capturedAt, runKind: run.kind, verified: run.status === "Captured", scopeChanged: false });
    if (run.status !== "Captured") warnings.push(`${run.id} · ${run.status}`);
    for (const snapshot of run.snapshots) {
      snapByRunAndRes.set(`${run.id}\0${snapshot.resourceId.toLowerCase()}`, snapshot);
      const resource = resources.get(snapshot.resourceId.toLowerCase());
      if (!resource) throw new Error("백업의 리소스 정보를 찾지 못했습니다. 다시 조회해 주세요.");
      const observation = state.current?.[snapshot.resourceId.toLowerCase()] || null;
      const comparison = snapshot.comparison
        || (typeof compareFn === "function" ? compareFn(snapshot, observation, resource.type, run.status)
          : { status: "unknown", reason: "현재 시점 비교 정보가 없습니다.", diffs: [], truncated: false });
      const row = { resource, snapshot, observation, ...comparison };
      const eligible = run.status === "Captured" ? availability(row)
        : { allowed: false, reason: "완료 표식·무결성을 검증하지 못한 백업입니다." };
      const cloneAllowed = eligible.cloneAllowed ?? eligible.allowed;
      const cloneReason = eligible.cloneReason ?? eligible.reason ?? "";
      records.push({
        id: JSON.stringify([run.id, snapshot.resourceId.toLowerCase()]),
        resourceId: resource.id, resourceType: resource.type, typeLabel: resource.typeLabel,
        name: resource.name, customers: [resource.tags?.customer || snapshot.raw?.tags?.customer].filter(Boolean),
        at: run.capturedAt, capturedAt: snapshot.capturedAt || run.capturedAt, afterRunId: run.id,
        apiVersion: snapshot.apiVersion || resource.apiVersion || "",
        complete: run.status === "Captured" && Boolean(snapshot.complete),
        runStatus: run.status,
        label: run.label || ({ scheduled: "일일 백업", manual: "수동 백업", bundle: "묶음 백업", safety: "복원 전 안전 백업" })[run.kind] || "백업",
        runKind: run.kind, kind: "unchanged", propertyCount: 0,
        truncated: false,
        restoreAllowed: eligible.allowed, restoreReason: eligible.reason || "",
        cloneAllowed, cloneReason,
        currentComparison: {
          status: comparison.status || "unknown",
          reason: comparison.reason || "",
          diffs: Array.isArray(comparison.diffs) ? comparison.diffs : [],
          truncated: Boolean(comparison.truncated),
        },
        currentObservation: observation ? {
          status: observation.status || "unknown",
          confirmed: Boolean(observation.confirmed),
          observedAt: observation.observedAt || "",
          apiVersion: observation.apiVersion || "",
          actor: observation.actor || null,
          code: observation.code || "",
          provisioningState: observation.provisioningState || "",
          warnings: Array.isArray(observation.warnings) ? observation.warnings : [],
        } : null,
      });
    }
  }
  const previous = new Map();
  for (const record of [...records].sort((a, b) => a.at.localeCompare(b.at) || a.afterRunId.localeCompare(b.afterRunId))) {
    const rid = record.resourceId.toLowerCase();
    const run = runById.get(record.afterRunId);
    const snapshot = snapByRunAndRes.get(`${record.afterRunId}\0${rid}`);
    record.inspectAllowed = run.status === "Captured" && Boolean(snapshot.complete) && !snapshot.redacted && run.kind !== "safety";
    if (!record.inspectAllowed) {
      if (run.kind !== "safety") record.kind = "unknown";
      continue;
    }
    const prev = previous.get(rid);
    record.beforeRunId = prev?.record.afterRunId || "";
    record.beforeAt = prev?.record.capturedAt || "";
    const historyMatch = historyByKey.get(`${record.afterRunId}\0${rid}`);
    const snapPrevDiff = typeof compareFn !== "function" && snapshot.prevDiff && typeof snapshot.prevDiff === "object"
      && (snapshot.prevDiff.beforeRunId || "") === record.beforeRunId
      ? snapshot.prevDiff
      : null;
    if (historyMatch) {
      record.kind = historyMatch.kind;
      record.propertyCount = historyMatch.propertyCount || 0;
      record.truncated = Boolean(historyMatch.truncated);
    } else if (snapPrevDiff) {
      record.kind = snapPrevDiff.kind || "unknown";
      record.propertyCount = snapPrevDiff.propertyCount || 0;
      record.truncated = Boolean(snapPrevDiff.truncated);
    } else if (!prev) {
      record.kind = "baseline";
      record.propertyCount = 0;
      record.truncated = false;
    } else if (
      typeof compareFn !== "function"
      && snapshot.configSha256 && prev.snapshot.configSha256
      && snapshot.configSha256 === prev.snapshot.configSha256
    ) {
      record.kind = "unchanged";
      record.propertyCount = 0;
      record.truncated = false;
    } else if (
      !prev.snapshot.raw || !snapshot.raw
      || typeof prev.snapshot.raw !== "object" || typeof snapshot.raw !== "object"
    ) {
      record.kind = "unknown";
      record.propertyCount = 0;
      record.truncated = false;
    } else if (typeof compareFn === "function") {
      const stepComp = compareFn(
        prev.snapshot,
        { status: "present", apiVersion: prev.snapshot.apiVersion || snapshot.apiVersion, raw: snapshot.raw },
        record.resourceType,
        "Captured",
      );
      if (stepComp.status === "unknown") {
        record.kind = "unknown";
        record.propertyCount = 0;
        record.truncated = false;
      } else if (Array.isArray(stepComp.diffs) && stepComp.diffs.length > 0) {
        record.kind = "changed";
        record.propertyCount = stepComp.diffs.length;
        record.truncated = Boolean(stepComp.truncated);
      } else {
        record.kind = "unchanged";
        record.propertyCount = 0;
        record.truncated = false;
      }
    } else {
      const diffCount = countBodyDiffs(prev.snapshot.raw, snapshot.raw);
      record.kind = diffCount > 0 ? "changed" : "unchanged";
      record.propertyCount = Math.min(diffCount, 200);
      record.truncated = diffCount > 200;
    }
    previous.set(rid, { record, snapshot });
  }

  // Roll up contained child resource diffs (e.g. Storage blobServices/fileServices, FW ruleCollectionGroups,
  // LB backendAddressPools) onto their parent root calendar records so selecting a parent resource in
  // #restore surfaces intra-resource child changes in both the calendar and the current-state Diff table.
  const recordsByRun = new Map();
  for (const record of records) {
    let bucket = recordsByRun.get(record.afterRunId);
    if (!bucket) {
      bucket = [];
      recordsByRun.set(record.afterRunId, bucket);
    }
    bucket.push(record);
  }
  const statusRank = { critical: 4, warning: 3, minor: 2, same: 1, unknown: 0 };
  for (const runRecords of recordsByRun.values()) {
    for (const parentRec of runRecords) {
      const parentRes = resources.get(parentRec.resourceId.toLowerCase());
      if (!parentRes || parentRes.ownershipParent || String(parentRes.type || "").split("/").length > 2) continue;
      const prefixKey = `${parentRec.resourceId.toLowerCase()}/`;
      const children = runRecords.filter((item) => item.resourceId.toLowerCase().startsWith(prefixKey));
      if (!children.length) continue;

      if (parentRec.currentComparison && parentRec.currentComparison.status !== "unknown") {
        const mergedDiffs = [...(parentRec.currentComparison.diffs || [])];
        let mergedTruncated = Boolean(parentRec.currentComparison.truncated);
        let maxStatus = parentRec.currentComparison.status || "same";
        for (const childRec of children) {
          const childComp = childRec.currentComparison;
          if (!childComp || childComp.status === "unknown") continue;
          const prefix = childDiffPrefix(parentRec.resourceId, childRec.resourceId);
          if ((statusRank[childComp.status] || 0) > (statusRank[maxStatus] || 0)) {
            maxStatus = childComp.status;
          }
          for (const d of childComp.diffs || []) {
            if (mergedDiffs.length >= 200) {
              mergedTruncated = true;
              break;
            }
            const subPath = String(d.path || "");
            mergedDiffs.push({
              ...d,
              path: subPath === "(resource)" ? prefix : `${prefix}.${subPath}`,
            });
          }
          mergedTruncated = mergedTruncated || Boolean(childComp.truncated);
        }
        if (mergedDiffs.length !== (parentRec.currentComparison.diffs || []).length) {
          const finalStatus = maxStatus === "same" ? "warning" : maxStatus;
          parentRec.currentComparison = {
            ...parentRec.currentComparison,
            status: finalStatus,
            diffs: mergedDiffs,
            truncated: mergedTruncated,
            reason: `${mergedDiffs.length}${mergedTruncated ? "+" : ""}개 속성 차이 · 하위 구성 포함`,
          };
        }
      }

      if (parentRec.runKind !== "safety" && parentRec.kind !== "unknown") {
        const changedChildren = children.filter(
          (c) => c.kind === "changed" || c.kind === "inventory_added" || c.kind === "inventory_removed",
        );
        if (changedChildren.length) {
          const extraProps = changedChildren.reduce((sum, c) => sum + (c.propertyCount || 1), 0);
          const totalProps = (parentRec.propertyCount || 0) + extraProps;
          if (parentRec.kind === "unchanged") parentRec.kind = "changed";
          parentRec.propertyCount = Math.min(200, totalProps);
          parentRec.truncated = Boolean(parentRec.truncated || totalProps > 200 || changedChildren.some((c) => c.truncated));
        }
      }
    }
  }
  const resourcesMeta = {};
  for (const [rid, resource] of resources.entries()) {
    const currentObs = state.current?.[rid] || null;
    const createdAt = resource.createdAt || currentObs?.raw?.createdTime || currentObs?.raw?.systemData?.createdAt || "";
    const missingNow = Boolean(currentObs?.status === "missing" && currentObs.confirmed === true);
    const absentTimestamps = state.runs.flatMap((run) => (run.absences || [])
      .filter((entry) => entry.resourceId?.toLowerCase() === rid && entry.status === "ConfirmedAbsent")
      .map((entry) => entry.observedAt)).filter(Boolean);
    resourcesMeta[rid] = { createdAt, missingNow, absentTimestamps };
  }
  return { records, observations, warnings, generatedAt, resourcesMeta, source: state.workspace?.archiveLabel || "예시 저장소",
    historyLimited: state.historyLimited || false, runLimit: state.runs.length };
}
