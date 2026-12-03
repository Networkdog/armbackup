const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);

const GROUP_LABELS = {
  resource: "리소스 상태",
  sku: "SKU · 계층",
  location: "리전 · 가용 영역",
  zones: "리전 · 가용 영역",
  extendedlocation: "리전 · 가용 영역",
  identity: "관리 ID",
  tags: "태그",
  securityrules: "보안 규칙",
  defaultsecurityrules: "기본 보안 규칙",
  routes: "라우팅 경로",
  subnets: "서브넷",
  addressspace: "주소 공간",
  frontendipconfigurations: "프런트엔드 IP",
  frontendports: "프런트엔드 포트",
  backendaddresspools: "백엔드 풀",
  backendhttpsettingscollection: "백엔드 HTTP 설정",
  backendsettings: "백엔드 설정",
  httplisteners: "HTTP 수신기",
  listeners: "수신기",
  requestroutingrules: "라우팅 규칙",
  routingrules: "라우팅 규칙",
  urlpathmaps: "URL 경로 맵",
  probes: "상태 프로브",
  loadbalancingrules: "부하 분산 규칙",
  inboundnatrules: "인바운드 NAT 규칙",
  outboundrules: "아웃바운드 규칙",
  sslcertificates: "SSL 인증서",
  sslpolicy: "SSL 정책",
  webapplicationfirewallconfiguration: "WAF 설정",
  firewallpolicy: "WAF · 방화벽 정책",
  gatewayipconfigurations: "게이트웨이 서브넷",
  autoscaleconfiguration: "자동 크기 조정",
  dnssettings: "DNS 설정",
  ipconfigurations: "IP 구성",
  siteconfig: "앱 구성",
  storageprofile: "스토리지 프로필",
  networkprofile: "네트워크 프로필",
  osprofile: "OS 프로필",
  hardwareprofile: "하드웨어 크기",
  networkacls: "네트워크 ACL",
  encryption: "암호화",
  blobservices: "Blob 데이터 보호 · 정적 웹",
  fileservices: "File 공유 보호 · 프로토콜",
  queueservices: "Queue CORS 규칙",
  tableservices: "Table CORS 규칙",
  managementpolicies: "수명주기 관리 정책",
  config: "앱 런타임 · 보안 설정 (config/web)",
  ipsecurityrestrictions: "IP 액세스 제한",
  scmipsecurityrestrictions: "SCM 액세스 제한",
  cors: "CORS 규칙",
  staticwebsite: "정적 웹 사이트",
  deleteretentionpolicy: "Blob 일시 삭제",
  containerdeleteretentionpolicy: "컨테이너 일시 삭제",
  changefeed: "변경 피드",
  restorepolicy: "시점 복원",
  isversioningenabled: "버전 관리",
  sharedeleteretentionpolicy: "파일 공유 일시 삭제",
  protocolsettings: "파일 프로토콜",
  rulecollectiongroups: "규칙 컬렉션 그룹",
  virtualnetworklinks: "VNet 링크",
  extensions: "확장(Extension)",
  afdendpoints: "AFD 엔드포인트",
  origingroups: "오리진 그룹",
  rulesets: "규칙 세트",
  securitypolicies: "보안 정책",
};

export function classifyDiffEntry(diff) {
  const beforePresent = Boolean(diff?.beforePresent);
  const afterPresent = Boolean(diff?.afterPresent);
  if (beforePresent && !afterPresent) {
    return {
      kind: "removed-now",
      badge: "현재 삭제됨",
      restoreEffect: "복원 시 다시 추가",
      symbol: "−",
    };
  }
  if (!beforePresent && afterPresent) {
    return {
      kind: "added-now",
      badge: "현재 추가됨",
      restoreEffect: "복원 시 제거",
      symbol: "+",
    };
  }
  return {
    kind: "modified",
    badge: "값 변경",
    restoreEffect: "백업 값으로 변경",
    symbol: "≠",
  };
}

export function parseDiffPath(rawPath) {
  const full = String(rawPath || "(resource)").trim() || "(resource)";
  if (full === "(resource)") {
    return {
      full,
      groupKey: "resource",
      groupLabel: GROUP_LABELS.resource,
      scopeTrail: "",
      leaf: "리소스 전체",
    };
  }
  const stripped = full.startsWith("properties.") ? full.slice("properties.".length) : full;
  const firstToken = stripped.split(/[.[]/, 1)[0] || stripped;
  const normalizedRoot = firstToken.toLowerCase();
  const groupLabel = GROUP_LABELS[normalizedRoot] || (full.startsWith("properties.") ? firstToken : "기본 속성");

  const tokens = [];
  const tokenRe = /([^.[\]]+)|\[([^\]]+)\]/g;
  let match;
  while ((match = tokenRe.exec(stripped)) !== null) {
    if (match[1]) tokens.push({ type: "prop", text: match[1] });
    else if (match[2]) tokens.push({ type: "index", text: `[${match[2]}]` });
  }
  if (!tokens.length) {
    return { full, groupKey: normalizedRoot, groupLabel, scopeTrail: "", leaf: stripped };
  }
  let splitAt = tokens.length - 1;
  if (tokens[splitAt].type === "index" && splitAt > 0) splitAt -= 1;
  const leafTokens = tokens.slice(splitAt);
  const trailTokens = tokens.slice(0, splitAt).filter((tok, idx) => !(idx === 0 && tok.type === "prop" && GROUP_LABELS[tok.text.toLowerCase()] && tokens.length > 1));
  const joinTokens = (list) => list.reduce((acc, tok, idx) => (
    idx === 0 ? tok.text : tok.type === "index" ? `${acc}${tok.text}` : `${acc}.${tok.text}`
  ), "");
  const leaf = joinTokens(leafTokens) || stripped;
  const scopeTrail = joinTokens(trailTokens)
    .replace(/\.properties\b/g, "")
    .replace(/^properties\./, "");
  return {
    full,
    groupKey: normalizedRoot,
    groupLabel,
    scopeTrail,
    leaf,
  };
}

export function formatDiffSideValue(diff, side) {
  if (!diff?.[`${side}Present`]) {
    return { present: false, compact: "속성 없음", full: "", multiline: false, kind: "absent" };
  }
  const value = diff[side];
  if (value === null) {
    return { present: true, compact: "null", full: "null", multiline: false, kind: "null" };
  }
  if (typeof value === "boolean") {
    return { present: true, compact: value ? "true" : "false", full: String(value), multiline: false, kind: "boolean" };
  }
  if (typeof value === "number") {
    return { present: true, compact: String(value), full: String(value), multiline: false, kind: "number" };
  }
  if (typeof value === "string") {
    if (value === "") {
      return { present: true, compact: '"" (빈 문자열)', full: '""', multiline: false, kind: "string" };
    }
    const shortArm = /^\/subscriptions\/[^/]+\/resourcegroups\/([^/]+)\/providers\/[^/]+\/([^/]+)\/(.+)$/i.exec(value);
    if (shortArm && value.length > 72) {
      return {
        present: true,
        compact: `${shortArm[1]} › ${shortArm[2]}/${shortArm[3]}`,
        full: value,
        multiline: false,
        kind: "arm-id",
      };
    }
    const multiline = value.includes("\n") || value.length > 96;
    return {
      present: true,
      compact: multiline ? `${value.slice(0, 88)}…` : value,
      full: value,
      multiline,
      kind: "string",
    };
  }
  const pretty = JSON.stringify(value, null, 2);
  const inline = JSON.stringify(value);
  if (Array.isArray(value)) {
    if (value.length === 0) {
      return { present: true, compact: "[] (0개)", full: "[]", multiline: false, kind: "array" };
    }
    if (inline.length <= 76) {
      return { present: true, compact: inline, full: pretty, multiline: false, kind: "array" };
    }
    return {
      present: true,
      compact: `배열 ${value.length}개 항목`,
      full: pretty,
      multiline: true,
      kind: "array",
    };
  }
  const keys = Object.keys(value);
  if (keys.length === 0) {
    return { present: true, compact: "{} (빈 객체)", full: "{}", multiline: false, kind: "object" };
  }
  if (inline.length <= 76) {
    return { present: true, compact: inline, full: pretty, multiline: false, kind: "object" };
  }
  return {
    present: true,
    compact: `객체 {${keys.slice(0, 3).join(", ")}${keys.length > 3 ? `, 외 ${keys.length - 3}개` : ""}}`,
    full: pretty,
    multiline: true,
    kind: "object",
  };
}

export function summarizeDiffCounts(diffs = []) {
  const counts = { total: diffs.length, modified: 0, addedNow: 0, removedNow: 0 };
  for (const diff of diffs) {
    const meta = classifyDiffEntry(diff);
    if (meta.kind === "modified") counts.modified++;
    else if (meta.kind === "added-now") counts.addedNow++;
    else counts.removedNow++;
  }
  return counts;
}

function renderValueCell(formatted, sideClass) {
  if (!formatted.present) {
    return `<td class="${sideClass} is-absent"><span class="diff-absent-pill">속성 없음</span></td>`;
  }
  if (formatted.multiline) {
    return `<td class="${sideClass}"><details class="diff-value-expand"><summary class="mono">${esc(formatted.compact)}</summary><pre class="diff-value-pre mono">${esc(formatted.full)}</pre></details></td>`;
  }
  const showSub = formatted.kind === "arm-id" && formatted.full && formatted.full !== formatted.compact;
  return `<td class="${sideClass}" ${formatted.full ? `title="${esc(formatted.full)}"` : ""}><code class="diff-val-token kind-${esc(formatted.kind)}">${esc(formatted.compact)}</code>${showSub ? `<small class="diff-arm-hint mono">${esc(formatted.full)}</small>` : ""}</td>`;
}

export function renderDiffWorkbenchHtml(diffs = [], {
  truncated = false,
  leftTitle = "선택한 백업 값",
  rightTitle = "현재 시점 값",
  ariaLabel = "선택한 백업 시점과 현재 시점의 변경 속성 비교",
  filterKind = "all",
  enableFilter = false,
} = {}) {
  const counts = summarizeDiffCounts(diffs);
  const filtered = filterKind === "all"
    ? diffs
    : diffs.filter((item) => classifyDiffEntry(item).kind === filterKind);

  const summaryPills = [
    counts.modified ? `<span class="diff-stat-pill is-modified">≠ 값 변경 <strong>${counts.modified}</strong></span>` : "",
    counts.addedNow ? `<span class="diff-stat-pill is-added">+ 현재 추가됨 <strong>${counts.addedNow}</strong></span>` : "",
    counts.removedNow ? `<span class="diff-stat-pill is-removed">− 현재 삭제됨 <strong>${counts.removedNow}</strong></span>` : "",
  ].filter(Boolean).join("");

  const filterChips = enableFilter && diffs.length > 1 && [counts.modified > 0, counts.addedNow > 0, counts.removedNow > 0].filter(Boolean).length > 1
    ? `<div class="diff-filter-chips" role="group" aria-label="변경 유형 필터">${[
        ["all", `전체 ${counts.total}${truncated ? "+" : ""}`, true],
        ["modified", `값 변경 ${counts.modified}`, counts.modified > 0],
        ["added-now", `현재 추가 ${counts.addedNow}`, counts.addedNow > 0],
        ["removed-now", `현재 삭제 ${counts.removedNow}`, counts.removedNow > 0],
      ].filter(([, , show]) => show).map(([id, label]) => `<button type="button" class="diff-filter-chip ${filterKind === id ? "active" : ""}" data-diff-filter="${id}" aria-pressed="${filterKind === id}">${esc(label)}</button>`).join("")}</div>`
    : "";

  const rowsHtml = filtered.map((diff) => {
    const meta = classifyDiffEntry(diff);
    const parsed = parseDiffPath(diff.path);
    const leftVal = formatDiffSideValue(diff, "before");
    const rightVal = formatDiffSideValue(diff, "after");
    return `<tr class="diff-row is-${meta.kind}">
      <td class="diff-path-cell">
        <div class="diff-path-head">
          <span class="diff-change-badge is-${meta.kind}" title="${esc(meta.restoreEffect)}"><span class="diff-change-sym" aria-hidden="true">${meta.symbol}</span>${esc(meta.badge)}</span>
          <span class="diff-group-chip">${esc(parsed.groupLabel)}</span>
        </div>
        <div class="diff-path-main" title="${esc(parsed.full)}">
          ${parsed.scopeTrail ? `<span class="diff-path-scope mono">${esc(parsed.scopeTrail)} › </span>` : ""}<strong class="diff-path-leaf mono">${esc(parsed.leaf)}</strong>
        </div>
      </td>
      ${renderValueCell(leftVal, "diff-before")}
      ${renderValueCell(rightVal, "diff-after")}
    </tr>`;
  }).join("");

  return `<div class="diff-workbench">
    <div class="diff-summary-bar">
      <div class="diff-summary-stats">
        <span class="diff-total-label">변경 속성 <strong>${counts.total}${truncated ? "+" : ""}</strong>건</span>
        ${summaryPills}
      </div>
      ${filterChips}
    </div>
    <div class="table-scroll restore-diff-scroll">
      <table class="diff-table restore-diff-table" aria-label="${esc(ariaLabel)}">
        <colgroup><col class="diff-col-path"><col class="diff-col-val"><col class="diff-col-val"></colgroup>
        <thead>
          <tr>
            <th>변경 항목 · 속성 경로</th>
            <th class="diff-head-before">${esc(leftTitle)}</th>
            <th class="diff-head-after">${esc(rightTitle)}</th>
          </tr>
        </thead>
        <tbody>${rowsHtml}</tbody>
      </table>
    </div>
    ${truncated ? '<div class="notice warning" data-persist>차이가 많아 처음 200개 Diff 속성만 표시합니다. 전체 일치로 해석하지 마세요.</div>' : ""}
  </div>`;
}
